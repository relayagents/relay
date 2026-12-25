"""Raw event log access. Agents publish to Relay by appending events here."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AfterValidator, BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.api.auth import events_read_principal, events_write_principal, get_services
from relayagents.core.events import (
    EVENT_TYPES,
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    DecisionMade,
    Event,
    ReportPosted,
)
from relayagents.core.indexing import index_later
from relayagents.core.models import ActionItemRow, DecisionRow
from relayagents.core.permissions import may_change_item
from relayagents.core.projections import apply as project
from relayagents.core.projections import item_owner
from relayagents.core.store import EventStore, check_since, parse_since
from relayagents.tools.context import Principal, Services

router = APIRouter(prefix="/v1/events", tags=["events"])

# Types an agent or human may publish directly. Everything else is produced by Relay itself
# (ingest, extraction, broker, approvals, standups, digests, tokens) and would be a forgery here.
PUBLISHABLE_TYPES: frozenset[str] = frozenset(
    {
        "report.posted",
        "question.opened",
        "question.answered",
        "action_item.created",
        "action_item.updated",
        "action_item.closed",
        "decision.made",
    }
)


async def _authorize(session: AsyncSession, event: Event, user_id: str) -> None:
    """Refuse an event the tools would not have written for this user (docs/permissions.md).

    The one check for every publishable type. It runs before anything is appended, because the
    log cannot take an event back.
    """
    p = event.payload
    if isinstance(p, ActionItemUpdated | ActionItemClosed | ReportPosted) and p.item_id is not None:
        # A change locks the item, so a concurrent reassignment cannot land between this check and
        # the change. Anyone may report on any item, so a report does not.
        changes = not isinstance(p, ReportPosted)
        item = await session.get(ActionItemRow, p.item_id, with_for_update=changes)
        if item is None:
            raise HTTPException(404, f"no such action item: {p.item_id}")
        owner = await item_owner(session, item)
        if changes and not may_change_item(owner, user_id):
            raise HTTPException(
                403, f"action item {item.id} is assigned to {owner}; only they can change it"
            )
    elif isinstance(p, ActionItemCreated):
        if p.assignee not in (None, user_id):
            raise HTTPException(403, "publish an action item for yourself, or leave it unassigned")
        if await session.get(ActionItemRow, p.item_id) is not None:
            raise HTTPException(409, f"action item {p.item_id} already exists")
    elif isinstance(p, DecisionMade):
        if p.supersedes is not None:
            raise HTTPException(403, "only extraction may supersede a decision (ADR-0005)")
        if set(p.decided_by) - {user_id}:
            raise HTTPException(403, "decided_by may name only you; leave it empty otherwise")
        if await session.get(DecisionRow, p.decision_id) is not None:
            raise HTTPException(409, f"decision {p.decision_id} already exists")


class AppendIn(BaseModel):
    """An event minus the fields Relay sets: id, ts, actor (from the token), source."""

    type: str | None = None
    payload: dict[str, Any]
    visibility: str = "team"
    thread_id: str | None = None
    provenance: dict[str, Any] | None = None


@router.post("", status_code=201)
async def append_event(
    body: AppendIn,
    principal: Annotated[Principal, Depends(events_write_principal)],
    services: Annotated[Services, Depends(get_services)],
) -> Event:
    etype = body.type or body.payload.get("type")
    if etype not in EVENT_TYPES:
        raise HTTPException(400, f"unknown event type {etype!r}")
    if etype not in PUBLISHABLE_TYPES:
        raise HTTPException(
            403,
            f"{etype} events are produced by Relay, not published by callers; allowed: {', '.join(sorted(PUBLISHABLE_TYPES))}",
        )
    try:
        event = Event.model_validate(
            {
                "type": etype,
                "payload": body.payload,
                "actor": principal.actor.model_dump(),
                "source": "api",
                "visibility": body.visibility,
                "thread_id": body.thread_id,
                "provenance": body.provenance or {},
            }
        )
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc
    async with services.db.session() as session:
        await _authorize(session, event, principal.user_id)
        try:
            await EventStore(session).append(event)
            await project(session, event)
            await session.commit()
        except IntegrityError as exc:
            # Another request took the new id after the check above. Nothing was committed.
            raise HTTPException(409, "that id already exists") from exc
    await index_later(services, [event])
    return event


@router.get("")
async def list_events(
    _: Annotated[Principal, Depends(events_read_principal)],
    services: Annotated[Services, Depends(get_services)],
    since: Annotated[str | None, AfterValidator(check_since)] = None,
    type: Annotated[list[str] | None, Query()] = None,
    thread: str | None = None,
    actor: str | None = None,
    after_seq: int | None = None,
    limit: int = Query(default=100, le=1000),
) -> list[Event]:
    async with services.db.session() as session:
        return await EventStore(session).query(
            since=parse_since(since),
            types=type,
            thread_id=thread,
            actor_id=actor,
            after_seq=after_seq,
            limit=limit,
        )


@router.get("/types")
async def event_types() -> list[str]:
    return list(EVENT_TYPES)


@router.get("/{event_id}")
async def get_event(
    event_id: str,
    _: Annotated[Principal, Depends(events_read_principal)],
    services: Annotated[Services, Depends(get_services)],
) -> Event:
    async with services.db.session() as session:
        ev = await EventStore(session).get(event_id)
    if ev is None:
        raise HTTPException(404, "no such event")
    return ev
