"""Projections: read models derived from the event log.

``apply(session, event)`` is called on every append. ``rebuild(session, store)`` truncates and
replays. Projections must be pure functions of the log so that ``relay replay`` is safe.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    DecisionMade,
    Event,
    OverlapDetected,
    PullSnapshot,
)
from relayagents.core.models import (
    ActionItemRow,
    DecisionRow,
    EventRow,
    MeetingRow,
    OverlapRow,
    PullCursorRow,
    PullRequestRow,
)
from relayagents.core.store import EventStore


async def apply(session: AsyncSession, event: Event) -> None:
    p = event.payload
    if isinstance(p, ActionItemCreated):
        existing = await session.get(ActionItemRow, p.item_id)
        if existing is None:
            session.add(
                ActionItemRow(
                    id=p.item_id,
                    title=p.title,
                    assignee=p.assignee,
                    status="open",
                    due=p.due,
                    details=p.details,
                    meeting_id=p.meeting_id,
                    source_event_id=event.id,
                    last_event_id=event.id,
                    created_at=event.ts,
                    updated_at=event.ts,
                )
            )
    elif isinstance(p, ActionItemUpdated):
        row = await session.get(ActionItemRow, p.item_id)
        if row is not None:
            if p.title is not None:
                row.title = p.title
            if p.assignee is not None:
                row.assignee = p.assignee
            if p.due is not None:
                row.due = p.due
            if p.status is not None:
                row.status = p.status
            row.last_event_id = event.id
            row.updated_at = event.ts
    elif isinstance(p, ActionItemClosed):
        row = await session.get(ActionItemRow, p.item_id)
        if row is not None:
            row.status = "closed"
            row.last_event_id = event.id
            row.updated_at = event.ts
    elif isinstance(p, DecisionMade):
        existing = await session.get(DecisionRow, p.decision_id)
        if existing is None:
            session.add(
                DecisionRow(
                    id=p.decision_id,
                    statement=p.statement,
                    topic=p.topic,
                    rationale=p.rationale,
                    decided_by=list(p.decided_by),
                    decided_at=event.ts,
                    supersedes=p.supersedes,
                    source_event_id=event.id,
                )
            )
        if p.supersedes:
            old = await session.get(DecisionRow, p.supersedes)
            if old is not None:
                old.superseded_by = p.decision_id
    elif isinstance(p, PullSnapshot):
        await session.merge(
            PullRequestRow(
                repo=p.repo,
                number=p.number,
                is_open=p.closed_at is None,
                snapshot=p.model_dump(mode="json", exclude={"type"}),
                last_event_id=event.id,
            )
        )
    elif isinstance(p, OverlapDetected):
        await session.merge(
            OverlapRow(repo=p.repo, first=p.first, second=p.second, event_id=event.id)
        )
    await session.flush()


async def rebuild(session: AsyncSession, store: EventStore) -> int:
    await session.execute(delete(ActionItemRow))
    await session.execute(delete(DecisionRow))
    await session.execute(delete(OverlapRow))
    await session.execute(delete(PullRequestRow))
    n = 0
    async for event in store.iter_all():
        await apply(session, event)
        n += 1
    return n


async def list_items(
    session: AsyncSession, *, assignee: str | None = None, status: str = "open", limit: int = 100
) -> list[ActionItemRow]:
    stmt = select(ActionItemRow)
    if assignee:
        stmt = stmt.where(ActionItemRow.assignee == assignee)
    if status == "open":
        stmt = stmt.where(ActionItemRow.status != "closed")
    elif status != "all":
        stmt = stmt.where(ActionItemRow.status == status)
    stmt = stmt.order_by(ActionItemRow.updated_at.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def list_decisions(
    session: AsyncSession,
    *,
    topic: str | None = None,
    since: datetime | None = None,
    limit: int = 50,
    current_only: bool = False,
) -> list[DecisionRow]:
    stmt = select(DecisionRow)
    if current_only:
        stmt = stmt.where(DecisionRow.superseded_by.is_(None))
    if topic:
        stmt = stmt.where(
            (DecisionRow.topic.ilike(f"%{topic}%")) | (DecisionRow.statement.ilike(f"%{topic}%"))
        )
    if since:
        stmt = stmt.where(DecisionRow.decided_at >= since)
    stmt = stmt.order_by(DecisionRow.decided_at.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def decision_meetings(
    session: AsyncSession, source_event_ids: list[str]
) -> dict[str, tuple[str, str | None]]:
    """For each decision event extracted from a meeting: ``(meeting_id, meeting title)``.
    Decisions a caller published are absent. The title is None if the meeting row is gone."""
    if not source_event_ids:
        return {}
    stmt = (
        select(EventRow.id, EventRow.thread_id, MeetingRow.title)
        .outerjoin(MeetingRow, MeetingRow.id == EventRow.thread_id)
        .where(
            EventRow.id.in_(source_event_ids),
            EventRow.source == "meeting",
            EventRow.thread_id.isnot(None),
        )
    )
    return {eid: (mid, title) for eid, mid, title in (await session.execute(stmt)).all()}


async def distinct_topics(session: AsyncSession, *, limit: int = 500) -> list[str]:
    """Topic names in use, most recently decided first."""
    stmt = (
        select(DecisionRow.topic, func.max(DecisionRow.decided_at).label("last"))
        .where(DecisionRow.topic.isnot(None))
        .group_by(DecisionRow.topic)
        .order_by(func.max(DecisionRow.decided_at).desc())
        .limit(limit)
    )
    return [t for t, _ in (await session.execute(stmt)).all()]


def utcnow() -> datetime:
    return datetime.now(UTC)


async def open_pulls(session: AsyncSession, repo: str) -> dict[int, PullSnapshot]:
    """Open PRs, including the silent baseline until each PR first changes."""
    cursor = await session.get(PullCursorRow, repo)
    rows = await session.scalars(
        select(PullRequestRow.snapshot).where(
            PullRequestRow.repo == repo, PullRequestRow.is_open.is_(True)
        )
    )
    pulls = map(PullSnapshot.model_validate, [*(cursor.baseline.values() if cursor else ()), *rows])
    return {pull.number: pull for pull in pulls}
