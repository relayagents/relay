"""Poll GitHub independently per repository. Commit observations before notifying people."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from html import escape
from typing import Any

import httpx
import structlog
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.connectors.github.watcher import GitHub, canonical_repo
from relayagents.core.events import (
    Actor,
    Event,
    OverlapDetected,
    PullClosed,
    PullMerged,
    PullOpened,
    PullSnapshot,
    PullUpdated,
)
from relayagents.core.models import OverlapRow, PendingOverlapRow, PullCursorRow, PullRequestRow
from relayagents.core.permissions import policy_for
from relayagents.core.projections import apply, open_pulls
from relayagents.core.protocols import CodeHost, PullRequest
from relayagents.core.queue import WORKER_QUEUE
from relayagents.core.repo_policy import OverlapPolicy, parse_policy
from relayagents.core.store import EventStore
from relayagents.core.suggestions import MATCH_CPU_SECONDS, match_paths, resolve_identities
from relayagents.tools.context import Services

log = structlog.get_logger()
GITHUB = Actor.system("relay.github")


class WatchSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RELAY_GITHUB_", env_file=".env", extra="ignore")
    repositories: str = ""
    watch_token: SecretStr = SecretStr("")
    interval_minutes: int = Field(default=5, ge=1)

    @property
    def repos(self) -> set[str]:
        return {canonical_repo(s) for s in self.repositories.split(",") if s.strip()}


async def schedule_polls(ctx: dict[str, Any]) -> None:
    settings: WatchSettings = ctx["watch"]
    if not settings.repos:
        return
    if not settings.watch_token.get_secret_value():
        log.warning("watcher.missing_token")
        return
    threshold = datetime.now(UTC) - timedelta(minutes=settings.interval_minutes)
    async with ctx["services"].db.session() as session:
        recent = set(
            await session.scalars(
                select(PullCursorRow.repo).where(PullCursorRow.checked_at > threshold)
            )
        )
    for repo in sorted(settings.repos - recent):
        await ctx["redis"].enqueue_job(
            "poll_repository", repo, _job_id=f"watch:{repo}", _queue_name=WORKER_QUEUE
        )


async def poll_repository(ctx: dict[str, Any], repo: str) -> None:
    settings: WatchSettings = ctx["watch"]
    if repo not in settings.repos or not settings.watch_token.get_secret_value():
        return
    async with httpx.AsyncClient(
        headers={
            "Authorization": f"Bearer {settings.watch_token.get_secret_value()}",
            "Accept": "application/vnd.github+json",
        },
        timeout=30,
    ) as client:
        await poll(
            ctx["services"], GitHub(client), repo, interval_minutes=settings.interval_minutes
        )


def snapshot(repo: str, pr: PullRequest) -> PullSnapshot:
    return PullSnapshot(
        repo=repo,
        number=pr.number,
        author=pr.author,
        title=pr.title,
        paths=sorted(set(pr.paths)),
        draft=pr.draft,
        updated_at=pr.updated_at,
        closed_by=pr.closed_by,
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
        if current.closed_at <= start or (old and old.closed_at == current.closed_at):
            return []
        if not old and pr.created_at > start and not current.draft:
            changes.append(PullOpened(**{**fields, "closed_at": None, "closed_by": None}))
        changes.append((PullMerged if pr.merged_at else PullClosed)(**fields))
    elif not old or old.closed_at or (old.draft and not current.draft):
        # Drafts have paths for overlap but no opening until first seen ready.
        # An old PR missing from the baseline may have reopened between polls.
        ready = not current.draft and (old is not None or pr.created_at > start)
        changes.append((PullOpened if ready else PullUpdated)(**fields))
    elif old.paths != current.paths or old.draft != current.draft:
        changes.append(PullUpdated(**fields))
    return changes


def new_overlaps(
    before: dict[int, PullSnapshot],
    after: dict[int, PullSnapshot],
    changed: set[int],
    policy: OverlapPolicy,
) -> list[OverlapDetected]:
    """Index by path so unrelated PRs are never compared. Suppress existing baseline pairs."""
    if policy.mode == "off" or not changed:
        return []
    paths = {path for n in changed if n in after for path in after[n].paths}
    paths.update(path for n in changed if n in before for path in before[n].paths)
    included = match_paths(sorted(paths), policy.ignore, [], cpu_seconds=MATCH_CPU_SECONDS)
    by_path: dict[str, list[int]] = defaultdict(list)
    for number, pr in after.items():
        for path in pr.paths:
            if path in included:
                by_path[path].append(number)
    shared: dict[tuple[int, int], list[str]] = defaultdict(list)
    for path, numbers in by_path.items():
        for a in numbers:
            if a not in changed:
                continue
            for b in numbers:
                if (
                    a == b
                    or (b in changed and b < a)
                    or after[a].author.lower() == after[b].author.lower()
                ):
                    continue
                shared[min(a, b), max(a, b)].append(path)
    result = []
    for (a, b), files in sorted(shared.items()):
        if a in before and b in before:
            common = set(before[a].paths).intersection(before[b].paths)
            if not common.isdisjoint(included):
                continue
        result.append(OverlapDetected(repo=after[a].repo, first=a, second=b, paths=sorted(files)))
    return result


def overlap_message(repo: str, paths: list[str], own: int, other: int) -> str:
    shown = [escape(" ".join(p.split())[:180], quote=False) for p in paths[:10]]
    if len(paths) > len(shown):
        shown.append(f"and {len(paths) - len(shown)} more")
    return (
        f"Relay noticed that your {repo}#{own} and https://github.com/{repo}/pull/{other} "
        "both change these files:\n" + "\n".join(shown)
    )


async def record(session: AsyncSession, event: Event) -> None:
    await EventStore(session).append(event)
    await apply(session, event)


async def poll(
    services: Services,
    host: CodeHost,
    repo: str,
    *,
    now: datetime | None = None,
    interval_minutes: int = 5,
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
    policy = parse_policy(batch.policy)
    fresh_until = now + timedelta(minutes=3 * interval_minutes)
    async with services.db.session() as session:
        if watermark is None:
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            await session.execute(
                insert(PullCursorRow)
                .values(
                    repo=repo,
                    started_at=now,
                    checked_at=now,
                    fresh_until=fresh_until,
                    baseline={
                        str(pr.number): snapshot(repo, pr).model_dump(mode="json")
                        for pr in batch.pulls
                        if not (pr.closed_at or pr.merged_at)
                    },
                )
                .on_conflict_do_nothing()
            )
            await session.commit()
            return
        if now <= watermark:
            return
        # Claim this exact watermark atomically, including on SQLite where FOR UPDATE
        # is ignored. A failed projection or policy match rolls back the claim too.
        cursor = await session.scalar(
            update(PullCursorRow)
            .where(PullCursorRow.repo == repo, PullCursorRow.checked_at == watermark)
            .values(checked_at=now, fresh_until=fresh_until)
            .returning(PullCursorRow)
        )
        if cursor is None:
            return
        if not batch.pulls and not await session.scalar(
            select(PendingOverlapRow.repo).where(PendingOverlapRow.repo == repo).limit(1)
        ):
            await session.commit()
            return
        before = await open_pulls(session, repo)
        after = before.copy()
        changed: set[int] = set()
        baseline = cursor.baseline.copy()
        logins = {p.author for p in before.values()} | {pr.author for pr in batch.pulls}
        mapped, _ = await resolve_identities(session, logins)
        for pr in batch.pulls:
            old = before.get(pr.number)
            if old is None:
                row = await session.get(PullRequestRow, (repo, pr.number))
                if row:
                    old = PullSnapshot.model_validate(row.snapshot)
            current = snapshot(repo, pr)
            actor = Actor.human(mapped[pr.author]) if pr.author in mapped else GITHUB
            for change in transitions(old, current, pr, cursor.started_at):
                await record(session, Event.new(change, actor=actor, source="github", ts=now))
                baseline.pop(str(pr.number), None)
                changed.add(pr.number)
                if change.closed_at:
                    after.pop(pr.number, None)
                else:
                    after[pr.number] = current
        pairs = await asyncio.to_thread(new_overlaps, before, after, changed, policy.overlap)
        for pair in pairs:
            if await session.get(OverlapRow, (repo, pair.first, pair.second)):
                continue
            await record(session, Event.new(pair, actor=GITHUB, source="github", ts=now))
            for own, other in ((pair.first, pair.second), (pair.second, pair.first)):
                user = mapped.get(after[own].author)
                if user:
                    session.add(PendingOverlapRow(repo=repo, own=own, other=other, recipient=user))
        cursor.baseline = baseline
        await session.commit()

    await deliver_pending(services, repo, after, mapped, policy.overlap)


async def deliver_pending(
    services: Services,
    repo: str,
    pulls: dict[int, PullSnapshot],
    mapped: dict[str, str],
    policy: OverlapPolicy,
) -> None:
    """Recover unattempted deliveries on the next poll. Check current policy and bindings."""
    async with services.db.session() as session:
        pending = (
            await session.scalars(
                select(PendingOverlapRow)
                .where(PendingOverlapRow.repo == repo)
                .order_by(PendingOverlapRow.own, PendingOverlapRow.other)
            )
        ).all()
    for item in pending:
        own, other, user = item.own, item.other, item.recipient
        paths = []
        if (
            policy_for("slack.dm.overlap") == "auto"
            and policy.mode == "dm"
            and own in pulls
            and other in pulls
            and mapped.get(pulls[own].author) == user
        ):
            common = sorted(set(pulls[own].paths).intersection(pulls[other].paths))
            paths = list(
                await asyncio.to_thread(
                    match_paths, common, policy.ignore, [], cpu_seconds=MATCH_CPU_SECONDS
                )
            )
        # Claim just one recipient before external I/O. After a timeout Slack may
        # already have delivered, so never repeat an attempted send.
        async with services.db.session() as session:
            claimed = await session.scalar(
                delete(PendingOverlapRow)
                .where(
                    PendingOverlapRow.repo == repo,
                    PendingOverlapRow.own == own,
                    PendingOverlapRow.other == other,
                )
                .returning(PendingOverlapRow.recipient)
            )
            await session.commit()
        if claimed != user or not paths or services.chat is None:
            continue
        try:
            await services.chat.dm(user, overlap_message(repo, paths, own, other))
        except Exception as exc:
            log.warning("watcher.dm_failed", repo=repo, user=user, error=type(exc).__name__)
