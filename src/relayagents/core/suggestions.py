"""Who should hear about a change: mapping identities to members, and ranking them (ADR-0014).

Deterministic code, no model. ``score_reviewers`` is pure; ``resolve_identities`` reads ``users``.
A score ranks candidates against each other. It is not a probability.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core.codeowners import OwnerRule, matches
from relayagents.core.models import UserRow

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

# How the ranking weighs its two signals; score_reviewers has the formula.
WEIGHT_OWNERSHIP = 1.0  # owning the changed files (CODEOWNERS)
WEIGHT_FAMILIARITY = 1.0  # having written recent commits to them

# GitHub's private commit address: "12345+login@users.noreply.github.com", or without the id.
_NOREPLY = re.compile(r"^(?:\d+\+)?([a-z0-9-]+)@users\.noreply\.github\.com$")


@dataclass(frozen=True)
class Scored:
    user: str
    score: float
    reasons: tuple[str, ...]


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
            reasons.append(f"code owner of {files} of {total_files} changed files")
        if commits and total_commits > 0:
            reasons.append(f"wrote {commits} of the last {total_commits} commits to these files")
        scored.append(Scored(user=user, score=score, reasons=tuple(reasons)))
    return sorted(scored, key=lambda s: (-s.score, s.user))
