"""Store-and-forward broker.

Every message becomes an ``agent.message`` event (the truth) and a row in ``a2a_tasks`` (delivery
bookkeeping). Delivery: an agent long-polls its inbox, or, if it registered a ``push_url``,
a worker POSTs the task there. Agents never talk to each other directly.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.api.a2a_broker.types import (
    AgentCard,
    Artifact,
    Message,
    Task,
    TaskState,
    TaskStatus,
)
from relayagents.core.events import (
    Actor,
    AgentMessage,
    AgentRegistered,
    Event,
    Provenance,
    QuestionOpened,
)
from relayagents.core.ids import new_id
from relayagents.core.models import A2ATaskRow, ActionItemRow, AgentRow
from relayagents.core.projections import apply as project
from relayagents.core.projections import item_owner
from relayagents.core.store import EventStore

MAX_THREAD_EVENTS = 100_000
FINISHED = ("completed", "failed", "canceled", "rejected")


class BrokerError(Exception):
    pass


async def thread_participants(session: AsyncSession, thread_id: str) -> set[str]:
    """The users taking part in a conversation thread: empty if ``thread_id`` is not one.

    A user takes part if they or one of their agents said something in it, or if it was
    addressed to them, or if the conversation is about an item they have. System actors (the PM)
    open conversations but are nobody's user.

    Only events Relay itself wrote for a conversation count: ``agent.message`` (the broker's
    alone; callers cannot publish it) and ``question.opened`` from ``ask`` (source ``a2a``).
    A ``question.opened`` published on ``POST /v1/events`` (source ``api``) would otherwise let
    anyone make themselves, or anyone they name, a participant; one from extraction (source
    ``meeting``) would turn a meeting into a conversation.
    """
    if not thread_id:
        return set()  # the query below takes "" for "any thread"
    found = await EventStore(session).query(
        thread_id=thread_id,
        types=["agent.message", "question.opened"],
        source="a2a",  # in the query, so that other events cannot use up the limit
        limit=MAX_THREAD_EVENTS,
    )
    users: set[str] = set()
    for ev in found:
        if ev.actor.kind != "system":
            users.add(ev.actor.user_id)
        p = ev.payload
        if isinstance(p, AgentMessage):
            users.update(p.surfaced_to)
            users.add(Actor.agent(p.to_agent).user_id)
        elif isinstance(p, QuestionOpened) and p.asked_of:
            users.add(p.asked_of)
    # An item's conversation has the item's id, and whoever has the item takes part. That holds only
    # for an id like Relay's own, and only if the item was there first: a caller could name an item
    # after someone else's thread.
    item = await session.get(ActionItemRow, thread_id) if thread_id.startswith("item_") else None
    if item is not None and not (found and found[0].ts < item.created_at):
        owner = await item_owner(session, item)
        users.update([owner] if owner else [])
    return users


async def check_thread(session: AsyncSession, thread_id: str, actor: Actor) -> None:
    """Refuse a caller-chosen thread unless it is a conversation the caller takes part in.

    Without this a caller could post into someone else's conversation, or file a question under a
    thread that is not a conversation at all (a meeting, ``tokens:<user>``).
    """
    if actor.user_id not in await thread_participants(session, thread_id):
        raise BrokerError(f"thread {thread_id!r} is not a conversation you are part of")


async def register_agent(
    session: AsyncSession,
    *,
    agent_id: str,
    user_id: str,
    harness: str,
    card: AgentCard,
    push_url: str | None = None,
    by: Actor | None = None,
) -> AgentRow:
    row = await session.get(AgentRow, agent_id)
    now = datetime.now(UTC)
    await EventStore(session).append(
        Event.new(
            AgentRegistered(agent_id=agent_id, user_id=user_id, harness=harness, push_url=push_url),
            actor=by or Actor.human(user_id),
            source="a2a",
            thread_id=f"agent:{agent_id}",
        )
    )
    if row is None:
        row = AgentRow(
            id=agent_id,
            user_id=user_id,
            name=card.name,
            harness=harness,
            card=card.model_dump(mode="json", by_alias=True),
            push_url=push_url,
            created_at=now,
            last_seen_at=now,
        )
        session.add(row)
    else:
        row.card = card.model_dump(mode="json", by_alias=True)
        row.push_url = push_url
        row.name = card.name
        row.last_seen_at = now
    await session.flush()
    return row


async def get_agent(session: AsyncSession, agent_id: str) -> AgentRow | None:
    return await session.get(AgentRow, agent_id)


async def agent_for_user(session: AsyncSession, user_id: str) -> AgentRow | None:
    """The user's most recently seen agent, if any. Relay reaches the human first (ADR-0011);
    this only picks which agent, when one exists, also receives the task."""
    return await session.scalar(
        select(AgentRow)
        .where(AgentRow.user_id == user_id)
        .order_by(AgentRow.last_seen_at.desc().nullslast(), AgentRow.created_at.desc())
        .limit(1)
    )


def _row_to_task(row: A2ATaskRow) -> Task:
    history = [Message.model_validate(m) for m in row.history]
    last = history[-1] if history else None
    return Task(
        id=row.id,
        context_id=row.context_id,
        status=TaskStatus(state=cast(TaskState, row.state), message=last, timestamp=row.updated_at),
        artifacts=[Artifact.model_validate(a) for a in row.artifacts],
        history=history,
        metadata={**row.metadata_, "from": row.from_agent, "to": row.to_agent},
    )


async def send_message(
    session: AsyncSession,
    *,
    from_actor: Actor,
    to_agent: str,
    message: Message,
    metadata: dict[str, Any] | None = None,
    surfaced_to: list[str] | None = None,
    provenance: Provenance | None = None,
    thread_checked: bool = False,
) -> Task:
    """Create (or continue) a task for ``to_agent`` and log the message as an event.

    A new task in a ``context_id`` the sender chose must join a conversation the sender takes
    part in (``check_thread``). Pass ``thread_checked`` only when the caller already checked
    it, or chose the id itself (the PM names each item's conversation after the item).
    """
    target = await session.get(AgentRow, to_agent)
    if target is None:
        raise BrokerError(f"unknown agent {to_agent!r}")
    chosen_context = message.context_id
    now = datetime.now(UTC)
    task_id = message.task_id or new_id("task")
    context_id = message.context_id or new_id("thr")
    message.task_id = task_id
    message.context_id = context_id
    message.role = "user"  # whoever sends *to* an agent is the "user" side of that task
    # Locked, so the recipient cannot finish the task between this read and the change.
    row = await session.get(A2ATaskRow, task_id, with_for_update=True)
    if row is not None:
        # Continuing an existing task: only its original sender (or that sender's human/agents)
        # may append, and only through the agent it was addressed to.
        origin_user = Actor.agent(row.from_agent).user_id
        if row.to_agent != to_agent or (
            from_actor.id != row.from_agent and from_actor.user_id != origin_user
        ):
            raise BrokerError(f"task {task_id!r} belongs to another conversation")
        context_id = row.context_id
        message.context_id = context_id
    elif chosen_context and not thread_checked:
        await check_thread(session, chosen_context, from_actor)
    if row is None:
        row = A2ATaskRow(
            id=task_id,
            context_id=context_id,
            from_agent=from_actor.id,
            to_agent=to_agent,
            state="submitted",
            history=[],
            artifacts=[],
            metadata_=metadata or {},
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    row.history = [*row.history, message.model_dump(mode="json", by_alias=True)]
    row.updated_at = now
    if row.state in FINISHED:
        row.state = "submitted"
    event = Event.new(
        AgentMessage(
            task_id=task_id,
            from_agent=from_actor.id,
            to_agent=to_agent,
            role=message.role,
            text=message.text,
            state="submitted",
            surfaced_to=surfaced_to or [target.user_id],
        ),
        actor=from_actor,
        source="a2a",
        thread_id=context_id,
        provenance=provenance,
    )
    await EventStore(session).append(event)
    await project(session, event)
    await session.flush()
    return _row_to_task(row)


async def get_task(session: AsyncSession, task_id: str) -> Task | None:
    row = await session.get(A2ATaskRow, task_id)
    return _row_to_task(row) if row else None


async def inbox(
    session: AsyncSession,
    agent_id: str,
    *,
    states: tuple[str, ...] = ("submitted",),
    limit: int = 20,
) -> list[Task]:
    rows = (
        await session.scalars(
            select(A2ATaskRow)
            .where(A2ATaskRow.to_agent == agent_id, A2ATaskRow.state.in_(states))
            .order_by(A2ATaskRow.created_at)
            .limit(limit)
        )
    ).all()
    agent = await session.get(AgentRow, agent_id)
    if agent is not None:
        agent.last_seen_at = datetime.now(UTC)
    return [_row_to_task(r) for r in rows]


async def update_task(
    session: AsyncSession,
    *,
    agent_actor: Actor,
    task_id: str,
    state: TaskState,
    message: Message | None,
    artifacts: list[Artifact] | None = None,
) -> Task:
    """Move a task on. The work is its recipient's; whoever sent it may only cancel it.

    A finished task stays finished, until its sender continues it with ``send_message``.
    """
    # Locked, so the other side cannot finish the task between these checks and the change.
    row = await session.get(A2ATaskRow, task_id, with_for_update=True)
    if row is None:
        raise BrokerError(f"unknown task {task_id!r}")
    if row.to_agent != agent_actor.id:
        if row.from_agent != agent_actor.id:
            raise BrokerError("task does not belong to this agent")
        if state != "canceled" or message is not None or artifacts:
            raise BrokerError(
                "you sent this task, so you can only cancel it, without a message or artifacts; "
                "use message/send to add to it"
            )
    if row.state in FINISHED:
        raise BrokerError(f"task {task_id!r} is already {row.state}")
    if state == "auth_required":
        # A2A defines it, but Relay asks for credentials through approvals, and agent.message
        # has no such state: the event would fail to validate.
        raise BrokerError("Relay does not use auth_required; ask for access with request_approval")
    now = datetime.now(UTC)
    row.state = state
    row.updated_at = now
    if state == "working" and row.delivered_at is None:
        row.delivered_at = now
    if artifacts:
        row.artifacts = [
            *row.artifacts,
            *[a.model_dump(mode="json", by_alias=True) for a in artifacts],
        ]
    text = ""
    if message is not None:
        message.task_id = task_id
        message.context_id = row.context_id
        message.role = "agent"
        row.history = [*row.history, message.model_dump(mode="json", by_alias=True)]
        text = message.text
    origin = await session.get(AgentRow, row.from_agent)
    surfaced = [origin.user_id] if origin else [row.from_agent.split(".", 1)[0]]
    event = Event.new(
        AgentMessage(
            task_id=task_id,
            from_agent=agent_actor.id,
            to_agent=row.from_agent,
            role="agent",
            text=text,
            state=state,
            surfaced_to=surfaced,
        ),
        actor=agent_actor,
        source="a2a",
        thread_id=row.context_id,
    )
    await EventStore(session).append(event)
    await session.flush()
    return _row_to_task(row)


async def wait_for_terminal(
    session_factory: Any, task_id: str, *, timeout_s: float, poll_s: float = 1.0
) -> Task | None:
    """Poll until the task reaches a terminal state or the timeout elapses."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        async with session_factory() as session:
            task = await get_task(session, task_id)
        if task is None:
            return None
        if task.status.state in (*FINISHED, "input_required"):
            return task
        if loop.time() >= deadline:
            return task
        await asyncio.sleep(poll_s)
