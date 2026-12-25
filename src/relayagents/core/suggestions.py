"""Who should hear about a change, and who knows about a topic (ADR-0014, ADR-0015).

Deterministic code, no model: mapping identities to members, finding evidence in the event log,
and ranking people. A score ranks candidates against each other. It is not a probability.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from relayagents.core.codeowners import OwnerRule, matches
from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    DecisionMade,
    Event,
    QuestionAnswered,
    QuestionOpened,
    ReportPosted,
)
from relayagents.core.models import ActionItemRow, DecisionRow, EventRow, UserRow
from relayagents.core.redact import redact
from relayagents.core.store import EventStore, event_payload_get, row_to_event, short_line

# Two limits on the pattern matching one `suggest` call may cause. The CODEOWNERS and policy text
# come from a repository, and a file can be written to be slow.
#
# MATCH_BUDGET is a count, (CODEOWNERS rules + ignore patterns) x changed files, checked before
# any work so the caller can be told how many paths to send. Ordinary matches run at about
# 600000 a second, so the budget sits a little under what the CPU limit allows. It is not enough
# by itself: one long wildcard pattern against one long path costs about 25 ms, not microseconds.
# So MATCH_CPU_SECONDS bounds the work itself, as CPU time of the matching thread.
MATCH_BUDGET = 1_000_000
MATCH_CPU_SECONDS = 2.0

# How the ranking weighs its signals; score_reviewers and score_contacts have the formulas.
WEIGHT_OWNERSHIP = 1.0  # owning the changed files (CODEOWNERS)
WEIGHT_FAMILIARITY = 1.0  # having written recent commits to them
WEIGHT_TOPICS = 1.0  # team memory shows they know the topics asked about

# Evidence older than this counts for STALE_SHARE of a topic.
FRESH = timedelta(days=90)
STALE_SHARE = 0.5
# The event types that show someone knows about a topic; `_evidence` says who that is.
EVIDENCE_TYPES = (
    "decision.made",
    "action_item.created",
    "action_item.updated",
    "action_item.closed",
    "report.posted",
    "question.opened",  # for its answers
    "question.answered",
)
EVENTS_PER_TOPIC = 200  # read for each topic, every actor's newest first
QUOTE_CHARS = 100

# GitHub's private commit address: "12345+login@users.noreply.github.com", or without the id.
_NOREPLY = re.compile(r"^(?:\d+\+)?([a-z0-9-]+)@users\.noreply\.github\.com$")


@dataclass(frozen=True)
class Scored:
    user: str
    score: float
    reasons: tuple[str, ...]
    event_ids: tuple[str, ...] = ()  # the events the reasons cite


@dataclass(frozen=True)
class Evidence:
    """What shows that a person knows about a topic."""

    event_ids: tuple[str, ...]  # the event that matched and, if another one, what ties them to it
    ts: datetime
    reason: str


def match_paths(
    paths: Sequence[str],
    ignore: Sequence[str],
    rules: Sequence[OwnerRule],
    *,
    cpu_seconds: float,
) -> dict[str, tuple[str, ...]]:
    """Owners, as written in CODEOWNERS, for every path the ignore patterns do not cover.

    The last rule that matches a path gives its owners. Raises ``TimeoutError`` once matching has
    used ``cpu_seconds`` of this thread's CPU time; the check runs between matches, so the overrun
    is at most one match. CPU time, not wall-clock time, so a busy server does not fail a normal
    request.
    """
    deadline = time.thread_time() + cpu_seconds

    def covered(pattern: str, path: str) -> bool:
        if time.thread_time() > deadline:
            raise TimeoutError("pattern matching used more CPU time than allowed")
        return matches(pattern, path)

    owners: dict[str, tuple[str, ...]] = {}
    for path in paths:
        if any(covered(pattern, path) for pattern in ignore):
            continue
        owners[path] = next(
            (rule.owners for rule in reversed(rules) if covered(rule.pattern, path)), ()
        )
    return owners


def _identity_key(identity: str) -> str:
    """One key for every spelling of an identity: a login, an email, or a team's ``org/name``.

    GitHub's private commit address names a login, so it gets the login's key.
    """
    key = identity.strip().removeprefix("@").lower()
    noreply = _NOREPLY.match(key)
    return noreply.group(1) if noreply else key


async def resolve_identities(
    session: AsyncSession, identities: Iterable[str]
) -> tuple[dict[str, str], list[str]]:
    """Map CODEOWNERS owners and git author emails to Relay users.

    Returns ``(identity as given -> user id, sorted identities that match nobody)``. Matching
    ignores case, and an unmapped identity spelled several ways is listed once, by its handle if
    it has one. A team handle (``@org/team``) is never mapped: Relay does not know who is on it.
    Nobody is guessed: an identity matches exactly one user's bound login or email, or it is
    unmapped. These bindings are self-declared, and git author emails can be forged, so the result
    is fit for ranking a suggestion a person will read, not for deciding who someone is.
    """
    # A login or email held by more than one user maps to nobody. Each person types in their own
    # and nothing verifies it yet (#27), so picking one of them would let a member be suggested,
    # and counted, under a teammate's identity.
    by_login: dict[str, str | None] = {}
    by_email: dict[str, str | None] = {}
    rows = await session.execute(select(UserRow.id, UserRow.github_login, UserRow.email))
    for user_id, login, email in rows.all():
        for value in filter(None, (login, email)):
            key = _identity_key(value)
            index = by_email if "@" in key else by_login
            index[key] = user_id if index.get(key, user_id) == user_id else None

    mapped: dict[str, str] = {}
    unmapped: dict[str, str] = {}
    for identity in sorted(identities, key=lambda i: (not i.startswith("@"), i)):
        key = _identity_key(identity)
        if not key:
            continue
        user_id = None
        if "/" not in key:
            user_id = (by_email if "@" in key else by_login).get(key)
        if user_id is None:
            unmapped.setdefault(key, identity)
        else:
            mapped[identity] = user_id
    return mapped, sorted(unmapped.values())


def files_owned(owners: Mapping[str, tuple[str, ...]], mapped: Mapping[str, str]) -> dict[str, int]:
    """How many files each user owns, from the owners ``match_paths`` found for every file.

    Files under one rule share its owner list, so each distinct list is looked up once, not once
    per file. Someone a rule names twice, by login and by email, owns each file once.
    """
    owned: dict[str, int] = {}
    for names, files in Counter(owners.values()).items():
        for user in {mapped[name] for name in names if name in mapped}:
            owned[user] = owned.get(user, 0) + files
    return owned


def score_reviewers(
    *,
    files_by_user: Mapping[str, int],
    total_files: int,
    commits_by_user: Mapping[str, int],
    total_commits: int,
    exclude: Collection[str],
    files_are: str = "changed files",
) -> list[Scored]:
    """Rank possible reviewers, best first, each with the reasons in plain words.

    ``ownership`` is the share of the changed files a person owns; ``familiarity`` is their share
    of the recent commits to those files. The totals count every file and every author, whether or
    not Relay knows the people behind them. The score is the weighted sum of the two. ``exclude`` is
    who cannot be a candidate: the person asking, and the author of the pull request.
    """
    scored: list[Scored] = []
    for user in set(files_by_user) | set(commits_by_user):
        if user in exclude:
            continue
        files = files_by_user.get(user, 0)
        commits = commits_by_user.get(user, 0)
        ownership = files / total_files if total_files > 0 else 0.0
        familiarity = commits / total_commits if total_commits > 0 else 0.0
        score = WEIGHT_OWNERSHIP * ownership + WEIGHT_FAMILIARITY * familiarity
        if score <= 0:
            continue
        reasons: list[str] = []
        if files:
            reasons.append(f"code owner of {files} of {total_files} {files_are}")
        if commits and total_commits > 0:
            reasons.append(f"wrote {commits} of the last {total_commits} commits to these files")
        scored.append(Scored(user=user, score=score, reasons=tuple(reasons)))
    return sorted(scored, key=lambda s: (-s.score, s.user))


def _evidence(
    event: Event,
    items: Mapping[str, ActionItemRow],
    decisions: Mapping[str, DecisionRow],  # by the event that made each
    answers: Mapping[str, Sequence[Event]],
) -> Iterator[tuple[str | None, Evidence]]:
    """The people a matching event points to, each with what the reason says and cites."""

    def quote(text: str) -> str:  # masked before it is cut, or half a token would get through
        return f'"{short_line(redact(text), QUOTE_CHARS)}"'

    def cite(did: str, last: str, ts: datetime) -> Evidence:
        ids = tuple(dict.fromkeys((event.id, last)))
        return Evidence(ids, ts, f"{did} ({ts:%Y-%m-%d}, {', '.join(ids)})")

    author = event.actor.user_id
    match event.payload:
        case DecisionMade() as p if author in p.decided_by and event.id in decisions:
            # Only the publisher's own name counts: anyone could have named a teammate. Relay itself
            # publishes a meeting's decision, so that one is nobody's (ADR-0013). A second decision
            # under one id was never recorded. Someone whose decision was replaced still knows why
            # it was made.
            ending = ", since superseded" if decisions[event.id].superseded_by else ""
            yield author, cite(f"decided {quote(p.statement)}{ending}", event.id, event.ts)
        case ActionItemCreated() | ActionItemUpdated() | ActionItemClosed() as p:
            item = items.get(p.item_id)
            # A second creation under an item's id changed nothing, so it says nothing about it.
            copy = item and isinstance(p, ActionItemCreated) and item.source_event_id != event.id
            if item and not copy:
                # Dated by the item's last change, not by the event that matched: whoever got an
                # old item today is working on it now.
                verb = "was" if item.status == "closed" else "is"
                did = f"{verb} assigned {quote(item.title)}"
                yield item.assignee, cite(did, item.last_event_id, item.updated_at)
        case ReportPosted() as p:
            yield author, cite(f"reported {quote(p.text)}", event.id, event.ts)
        case QuestionAnswered() as p:
            yield author, cite(f"answered {quote(p.answer)}", event.id, event.ts)
        case QuestionOpened() as p:  # points to whoever answered it, not to who asked
            for answer in answers.get(event.id, ()):
                said = event_payload_get(answer, "answer") or event_payload_get(answer, "text")
                did = f"answered {quote(p.text)} with {quote(said)}"
                yield answer.actor.user_id, cite(did, answer.id, answer.ts)


async def _asked(session: AsyncSession, question_ids: set[str]) -> dict[str, str]:
    """The event that asked each question. Only the first with a question's id did: a later copy,
    with other words, would make people seem to have answered something else."""
    question_id = EventRow.payload["question_id"].as_string()
    first = (
        select(func.min(EventRow.seq))
        .where(EventRow.type == "question.opened", question_id.in_(question_ids))
        .group_by(question_id)
    )
    rows = await session.execute(select(question_id, EventRow.id).where(EventRow.seq.in_(first)))
    return {question: event_id for question, event_id in rows}


async def _answers(session: AsyncSession, asked: Mapping[str, str]) -> dict[str, list[Event]]:
    """The answers to these questions, by the id of the event that asked.

    An answer is a ``question.answered``, or the first reply with which the agent that ``ask`` sent
    the question to completed its task: the two may have talked before, or go on after. Everyone's newest comes before anyone's second, so the limits
    hide nobody behind a flood of answers.
    """

    def newest_of_each(row: type[EventRow]) -> tuple[ColumnElement[Any], ...]:
        rank = func.row_number().over(partition_by=row.actor_id, order_by=row.seq.desc())
        return rank, row.seq.desc()

    def field(row: type[EventRow], name: str) -> ColumnElement[str]:
        return row.payload[name].as_string()

    if not asked:
        return {}
    question, sent, reply, earlier = (aliased(EventRow) for _ in range(4))
    published = await session.scalars(
        select(reply)
        .where(reply.type == "question.answered", field(reply, "question_id").in_(asked))
        .order_by(*newest_of_each(reply))
        .limit(EVENTS_PER_TOPIC)
    )
    # `ask` writes the question twice: as question.opened, and as the message that opens the task.
    replied = await session.execute(
        select(question.id, reply)
        .where(
            question.id.in_(asked.values()),
            question.source == "a2a",  # written by `ask`; a caller's own could name any message
            sent.type == "agent.message",
            sent.thread_id == question.thread_id,
            sent.actor_id == question.actor_id,
            field(sent, "role") == "user",
            field(sent, "text") == field(question, "text"),
            reply.type == "agent.message",
            reply.thread_id == question.thread_id,
            reply.actor_id == field(sent, "to_agent"),
            field(reply, "task_id") == field(sent, "task_id"),
            field(reply, "role") == "agent",
            field(reply, "state") == "completed",
            field(reply, "text") != "",
            reply.seq > sent.seq,
            ~exists().where(
                earlier.type == "agent.message",
                earlier.thread_id == reply.thread_id,
                earlier.actor_id == reply.actor_id,
                field(earlier, "task_id") == field(reply, "task_id"),
                field(earlier, "state") == "completed",
                earlier.seq > sent.seq,
                earlier.seq < reply.seq,
            ),
        )
        .order_by(*newest_of_each(reply))
        .limit(EVENTS_PER_TOPIC)
    )
    answers: dict[str, list[Event]] = {}
    for row in published:
        answers.setdefault(asked[row.payload["question_id"]], []).append(row_to_event(row))
    for question_event, row in replied:
        answers.setdefault(question_event, []).append(row_to_event(row))
    return answers


async def topic_evidence(session: AsyncSession, topics: Sequence[str]) -> dict[str, list[Evidence]]:
    """For each user, their newest evidence on every topic they have some on (ADR-0015).

    Each topic has its own queries, one for the events and two for the answers to the questions
    among them, so a common topic cannot hide the others. Four more find the people behind the
    events. Names that are not Relay users are ignored.
    """
    store = EventStore(session)
    found = [
        await store.keyword_search(
            topic, limit=EVENTS_PER_TOPIC, types=EVIDENCE_TYPES, by_actor=True
        )
        for topic in topics
    ]
    events = [event for hits in found for event, _ in hits]
    item_ids = {event_payload_get(e, "item_id") for e in events}
    decision_ids = {event_payload_get(e, "decision_id") for e in events}
    question_ids = {e.payload.question_id for e in events if isinstance(e.payload, QuestionOpened)}
    items = {
        row.id: row
        for row in await session.scalars(
            select(ActionItemRow).where(ActionItemRow.id.in_(item_ids))
        )
    }
    decisions = {
        row.source_event_id: row
        for row in await session.scalars(
            select(DecisionRow).where(DecisionRow.id.in_(decision_ids))
        )
    }
    asked = await _asked(session, question_ids)
    users = set(await session.scalars(select(UserRow.id)))

    evidence: dict[str, list[Evidence]] = {}
    for hits in found:
        ids = {event.id for event, _ in hits}
        answers = await _answers(session, {q: e for q, e in asked.items() if e in ids})
        known = [
            (user, one)
            for event, _ in hits
            for user, one in _evidence(event, items, decisions, answers)
            if user in users
        ]
        newest = dict(sorted(known, key=lambda pair: (pair[1].ts, pair[1].reason)))
        for user, one in newest.items():
            evidence.setdefault(user, []).append(one)
    return evidence


def score_contacts(
    repository: Sequence[Scored],
    evidence: Mapping[str, Sequence[Evidence]],
    *,
    topics: int,
    requester: str,
    now: datetime,
) -> list[Scored]:
    """Add what team memory shows to the ranking ``score_reviewers`` made from the repository.

    The topics share is the number of topics a person has evidence on, each counting 1 or, when
    their newest evidence is stale, ``STALE_SHARE``, over the number of topics asked about. Equal
    scores are ordered by who has the newest evidence. The requester is never a candidate.
    """
    ranked = {s.user: s for s in repository}
    for user, known in evidence.items():
        base = ranked.get(user, Scored(user, 0.0, ()))
        share = sum(1.0 if now - e.ts <= FRESH else STALE_SHARE for e in known) / topics
        ranked[user] = Scored(
            user=user,
            score=base.score + WEIGHT_TOPICS * share,
            reasons=(*base.reasons, *dict.fromkeys(e.reason for e in known)),
            event_ids=tuple(dict.fromkeys(i for e in known for i in e.event_ids)),
        )
    ranked.pop(requester, None)

    def newest(user: str) -> float:
        return max((e.ts.timestamp() for e in evidence.get(user, ())), default=0.0)

    return sorted(ranked.values(), key=lambda s: (-s.score, -newest(s.user), s.user))
