"""Watch GitHub repositories and tell authors whose open pull requests touch the same files.

Each repository is polled by its own job. A poll commits everything it saw in one transaction and
only then sends messages: a crash in between loses a message, and nothing can send one twice.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

import httpx
import structlog
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.connectors.github.watcher import GitHub, RateLimitError, canonical_repo
from relayagents.connectors.slack.chat import plain
from relayagents.core.events import (
    Actor,
    Event,
    OverlapDetected,
    Payload,
    PullClosed,
    PullMerged,
    PullOpened,
    PullSnapshot,
    PullUpdated,
)
from relayagents.core.models import OverlapRow, PullCursorRow, PullRequestRow
from relayagents.core.projections import apply, open_pulls
from relayagents.core.protocols import CodeHost, PullRequest
from relayagents.core.queue import WORKER_QUEUE
from relayagents.core.repo_policy import OverlapPolicy
from relayagents.core.store import EventStore
from relayagents.core.suggestions import MATCH_CPU_SECONDS, match_paths, resolve_identities
from relayagents.tools.context import Services

log = structlog.get_logger()

# Every watcher event is Relay's observation. The author's login is in the payload, because
# anyone can claim any GitHub login (#27) and the log cannot be corrected afterwards.
GITHUB = Actor.system("relay.github")

MAX_TITLE = 200  # characters kept of a title
SHOWN_OVERLAPS = 5  # in one message
SHOWN_FILES = 3  # for each of them

# Redis keys. GitHub limits the token, not a repository, so one key pauses all of them.
PAUSED = "relay:github:paused"
LIMITS_IN_A_ROW = "relay:github:limits"
MIN_PAUSE_S = 60
MAX_PAUSE_S = 3600


class WatchSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RELAY_GITHUB_", env_file=".env", extra="ignore")
    repositories: str = ""
    watch_token: SecretStr = SecretStr("")
    interval_minutes: int = Field(default=5, ge=1)

    @property
    def token(self) -> str:
        """Empty unless a header can carry it: httpx quotes a value it refuses in its error."""
        token = self.watch_token.get_secret_value().strip()
        return token if re.fullmatch(r"[!-~]+", token) else ""

    @property
    def repos(self) -> set[str]:
        """A misspelled entry is left out, so that it does not stop the others."""
        repos = set()
        for entry in filter(None, map(str.strip, self.repositories.split(","))):
            try:
                repos.add(canonical_repo(entry))
            except ValueError:
                log.warning("watcher.bad_repository", entry=entry)
        return repos


async def schedule_polls(ctx: dict[str, Any]) -> None:
    settings: WatchSettings = ctx["watch"]
    repos = settings.repos
    if not repos or await ctx["redis"].exists(PAUSED):
        return
    if not settings.token:
        log.warning("watcher.missing_token")
        return
    threshold = datetime.now(UTC) - timedelta(minutes=settings.interval_minutes)
    async with ctx["services"].db.session() as session:
        recent = await session.scalars(
            select(PullCursorRow.repo).where(PullCursorRow.checked_at > threshold)
        )
        due = repos.difference(recent)
    for repo in sorted(due):
        await ctx["redis"].enqueue_job(
            "poll_repository", repo, _job_id=f"watch:{repo}", _queue_name=WORKER_QUEUE
        )


async def poll_repository(ctx: dict[str, Any], repo: str) -> None:
    settings: WatchSettings = ctx["watch"]
    if repo not in settings.repos or not settings.token or await ctx["redis"].exists(PAUSED):
        return
    headers = {
        "Authorization": f"Bearer {settings.token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        async with httpx.AsyncClient(headers=headers, timeout=30) as client:
            await poll(ctx["services"], GitHub(client), repo)
    except RateLimitError as limit:
        await pause(ctx["redis"], limit.wait_s)


async def pause(redis: Any, asked_s: float) -> None:
    """Stop polling for as long as GitHub asked, and longer each time a limit follows a limit."""
    if not await redis.set(PAUSED, 1, ex=MAX_PAUSE_S, nx=True):
        return  # another repository's poll ran into the same limit
    limits = await redis.incr(LIMITS_IN_A_ROW)
    seconds = ceil(min(max(asked_s, MIN_PAUSE_S * 2 ** (limits - 1)), MAX_PAUSE_S))
    await redis.expire(PAUSED, seconds)
    await redis.expire(LIMITS_IN_A_ROW, 2 * seconds)
    log.warning("watcher.rate_limited", seconds=seconds)


def snapshot(repo: str, pr: PullRequest, old: PullSnapshot | None = None) -> PullSnapshot:
    known = old.paths if old else []
    return PullSnapshot(
        repo=repo,
        number=pr.number,
        author=pr.author,
        title=pr.title[:MAX_TITLE],
        paths=known if pr.paths is None else pr.paths,
        draft=pr.draft,
        updated_at=pr.updated_at,
        closed_at=pr.merged_at or pr.closed_at,
    )


def transitions(
    old: PullSnapshot | None,
    current: PullSnapshot,
    pr: PullRequest,
    start: datetime,
) -> list[PullSnapshot]:
    """A short-lived PR may both open and merge between two polls."""
    if old and current.updated_at < old.updated_at:
        return []
    fields = current.model_dump()
    changes: list[PullSnapshot] = []
    if current.closed_at:
        # Closed before watching began, and never seen open: no news.
        if (current.closed_at <= start) if not old else (old.closed_at == current.closed_at):
            return []
        if not old and pr.created_at > start and not current.draft:
            changes.append(PullOpened(**{**fields, "closed_at": None}))
        changes.append((PullMerged if pr.merged_at else PullClosed)(**fields))
    elif not old or old.closed_at or (old.draft and not current.draft):
        # Drafts have paths for overlap but no opening until first seen ready. One created before
        # watching began and not in the baseline was closed then, so it has reopened.
        changes.append((PullUpdated if current.draft else PullOpened)(**fields))
    elif old.paths != current.paths or old.draft != current.draft:
        changes.append(PullUpdated(**fields))
    return changes


def new_overlaps(
    before: dict[int, PullSnapshot],
    after: dict[int, PullSnapshot],
    changed: set[int],
    policy: OverlapPolicy,
) -> list[OverlapDetected]:
    """Pairs by different authors that began to share a file. Only paths that two pull requests
    share are matched against the ignore list. ``TimeoutError`` if even that is too slow."""
    if policy.mode == "off":
        return []
    by_path: dict[str, list[int]] = defaultdict(list)
    for number, pr in after.items():
        for path in pr.paths:
            by_path[path].append(number)
    moved = changed & after.keys()
    candidates = sorted({p for n in moved for p in after[n].paths if len(by_path[p]) > 1})
    counted = match_paths(candidates, policy.ignore, [], cpu_seconds=MATCH_CPU_SECONDS)
    shared: dict[tuple[int, int], set[str]] = defaultdict(set)
    for a in moved:
        for path in counted.keys() & after[a].paths:
            for b in by_path[path]:
                if after[a].author.lower() != after[b].author.lower():
                    shared[min(a, b), max(a, b)].add(path)
    result = []
    for (a, b), paths in sorted(shared.items()):
        known = [paths.intersection(before[n].paths) for n in (a, b) if n in before]
        shared_already = len(known) == 2 and known[0] & known[1]
        if not shared_already:
            result.append(
                OverlapDetected(repo=after[a].repo, first=a, second=b, paths=sorted(paths))
            )
    return result


async def record(session: AsyncSession, payload: Payload, now: datetime) -> None:
    event = Event.new(payload, actor=GITHUB, source="github", ts=now)
    await EventStore(session).append(event)
    await apply(session, event)


async def poll(
    services: Services, host: CodeHost, repo: str, *, now: datetime | None = None
) -> None:
    repo = canonical_repo(repo)
    now = now or datetime.now(UTC)
    async with services.db.session() as session:
        watermark = await session.scalar(
            select(PullCursorRow.checked_at).where(PullCursorRow.repo == repo)
        )
    # Take the watermark before fetching. Re-read a boundary window for clock skew
    # and GitHub's second-resolution timestamps. Never hold a DB lock during HTTP.
    batch = await host.changes(repo, watermark - timedelta(minutes=1) if watermark else None)
    if watermark is None:
        await start_watching(services, repo, batch.pulls, now)
        return
    policy = batch.policy.overlap if batch.policy else OverlapPolicy(mode="off")
    announce: list[OverlapDetected] = []
    async with services.db.session() as session:
        # Claim this exact watermark atomically, including on SQLite where FOR UPDATE
        # is ignored. A failure below rolls back the claim too.
        cursor = await session.scalar(
            update(PullCursorRow)
            .where(PullCursorRow.repo == repo, PullCursorRow.checked_at == watermark)
            .values(checked_at=now)
            .returning(PullCursorRow)
        )
        if cursor is None:
            return  # another poll already recorded this window
        before = await open_pulls(session, repo)
        after = before.copy()
        baseline = cursor.baseline.copy()
        changed: set[int] = set()
        for pr in batch.pulls:
            row = await session.get(PullRequestRow, (repo, pr.number))
            old = PullSnapshot.model_validate(row.snapshot) if row else before.get(pr.number)
            current = snapshot(repo, pr, old)
            for change in transitions(old, current, pr, cursor.started_at):
                await record(session, change, now)
                baseline.pop(str(pr.number), None)
                changed.add(pr.number)
                if change.closed_at:
                    after.pop(pr.number, None)
                else:
                    after[pr.number] = current
        cursor.baseline = baseline
        try:
            pairs = await asyncio.to_thread(new_overlaps, before, after, changed, policy)
        except TimeoutError:
            # The next poll would find the same files just as slow, so go on without them.
            log.warning("watcher.overlap_skipped", repo=repo, reason="ignore patterns too slow")
            pairs = []
        for pair in pairs:
            if not await session.get(OverlapRow, (repo, pair.first, pair.second)):
                await record(session, pair, now)
                announce.append(pair)
        await session.commit()
    await tell_authors(services, repo, announce, after)


async def start_watching(
    services: Services, repo: str, pulls: list[PullRequest], now: datetime
) -> None:
    """The first poll records what is open and says nothing about it."""
    baseline = {str(pr.number): snapshot(repo, pr).model_dump(mode="json") for pr in pulls}
    async with services.db.session() as session:
        session.add(PullCursorRow(repo=repo, started_at=now, checked_at=now, baseline=baseline))
        try:
            await session.commit()
        except IntegrityError:
            log.info("watcher.already_started", repo=repo)  # by a poll at the same time


async def tell_authors(
    services: Services, repo: str, pairs: list[OverlapDetected], pulls: dict[int, PullSnapshot]
) -> None:
    """One message per author with every new overlap of theirs. A failed message is not sent again:
    Slack may have it."""
    if services.chat is None or not pairs:
        return
    async with services.db.session() as session:
        logins = {pulls[number].author for pair in pairs for number in (pair.first, pair.second)}
        people, _ = await resolve_identities(session, logins)
    lines: dict[str, list[str]] = defaultdict(list)
    for pair in pairs:
        for own, other in ((pair.first, pair.second), (pair.second, pair.first)):
            if user := people.get(pulls[own].author):
                lines[user].append(overlap_line(repo, own, pulls[other], pair.paths))
    for user, found in lines.items():
        shown = found[:SHOWN_OVERLAPS]
        if len(found) > len(shown):
            shown.append(f"…and {len(found) - len(shown)} more.")
        text = f"Other open pull requests in {repo} change the same files as yours:"
        try:
            await services.chat.dm(user, "\n".join([text, *shown]))
        except Exception as exc:
            log.warning("watcher.dm_failed", repo=repo, user=user, error=type(exc).__name__)


def overlap_line(repo: str, own: int, other: PullSnapshot, paths: list[str]) -> str:
    files = ", ".join(f"`{plain(path)}`" for path in paths[:SHOWN_FILES])
    if len(paths) > SHOWN_FILES:
        files += f" and {len(paths) - SHOWN_FILES} more"
    link = f"<https://github.com/{repo}/pull/{other.number}|#{other.number}>"
    return f"• your #{own} and {link} by {plain(other.author)}: {files}"
