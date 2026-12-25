"""Handler implementations. Each opens its own DB session and emits events for anything that
changes state. Handlers are transport-agnostic: the same function serves MCP, CLI, and REST."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import cast

import structlog
from sqlalchemy import select

from relayagents.api.a2a_broker import broker
from relayagents.api.a2a_broker.types import Message
from relayagents.core import approvals
from relayagents.core.codeowners import parse_codeowners
from relayagents.core.events import (
    EVENT_TYPES,
    ActionItemClosed,
    Actor,
    Event,
    Provenance,
    QuestionOpened,
    ReportPosted,
    Source,
    SuggestionCandidate,
    SuggestionMade,
    ToolCalled,
    ToolResult,
)
from relayagents.core.identity import is_github_login
from relayagents.core.ids import new_id
from relayagents.core.indexing import index_later
from relayagents.core.models import ActionItemRow, DecisionRow, UserRow
from relayagents.core.permissions import is_forbidden, policy_for
from relayagents.core.projections import apply as project
from relayagents.core.projections import decision_meetings, list_decisions, list_items
from relayagents.core.protocols import MemoryHit
from relayagents.core.redact import redact
from relayagents.core.repo_policy import parse_policy
from relayagents.core.store import EventStore, parse_since, short_line
from relayagents.core.suggestions import (
    MATCH_BUDGET,
    MATCH_CPU_SECONDS,
    files_owned,
    match_paths,
    resolve_identities,
    score_contacts,
    score_reviewers,
    topic_evidence,
)
from relayagents.tools.context import ToolContext
from relayagents.tools.schemas import (
    ActionItem,
    ApprovalStatus,
    AskInput,
    AskOutput,
    Decision,
    DecisionsInput,
    DecisionsOutput,
    EventsInput,
    EventsOutput,
    ItemsInput,
    ItemsOutput,
    MyItemsInput,
    NeedsReview,
    PostInput,
    PostOutput,
    RecallInput,
    RecallOutput,
    ReportInput,
    ReportOutput,
    RequestApprovalInput,
    RequestApprovalOutput,
    ReviewerCandidate,
    SuggestInput,
    SuggestOutput,
)

log = structlog.get_logger()
_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9_-]{3,}$")  # channel/group ids only, never U.../D... (DMs)


class ToolError(Exception):
    """Raised for user-facing failures; transports map it to a clean error."""


# ---- recall ---------------------------------------------------------------------------------


async def recall(ctx: ToolContext, inp: RecallInput) -> RecallOutput:
    """Event-log keyword leg runs here; vector + graph legs run in a worker (team key stays there)."""
    kinds = set(inp.kinds or ["graph", "vector", "event"])
    hits: list[MemoryHit] = []
    if "event" in kinds:
        async with ctx.db.session() as session:
            for event, score in await EventStore(session).keyword_search(
                inp.query, limit=inp.limit, types=None
            ):
                hits.append(MemoryHit.from_event(event, score=score, kind="event"))
    semantic_kinds = sorted(kinds & {"vector", "graph"})
    if semantic_kinds and ctx.services.semantic is not None:
        try:
            hits.extend(
                await ctx.services.semantic(inp.query, limit=inp.limit, kinds=semantic_kinds)
            )
        except Exception as exc:
            log.warning("recall.semantic_failed", error=str(exc))
    # Merge: dedupe by event id, prefer highest score, keep provenance.
    best: dict[str, MemoryHit] = {}
    for h in hits:
        key = h.ref or h.text
        if key not in best or h.score > best[key].score:
            best[key] = h
    ordered = sorted(best.values(), key=lambda h: h.score, reverse=True)[: inp.limit]
    return RecallOutput(hits=ordered)


# ---- items ----------------------------------------------------------------------------------


def _item(row) -> ActionItem:  # type: ignore[no-untyped-def]
    return ActionItem(
        id=row.id,
        title=row.title,
        assignee=row.assignee,
        status=row.status,
        due=row.due,
        details=row.details,
        meeting_id=row.meeting_id,
        source_event_id=row.source_event_id,
        updated_at=row.updated_at,
    )


async def my_items(ctx: ToolContext, inp: MyItemsInput) -> ItemsOutput:
    async with ctx.db.session() as session:
        rows = await list_items(session, assignee=ctx.user_id, status=inp.status, limit=inp.limit)
    return ItemsOutput(items=[_item(r) for r in rows])


async def items(ctx: ToolContext, inp: ItemsInput) -> ItemsOutput:
    async with ctx.db.session() as session:
        rows = await list_items(
            session, assignee=ctx.resolve_user(inp.assignee), status=inp.status, limit=inp.limit
        )
    return ItemsOutput(items=[_item(r) for r in rows])


# ---- events ---------------------------------------------------------------------------------


async def events(ctx: ToolContext, inp: EventsInput) -> EventsOutput:
    actor = ctx.resolve_user(inp.actor)
    types = list(inp.type) if inp.type else None
    if not inp.include_tool_calls and not (types and any(t.startswith("tool.") for t in types)):
        # Filter in SQL so audit events do not consume the requested result limit.
        types = [t for t in (types or EVENT_TYPES) if not t.startswith("tool.")]
    # A bare user id ("grace") means the human and all of their agents; "grace.claude-code" is exact.
    is_user = bool(actor) and "." not in actor
    async with ctx.db.session() as session:
        found = await EventStore(session).query(
            since=parse_since(inp.since),
            types=types,
            thread_id=inp.thread,
            user_id=actor if is_user else None,
            actor_id=actor if actor and not is_user else None,
            text=inp.text,
            limit=inp.limit,
            descending=True,
        )
    return EventsOutput(events=list(reversed(found)))


# ---- report ---------------------------------------------------------------------------------


async def report(ctx: ToolContext, inp: ReportInput) -> ReportOutput:
    links = [inp.link] if inp.link else []
    text = redact(inp.text)
    if inp.close_item and not inp.item_id:
        raise ToolError("close_item requires item_id")
    async with ctx.db.session() as session:
        # Check before appending: the log is append-only, so a report or closure pointing at an
        # item that does not exist could never be taken back.
        if inp.item_id and await session.get(ActionItemRow, inp.item_id) is None:
            raise ToolError(f"no such action item: {inp.item_id}")
        store = EventStore(session)
        thread = inp.item_id
        ev = Event.new(
            ReportPosted(text=text, item_id=inp.item_id, links=links),
            actor=ctx.actor,
            source=_source_for(ctx),
            thread_id=thread,
        )
        await store.append(ev)
        await project(session, ev)
        closed = None
        if inp.close_item:
            assert inp.item_id is not None  # checked above
            close = Event.new(
                ActionItemClosed(item_id=inp.item_id, resolution="done", note=text, links=links),
                actor=ctx.actor,
                source=_source_for(ctx),
                thread_id=thread,
                provenance=Provenance(parent_event_ids=[ev.id]),
            )
            await store.append(close)
            await project(session, close)
            closed = inp.item_id
        await session.commit()
    await index_later(ctx.services, [ev])
    return ReportOutput(event_id=ev.id, closed_item_id=closed)


def _source_for(ctx: ToolContext) -> Source:
    return "cli" if ctx.transport == "cli" else "api"


# ---- ask ------------------------------------------------------------------------------------


async def ask(ctx: ToolContext, inp: AskInput) -> AskOutput:
    """Tell a teammate in Slack; also hand the question to their agent when one is registered."""
    target_user = ctx.resolve_user(inp.user)
    assert target_user is not None
    async with ctx.db.session() as session:
        if await session.get(UserRow, target_user) is None:
            raise ToolError(f"unknown user {target_user!r}")
        agent = await broker.agent_for_user(session, target_user)
        question_id = new_id("q")
        thread_id = inp.thread_id or new_id("thr")
        task = None
        if agent is not None:
            msg = Message.from_text(
                inp.question,
                context_id=thread_id,
                metadata={"question_id": question_id, "from_user": ctx.user_id},
            )
            task = await broker.send_message(
                session,
                from_actor=ctx.actor,
                to_agent=agent.id,
                message=msg,
                metadata={"question_id": question_id},
                surfaced_to=[target_user],
            )
        q = Event.new(
            QuestionOpened(question_id=question_id, text=inp.question, asked_of=target_user),
            actor=ctx.actor,
            source="a2a",
            thread_id=thread_id,
            provenance=Provenance(parent_event_ids=[]),
        )
        await EventStore(session).append(q)
        await session.commit()
    await index_later(ctx.services, [q])
    notified = False
    if ctx.services.chat is not None:
        # Told as a person either way: an agent that also has it does not act on it (ADR-0011).
        also = f"; your agent `{agent.id}` also has it" if agent is not None else ""
        reply = "" if agent is not None else f"\nReply to `{ctx.user_id}` directly."
        try:
            await ctx.services.chat.dm(
                target_user,
                f":speech_balloon: `{ctx.actor.id}` asked you (thread `{thread_id}`{also}):\n"
                f"> {inp.question}{reply}",
            )
            notified = True
        except Exception as exc:
            # the error type only: a Slack error can echo the request, which holds the question
            log.warning("ask.dm_failed", user=target_user, error_type=type(exc).__name__)
    answer = None
    state = task.status.state if task is not None else "human_only"
    if task is not None and inp.wait_s:
        done = await broker.wait_for_terminal(ctx.db.sessions, task.id, timeout_s=inp.wait_s)
        if done is not None:
            state = done.status.state
            if done.history and done.history[-1].role == "agent":
                answer = done.history[-1].text
    return AskOutput(
        task_id=task.id if task is not None else None,
        thread_id=thread_id,
        question_id=question_id,
        to_agent=agent.id if agent is not None else None,
        state=state,
        notified=notified,
        answer=answer,
    )


# ---- request_approval -----------------------------------------------------------------------


async def request_approval(ctx: ToolContext, inp: RequestApprovalInput) -> RequestApprovalOutput:
    if is_forbidden(inp.action_type):
        raise ToolError(
            f"action type {inp.action_type!r} is forbidden by policy; see docs/permissions.md"
        )
    if inp.action_type.startswith("standup."):
        # Approving one of these posts a standup, so only the standup path may open them.
        raise ToolError(
            f"action type {inp.action_type!r} is reserved; submit a standup with `relay standup submit`"
        )
    async with ctx.db.session() as session:
        row = await approvals.request(
            session,
            requester=ctx.actor,
            requested_of=ctx.user_id,
            action=inp.action,
            action_type=inp.action_type,
            details=inp.details,
            ttl_s=inp.timeout_s,
            chat=ctx.services.chat,
        )
        await session.commit()
        approval_id = row.id
        notified = row.chat_ts is not None
    if inp.wait:
        row = await approvals.wait(
            ctx.db.sessions, approval_id, timeout_s=inp.timeout_s, chat=ctx.services.chat
        )
    return RequestApprovalOutput(
        approval_id=approval_id,
        status=cast(ApprovalStatus, row.status),
        edited_action=row.edited_action,
        requested_of=row.requested_of,
        notified=notified,
    )  # type: ignore[arg-type]


# ---- decisions ------------------------------------------------------------------------------


async def decisions(ctx: ToolContext, inp: DecisionsInput) -> DecisionsOutput:
    async with ctx.db.session() as session:
        rows = await list_decisions(
            session, topic=inp.topic, since=parse_since(inp.since), limit=inp.limit
        )
        meetings = await decision_meetings(session, [r.source_event_id for r in rows])
    return DecisionsOutput(decisions=[_decision(r, meetings.get(r.source_event_id)) for r in rows])


def _decision(row: DecisionRow, meeting: tuple[str, str | None] | None) -> Decision:
    """A meeting's decision is credited to the team and names the meeting (ADR-0013). Older
    events may carry ``decided_by`` guessed from diarization; it is not shown for those."""
    decided_by = [] if meeting else [n for n in row.decided_by if n.strip()]
    # Titles and caller-named deciders are free text: one short line each, so they cannot pose
    # as more than a name where an agent reads the attribution.
    if meeting:
        meeting_id, title = meeting
        name = short_line(title or "", 120) or short_line(meeting_id, 120)
        attribution = f'Team decision in meeting "{name}"'
    elif decided_by:
        attribution = "Decided by " + ", ".join(short_line(n, 60) for n in decided_by[:10])
    else:
        attribution = "Team decision"
    return Decision(
        id=row.id,
        statement=row.statement,
        topic=row.topic,
        rationale=row.rationale,
        attribution=attribution,
        meeting_id=meeting[0] if meeting else None,
        meeting_title=meeting[1] if meeting else None,
        decided_by=decided_by,
        decided_at=row.decided_at,
        supersedes=row.supersedes,
        superseded_by=row.superseded_by,
        source_event_id=row.source_event_id,
    )


# ---- post -----------------------------------------------------------------------------------


async def post(ctx: ToolContext, inp: PostInput) -> PostOutput:
    if not inp.as_agent:
        raise ToolError(
            "posting as a human is forbidden (policy slack.post.as_user=forbid); use as_agent=true"
        )
    action_type = "slack.post.as_agent"
    if policy_for(action_type) == "approve":
        result = await request_approval(
            ctx,
            RequestApprovalInput(
                action=f"post to Slack: {inp.text[:200]}", action_type=action_type
            ),
        )
        if result.status != "approved":
            raise ToolError(f"post not approved ({result.status})")
    chat = ctx.services.chat
    if chat is None:
        raise ToolError("Slack is not configured on this Relay node")
    channel = inp.channel or ctx.settings.slack_team_channel
    if not channel:
        raise ToolError("no channel given and RELAY_SLACK_TEAM_CHANNEL is unset")
    if not _CHANNEL_ID.fullmatch(channel):
        raise ToolError(
            "channel must be a Slack channel id (C... or G...); DMs go through the slack.dm.* policy, not post"
        )
    attribution = (
        f"posted by {ctx.principal.display_name or ctx.user_id}'s agent"
        if ctx.actor.kind == "agent"
        else f"posted by {ctx.principal.display_name or ctx.user_id} via relay"
    )
    call_id = new_id("call")
    async with ctx.db.session() as session:
        store = EventStore(session)
        called = Event.new(
            ToolCalled(
                call_id=call_id,
                tool="post",
                transport=ctx.transport,
                arguments={"channel": channel, "text": inp.text},
                target=f"slack:{channel}",
            ),
            actor=ctx.actor,
            source="slack",
        )
        await store.append(called)
        started = datetime.now(UTC)
        try:
            ref = await chat.post(channel, inp.text, attribution=attribution)
        except Exception as exc:
            await store.append(
                Event.new(
                    ToolResult(call_id=call_id, tool="post", ok=False, error=str(exc)),
                    actor=ctx.actor,
                    source="slack",
                    provenance=Provenance(parent_event_ids=[called.id]),
                )
            )
            await session.commit()
            raise ToolError(f"Slack post failed: {exc}") from exc
        ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
        result_ev = Event.new(
            ToolResult(
                call_id=call_id,
                tool="post",
                ok=True,
                summary=f"{ref.channel}/{ref.ts}",
                duration_ms=ms,
            ),
            actor=ctx.actor,
            source="slack",
            provenance=Provenance(parent_event_ids=[called.id], tool_call_ids=[call_id]),
        )
        await store.append(result_ev)
        await session.commit()
    return PostOutput(channel=ref.channel, ts=ref.ts, event_id=result_ev.id)


# ---- suggest --------------------------------------------------------------------------------


async def suggest(ctx: ToolContext, inp: SuggestInput) -> SuggestOutput:
    """Rank who should review a change, or who knows about something. Deterministic, no model, and
    nothing is sent to anyone."""
    try:
        policy = parse_policy(inp.policy)
    except ValueError as exc:
        raise ToolError(f"invalid .relay/policy.toml: {exc}") from exc
    review = policy.review
    if review.mode == "off":
        # The team switched this off for the repository: answer, and record no suggestion. The
        # call itself is still audited, like every state-changing tool call, without file text.
        return SuggestOutput(
            event_id=None,
            needs_review=NeedsReview(
                value=False, reason="review suggestions are off for this repository"
            ),
            candidates=[],
            unmapped=[],
            request_via=review.request_via,
        )

    rules = parse_codeowners(inp.codeowners or "")
    per_path = len(rules) + len(review.ignore)
    if per_path * len(inp.paths) > MATCH_BUDGET:
        raise ToolError(
            f"too much to match: {len(rules)} CODEOWNERS rules and {len(review.ignore)} ignore"
            f" patterns x {len(inp.paths)} changed files; send at most"
            f" {MATCH_BUDGET // per_path} paths"
        )
    # Pattern matching is plain CPU work, so it runs off the event loop, and it stops itself
    # when a file written to be slow would otherwise keep a thread busy.
    try:
        owners = await asyncio.to_thread(
            match_paths, inp.paths, review.ignore, rules, cpu_seconds=MATCH_CPU_SECONDS
        )
    except TimeoutError as exc:
        raise ToolError(
            "matching these patterns took too long; send fewer paths, or check the CODEOWNERS"
            " and policy files for very long wildcard patterns"
        ) from exc

    candidates: list[SuggestionCandidate] = []
    unmapped: list[str] = []
    logins: dict[str, str] = {}
    async with ctx.db.session() as session:
        if inp.kind == "contact":
            needs = None
        elif owners:  # empty when the ignore list covers every path
            needs = NeedsReview(value=True, reason="changed files outside the ignore list")
        else:
            needs = NeedsReview(value=False, reason="every changed file is on the ignore list")
        if needs is None or needs.value:
            identities = {o for found in set(owners.values()) for o in found} | set(inp.authors)
            mapped, unmapped = await resolve_identities(session, identities)
            author, _ = await resolve_identities(session, [inp.pr_author or ""])
            commits: dict[str, int] = {}
            for who, count in inp.authors.items():
                if who in mapped:
                    commits[mapped[who]] = commits.get(mapped[who], 0) + count
            ranked = score_reviewers(
                files_by_user=files_owned(owners, mapped),
                total_files=len(owners),
                commits_by_user=commits,
                total_commits=sum(inp.authors.values()),
                exclude={ctx.user_id, *author.values()},
                files_are="changed files" if inp.kind == "review" else "files",
            )
            if inp.topics:
                ranked = score_contacts(
                    ranked,
                    await topic_evidence(session, inp.topics),
                    topics=len(inp.topics),
                    requester=ctx.user_id,
                    now=datetime.now(UTC),
                )
            candidates = [
                SuggestionCandidate(
                    user=s.user,
                    score=round(s.score, 3),
                    reasons=list(s.reasons),
                    event_ids=list(s.event_ids),
                )
                for s in ranked[: inp.limit]
            ]
            if candidates:
                rows = await session.execute(
                    select(UserRow.id, UserRow.github_login).where(
                        UserRow.id.in_([c.user for c in candidates])
                    )
                )
                # Agents put this in a `gh` command, and an older row may hold anything.
                logins = {
                    user_id: login for user_id, login in rows.all() if is_github_login(login or "")
                }
                # A login that two members claim may be the other one's.
                known, _ = await resolve_identities(session, logins.values())
                logins = {user: login for user, login in logins.items() if known.get(login) == user}

        ev = Event.new(
            SuggestionMade(
                kind=inp.kind,
                repo=inp.repo,
                pr=inp.pr,
                pr_author=inp.pr_author,
                paths=list(inp.paths),
                topics=redact(inp.topics),
                summary=redact(inp.summary) if inp.summary else None,
                needs_review=needs.value if needs else None,
                needs_review_reason=needs.reason if needs else None,
                candidates=candidates,
                unmapped=unmapped,
                authors=dict(inp.authors) if owners else {},
            ),
            actor=ctx.actor,
            source=_source_for(ctx),
        )
        await EventStore(session).append(ev)
        await session.commit()
    return SuggestOutput(
        event_id=ev.id,
        needs_review=needs,
        candidates=[
            ReviewerCandidate(
                user=c.user, github_login=logins.get(c.user), score=c.score, reasons=c.reasons
            )
            for c in candidates
        ],
        unmapped=unmapped,
        request_via=review.request_via if inp.kind == "review" else None,
    )


__all__ = [
    "Actor",
    "ask",
    "decisions",
    "events",
    "items",
    "my_items",
    "post",
    "recall",
    "report",
    "request_approval",
    "suggest",
]
