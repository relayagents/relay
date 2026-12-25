"""Raw event log access. Agents publish to Relay by appending events here."""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AfterValidator, BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.api.a2a_broker.broker import thread_participants
from relayagents.api.auth import events_read_principal, events_write_principal, get_services
from relayagents.core.events import (
    EVENT_TYPES,
    ActionItemClosed,
    ActionItemCreated,
    ActionItemUpdated,
    DecisionMade,
    Event,
    QuestionAnswered,
    QuestionOpened,
    ReportPosted,
)
from relayagents.core.indexing import index_later
from relayagents.core.models import ActionItemRow, DecisionRow, EventRow, MeetingRow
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
    p, cited = event.payload, event.provenance
    if cited.segment_ids or cited.tool_call_ids:
        raise HTTPException(403, "only Relay may set provenance segment_ids or tool_call_ids")
    if cited.parent_event_ids:
        parents = set(cited.parent_event_ids)
        known = await session.scalars(select(EventRow.id).where(EventRow.id.in_(parents)))
        if missing := parents.difference(known):
            raise HTTPException(404, f"no such event: {min(missing)}")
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
        if isinstance(p, ActionItemUpdated):
            # Only work a meeting gave can be handed on, and only as the meeting put it. Otherwise
            # an update could do what creating an item for a teammate may not.
            created = await EventStore(session).get(item.source_event_id)
            from_meeting = created is not None and created.source == "meeting"
            if from_meeting and p.title not in (None, item.title):
                raise HTTPException(
                    403, f"action item {item.id} is from a meeting; its title cannot be changed"
                )
            if not from_meeting and p.assignee not in (None, user_id):
                raise HTTPException(
                    403, f"action item {item.id} is not from a meeting; assign it only to yourself"
                )
    elif isinstance(p, ActionItemCreated):
        if p.assignee not in (None, user_id):
            raise HTTPException(403, "publish an action item for yourself, or leave it unassigned")
        if p.meeting_id is not None:
            raise HTTPException(403, "only extraction may set an item's meeting_id")
        await _claim_new_id(session, p.item_id, "item_")
        if await session.get(ActionItemRow, p.item_id) is not None:
            raise HTTPException(409, f"action item {p.item_id} already exists")
    elif isinstance(p, DecisionMade):
        if p.supersedes is not None:
            raise HTTPException(403, "only extraction may supersede a decision (ADR-0005)")
        if set(p.decided_by) - {user_id}:
            raise HTTPException(403, "decided_by may name only you; leave it empty otherwise")
        await _claim_new_id(session, p.decision_id, "dec_")
        if await session.get(DecisionRow, p.decision_id) is not None:
            raise HTTPException(409, f"decision {p.decision_id} already exists")
    elif isinstance(p, QuestionOpened):
        await _claim_new_id(session, p.question_id, "q_")
        if await EventStore(session).question(p.question_id) is not None:
            raise HTTPException(409, f"question {p.question_id} already exists")
    elif isinstance(p, QuestionAnswered):
        question = await EventStore(session).question(p.question_id)
        if question is None:
            raise HTTPException(404, f"no such question: {p.question_id}")
        assert isinstance(question.payload, QuestionOpened)
        # One addressed to nobody goes to the whole team, in the digest and the meeting summary.
        asked_of = question.payload.asked_of
        if (
            asked_of
            and user_id not in (asked_of, question.actor.user_id)
            and not await _takes_part(session, question.thread_id, user_id)
        ):
            raise HTTPException(403, f"you are not part of question {p.question_id}")
    # Anyone may file news about an item under it, as `report` does. Everything else is part of a
    # conversation or a meeting, and only for who is in it.
    thread = event.thread_id
    if thread is None:
        return
    news = isinstance(p, ReportPosted | ActionItemUpdated | ActionItemClosed)
    if news and await session.get(ActionItemRow, thread) is not None:
        return
    if not await _takes_part(session, thread, user_id):
        raise HTTPException(403, f"thread {thread!r} is not yours to file under")


async def _claim_new_id(session: AsyncSession, new_id: str, prefix: str) -> None:
    """Hold a caller's new id to the form of Relay's own, so it cannot pass for something else.

    An item id is also a thread id: one named ``tokens:ada`` would open that thread. ``recall``
    lists an event's own id next to its sources: one named ``seg_0004`` would look like a segment.
    And the CLI prints ids: a line break in one would add a line of the caller's choosing.
    """
    if len(new_id) > 40 or not re.fullmatch(prefix + "[A-Za-z0-9_-]+", new_id):
        raise HTTPException(
            422,
            f"id {new_id!r} must be {prefix!r} and then letters, digits, '-' or '_', at most 40"
            " characters in all",
        )
    if session.get_bind().dialect.name == "postgresql":
        # Until this commits, another request with the same id waits here, before its own check
        # whether the id is taken. SQLite has no such lock; it is only for tests.
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(new_id, 0))))


async def _takes_part(session: AsyncSession, thread_id: str | None, user_id: str) -> bool:
    """Whether a thread is a meeting this user attended or a conversation they take part in."""
    if thread_id is None:
        return False
    meeting = await session.get(MeetingRow, thread_id)
    if meeting is not None:
        return user_id in meeting.participants
    return user_id in await thread_participants(session, thread_id)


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
            # Extraction, which takes no lock, used the new id after the check above. Nothing was
            # committed.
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
