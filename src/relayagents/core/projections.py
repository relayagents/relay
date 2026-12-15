"""Projections: read models derived from the event log.

``apply(session, event)`` is called on every append. ``rebuild(session, store)`` truncates and
replays. Projections must be pure functions of the log so that ``relay replay`` is safe.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    DecisionMade,
    Event,
    OverlapDetected,
    PullSnapshot,
    SuggestionMade,
    SuggestionResolved,
)
from relayagents.core.models import (
    ActionItemRow,
    DecisionRow,
    OverlapRow,
    PullCursorRow,
    PullRequestRow,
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
        session.add(OverlapRow(repo=p.repo, first=p.first, second=p.second, event_id=event.id))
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
        await apply_resolution(session, event)
    await session.flush()


async def apply_resolution(session: AsyncSession, event: Event) -> bool:
    """Apply one ``suggestion.resolved``. True if it resolved the suggestion; False if the
    suggestion is unknown or was already resolved, in which case nothing changes.

    Only the first resolution counts, so a replay matches live state. Two answers can arrive
    together (a retry, or a person's CLI and their agent), so the claim is one conditional UPDATE
    and the counts are incremented in SQL: reading the row first and writing later would let both
    through, and would lose increments when two transactions count for the same person.

    Being picked counts for a person. Being the top suggestion and passed over (someone else was
    picked, or it was declined as the wrong person) counts against them; other declines do not.
    """
    p = event.payload
    if not isinstance(p, SuggestionResolved):
        raise TypeError(f"not a suggestion.resolved event: {event.type}")
    claimed = await session.execute(
        update(SuggestionRow)
        .where(SuggestionRow.id == p.suggestion_id, SuggestionRow.status == "open")
        .values(status=p.outcome, chosen=p.chosen, resolved_at=event.ts)
    )
    if not claimed.rowcount:  # type: ignore[attr-defined]
        return False
    kind, requester, top = (
        await session.execute(
            select(SuggestionRow.kind, SuggestionRow.requester, SuggestionRow.top_candidate).where(
                SuggestionRow.id == p.suggestion_id
            )
        )
    ).one()
    if p.outcome in ("accepted", "changed") and p.chosen:
        await _count(session, p.chosen, kind, requester, accepted=1)
    passed_over = (p.outcome == "changed" and top != p.chosen) or (
        p.outcome == "declined" and p.reason == "wrong_person"
    )
    if top and passed_over:
        await _count(session, top, kind, requester, rejected=1)
    return True


async def _count(
    session: AsyncSession,
    user_id: str,
    kind: str,
    requester: str,
    *,
    accepted: int = 0,
    rejected: int = 0,
) -> None:
    """Add to one person's counts in a single statement, creating the row if it is the first."""
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(SuggestionStatRow).values(
        user_id=user_id, kind=kind, requester=requester, accepted=accepted, rejected=rejected
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[
                SuggestionStatRow.user_id,
                SuggestionStatRow.kind,
                SuggestionStatRow.requester,
            ],
            set_={
                "accepted": SuggestionStatRow.accepted + accepted,
                "rejected": SuggestionStatRow.rejected + rejected,
            },
        )
    )


async def rebuild(session: AsyncSession, store: EventStore) -> int:
    await session.execute(delete(ActionItemRow))
    await session.execute(delete(DecisionRow))
    await session.execute(delete(OverlapRow))
    await session.execute(delete(PullRequestRow))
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
    # Columns, not entities: the counts are written by SQL increments, and an entity already in
    # this session would keep the numbers it was loaded with.
    rows = await session.execute(
        select(
            SuggestionStatRow.user_id, SuggestionStatRow.accepted, SuggestionStatRow.rejected
        ).where(SuggestionStatRow.kind == kind)
    )
    totals: dict[str, tuple[int, int]] = {}
    for user_id, row_accepted, row_rejected in rows.all():
        accepted, rejected = totals.get(user_id, (0, 0))
        totals[user_id] = (
            accepted + (row_accepted if cap is None else min(row_accepted, cap)),
            rejected + (row_rejected if cap is None else min(row_rejected, cap)),
        )
    return totals


def utcnow() -> datetime:
    return datetime.now(UTC)


async def open_pulls(
    session: AsyncSession, repo: str, *, fresh_at: datetime | None = None
) -> dict[int, PullSnapshot]:
    """Open PRs, including the silent baseline until each PR first changes."""
    cursor = await session.get(PullCursorRow, repo)
    if fresh_at and (cursor is None or cursor.fresh_until < fresh_at):
        return {}
    pulls = (
        {int(k): PullSnapshot.model_validate(v) for k, v in cursor.baseline.items()}
        if cursor
        else {}
    )
    rows = await session.scalars(
        select(PullRequestRow.snapshot).where(
            PullRequestRow.repo == repo, PullRequestRow.is_open.is_(True)
        )
    )
    for data in rows:
        pull = PullSnapshot.model_validate(data)
        pulls[pull.number] = pull
    return pulls
