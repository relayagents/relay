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
    SuggestionMade,
    SuggestionResolved,
)
from relayagents.core.models import (
    ActionItemRow,
    DecisionRow,
    SuggestionRow,
    SuggestionStatRow,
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
    elif isinstance(p, SuggestionMade):
        if await session.get(SuggestionRow, p.suggestion_id) is None:
            session.add(
                SuggestionRow(
                    id=p.suggestion_id,
                    kind=p.kind,
                    requester=event.actor.user_id,
                    top_candidate=p.candidates[0].user if p.candidates else None,
                    status="open",
                    source_event_id=event.id,
                    created_at=event.ts,
                )
            )
    elif isinstance(p, SuggestionResolved):
        await _apply_resolution(session, p, event)
    await session.flush()


async def _apply_resolution(session: AsyncSession, p: SuggestionResolved, event: Event) -> None:
    """Only the first resolution of a known suggestion counts, so a replay matches live state.

    Being picked counts for a person. Being the top suggestion and passed over (someone else was
    picked, or it was declined as the wrong person) counts against them; other declines do not.
    """
    row = await session.get(SuggestionRow, p.suggestion_id)
    if row is None or row.status != "open":
        return
    row.status = p.outcome
    row.chosen = p.chosen
    row.resolved_at = event.ts
    top = row.top_candidate
    if p.outcome in ("accepted", "changed") and p.chosen:
        (await _stat(session, p.chosen, row.kind, row.requester)).accepted += 1
    passed_over = (p.outcome == "changed" and top != p.chosen) or (
        p.outcome == "declined" and p.reason == "wrong_person"
    )
    if top and passed_over:
        (await _stat(session, top, row.kind, row.requester)).rejected += 1


async def _stat(
    session: AsyncSession, user_id: str, kind: str, requester: str
) -> SuggestionStatRow:
    row = await session.get(SuggestionStatRow, (user_id, kind, requester))
    if row is None:
        row = SuggestionStatRow(
            user_id=user_id, kind=kind, requester=requester, accepted=0, rejected=0
        )
        session.add(row)
        await session.flush()
    return row


async def rebuild(session: AsyncSession, store: EventStore) -> int:
    await session.execute(delete(ActionItemRow))
    await session.execute(delete(DecisionRow))
    await session.execute(delete(SuggestionRow))
    await session.execute(delete(SuggestionStatRow))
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


async def suggestion_stats(
    session: AsyncSession, kind: str, *, cap: int | None = None
) -> dict[str, tuple[int, int]]:
    """``user_id -> (accepted, rejected)`` for one kind of suggestion, across the team.

    With ``cap``, each requester's outcomes count at most that many times for, and that many
    times against, one person. Ranking uses the capped totals; without ``cap`` the totals are raw.
    """
    rows = await session.scalars(select(SuggestionStatRow).where(SuggestionStatRow.kind == kind))
    totals: dict[str, tuple[int, int]] = {}
    for r in rows.all():
        accepted, rejected = totals.get(r.user_id, (0, 0))
        totals[r.user_id] = (
            accepted + (r.accepted if cap is None else min(r.accepted, cap)),
            rejected + (r.rejected if cap is None else min(r.rejected, cap)),
        )
    return totals


def utcnow() -> datetime:
    return datetime.now(UTC)
