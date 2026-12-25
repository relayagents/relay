"""Handler implementations. Each opens its own DB session and emits events for anything that
changes state. Handlers are transport-agnostic: the same function serves MCP, CLI, and REST."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import cast

import structlog

from relayagents.api.a2a_broker import broker
from relayagents.api.a2a_broker.types import Message
from relayagents.core import approvals
from relayagents.core.events import (
    EVENT_TYPES,
    ActionItemClosed,
    Actor,
    Event,
    Provenance,
    QuestionOpened,
    ReportPosted,
    Source,
    ToolCalled,
    ToolResult,
)
from relayagents.core.ids import new_id
from relayagents.core.indexing import index_later
from relayagents.core.models import ActionItemRow, DecisionRow, UserRow
from relayagents.core.permissions import is_forbidden, may_change_item, policy_for
from relayagents.core.projections import (
    DecisionSource,
    decision_sources,
    item_owner,
    list_decisions,
    list_items,
)
from relayagents.core.projections import apply as project
from relayagents.core.protocols import MemoryHit
from relayagents.core.redact import redact
from relayagents.core.store import EventStore, parse_since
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
    PostInput,
    PostOutput,
    RecallInput,
    RecallOutput,
    ReportInput,
    ReportOutput,
    RequestApprovalInput,
    RequestApprovalOutput,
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
        # item that does not exist, or a closure that was not allowed, could never be taken back.
        # A closure locks the item, so a concurrent reassignment cannot land after the check.
        if inp.item_id:
            item = await session.get(ActionItemRow, inp.item_id, with_for_update=inp.close_item)
            if item is None:
                raise ToolError(f"no such action item: {inp.item_id}")
            if inp.close_item:
                owner = await item_owner(session, item)
                if not may_change_item(owner, ctx.user_id):
                    raise ToolError(
                        f"action item {item.id} is assigned to {owner}; only they can close it"
                    )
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
        if inp.thread_id:
            try:
                await broker.check_thread(session, inp.thread_id, ctx.actor)
            except broker.BrokerError as exc:
                raise ToolError(str(exc)) from exc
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
                thread_checked=True,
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
        sources = await decision_sources(session, [r.source_event_id for r in rows])
    return DecisionsOutput(decisions=[_decision(r, sources[r.source_event_id]) for r in rows])


def _short_line(text: str, limit: int) -> str:
    return " ".join(text.split()).replace('"', "'")[:limit]


def _decision(row: DecisionRow, source: DecisionSource) -> Decision:
    """Only a meeting's decision is credited to the team, and it names the meeting (ADR-0013). Any
    other names whoever published it. Older events may carry a ``decided_by`` that was guessed from
    diarization, or that names someone other than the publisher; neither is shown."""
    publisher = source.publisher
    decided_by: list[str] = []
    if publisher is not None and publisher.user_id in row.decided_by:
        decided_by = [publisher.user_id]
        attribution = f"Decided by {publisher.user_id}"
    elif publisher is not None:
        attribution = f"Published by {publisher.id}"
    else:
        # A title is free text: one short line, so it cannot pose as more than a name where an
        # agent reads the attribution.
        name = _short_line(source.meeting_title or "", 120) or _short_line(
            source.meeting_id or "unknown", 120
        )
        attribution = f'Team decision in meeting "{name}"'
    return Decision(
        id=row.id,
        statement=row.statement,
        topic=row.topic,
        rationale=row.rationale,
        attribution=attribution,
        meeting_id=source.meeting_id,
        meeting_title=source.meeting_title,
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
]
