"""Approvals: an agent asks, a human resolves (in Slack), the caller blocks or polls.

State lives in ``approvals`` (operational) and in ``approval.requested`` / ``approval.resolved``
events (truth). The Slack handlers call :func:`resolve`; the tool handler calls :func:`request`
then :func:`wait`.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.core.events import (
    Actor,
    ApprovalDecision,
    ApprovalRequested,
    ApprovalResolved,
    Event,
    Provenance,
)
from relayagents.core.ids import new_id
from relayagents.core.models import ApprovalRow
from relayagents.core.protocols import ChatApp, ChatMessageRef
from relayagents.core.redact import redact
from relayagents.core.store import EventStore, rows_matched


def approval_blocks(
    approval_id: str, requester: str, action: str, action_type: str, *, interactive: bool = True
) -> list[dict[str, Any]]:
    """Slack Block Kit for an approval request. Buttons carry the approval id; without Socket Mode
    the message explains how to resolve from the CLI instead."""
    header = {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": f":lock: *Approval requested* by `{requester}`\n> {action}\n_policy: `{action_type}`_ · `{approval_id}`",
        },
    }
    if not interactive:
        return [
            header,
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f"Resolve from your terminal: `relay approvals approve {approval_id}` or `relay approvals deny {approval_id}`",
                    }
                ],
            },
        ]
    return [
        header,
        {
            "type": "actions",
            "block_id": f"approval:{approval_id}",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "action_id": "approval_approve",
                    "value": approval_id,
                },
                {
                    "type": "button",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Deny"},
                    "action_id": "approval_deny",
                    "value": approval_id,
                },
            ],
        },
    ]


def settled_message(row: ApprovalRow, *, by: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Text and blocks that replace an approval's buttons once it is settled. ``by`` is how to
    name the resolver (a Slack mention); it defaults to their Relay id."""
    verdict = {
        "approved": ":white_check_mark: Approved",
        "denied": ":no_entry: Denied",
        "expired": ":hourglass: Expired",
    }.get(row.status, row.status)
    who = by or (f"`{row.resolved_by}`" if row.resolved_by else None)
    head = f"{verdict} by {who}" if row.resolved_by and who else verdict
    if row.status == "expired":
        head += ", nobody answered in time. Nothing was done"
    action = row.edited_action or row.action
    blocks = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f"{head}\n> {action}\n`{row.id}`"},
        }
    ]
    return f"{head}: {action}", blocks


async def update_chat(chat: ChatApp | None, row: ApprovalRow, *, by: str | None = None) -> None:
    """Replace the approval's DM so its buttons cannot be clicked after it is settled."""
    if chat is None or not (row.chat_channel and row.chat_ts):
        return
    text, blocks = settled_message(row, by=by)
    with contextlib.suppress(Exception):
        await chat.update(
            ChatMessageRef(channel=row.chat_channel, ts=row.chat_ts), text, blocks=blocks
        )


async def request(
    session: AsyncSession,
    *,
    requester: Actor,
    requested_of: str,
    action: str,
    action_type: str,
    details: dict[str, Any] | None = None,
    ttl_s: int = 3600,
    thread_id: str | None = None,
    chat: ChatApp | None = None,
    provenance: Provenance | None = None,
    now: datetime | None = None,
) -> ApprovalRow:
    # Rebind rather than rename, so every use below gets the redacted copy.
    details = cast(dict[str, Any], redact(details or {}))
    action = redact(action)
    now = now or datetime.now(UTC)
    approval_id = new_id("apr")
    expires = now + timedelta(seconds=ttl_s)
    event = Event.new(
        ApprovalRequested(
            approval_id=approval_id,
            action=action,
            action_type=action_type,
            requested_of=requested_of,
            details=details,
            expires_at=expires,
        ),
        actor=requester,
        source="api",
        thread_id=thread_id or approval_id,
        provenance=provenance,
        ts=now,
    )
    await EventStore(session).append(event)
    row = ApprovalRow(
        id=approval_id,
        event_id=event.id,
        requester_actor_kind=requester.kind,
        requester_actor_id=requester.id,
        requested_of=requested_of,
        action=action,
        action_type=action_type,
        details=details,
        status="pending",
        created_at=now,
        expires_at=expires,
    )
    session.add(row)
    await session.flush()
    if chat is not None:
        try:
            ref = await chat.dm(
                requested_of,
                f"Approval requested by {requester.id}: {action}",
                blocks=approval_blocks(
                    approval_id,
                    requester.id,
                    action,
                    action_type,
                    interactive=chat.supports_actions,
                ),
            )
            row.chat_channel, row.chat_ts = ref.channel, ref.ts
        except Exception:
            pass
    return row


async def resolve(
    session: AsyncSession,
    *,
    approval_id: str,
    decision: ApprovalDecision,
    resolved_by: str | None,
    edited_action: str | None = None,
    note: str | None = None,
) -> ApprovalRow:
    row, _ = await resolve_once(
        session,
        approval_id=approval_id,
        decision=decision,
        resolved_by=resolved_by,
        edited_action=edited_action,
        note=note,
    )
    return row


async def resolve_once(
    session: AsyncSession,
    *,
    approval_id: str,
    decision: ApprovalDecision,
    resolved_by: str | None,
    edited_action: str | None = None,
    note: str | None = None,
) -> tuple[ApprovalRow, bool]:
    """Resolve a pending approval. Returns the row and whether *this* call resolved it.

    The status flips with a conditional update, so of two concurrent clicks (or a click and a
    retry) exactly one wins; callers act on the decision only when they won. A pending approval
    past its expiry becomes ``expired`` instead of taking the decision.
    """
    row = await session.get(ApprovalRow, approval_id)
    if row is None:
        raise KeyError(approval_id)
    if row.status != "pending":
        return row, False
    if resolved_by is not None and resolved_by != row.requested_of and decision != "expired":
        raise PermissionError(
            f"{resolved_by} cannot resolve an approval requested of {row.requested_of}"
        )
    now = datetime.now(UTC)
    if decision != "expired" and row.expires_at and now >= row.expires_at:
        row, _ = await resolve_once(
            session, approval_id=approval_id, decision="expired", resolved_by=None
        )
        return row, False
    edited_action = redact(edited_action) if edited_action else edited_action
    note = redact(note) if note else note
    claimed = await session.execute(
        update(ApprovalRow)
        .where(ApprovalRow.id == approval_id, ApprovalRow.status == "pending")
        .values(
            status=decision, resolved_by=resolved_by, edited_action=edited_action, resolved_at=now
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(row)
    if not rows_matched(claimed):
        return row, False
    event = Event.new(
        ApprovalResolved(
            approval_id=approval_id,
            decision=decision,
            resolved_by=resolved_by,
            edited_action=edited_action,
            note=note,
        ),  # type: ignore[arg-type]
        actor=Actor.human(resolved_by) if resolved_by else Actor.system("relay.approvals"),
        source="slack" if resolved_by else "api",
        thread_id=approval_id,
        provenance=Provenance(parent_event_ids=[row.event_id]),
    )
    await EventStore(session).append(event)
    await session.flush()
    return row, True


async def wait(
    session_factory: Any,
    approval_id: str,
    *,
    timeout_s: float,
    poll_s: float = 1.0,
    chat: ChatApp | None = None,
) -> ApprovalRow:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        async with session_factory() as session:
            row = await session.get(ApprovalRow, approval_id)
            if row is None:
                raise KeyError(approval_id)
            if row.status != "pending":
                return row
            if row.expires_at and datetime.now(UTC) >= row.expires_at:
                row = await resolve(
                    session, approval_id=approval_id, decision="expired", resolved_by=None
                )
                await session.commit()
                await update_chat(chat, row)
                return row
        if loop.time() >= deadline:
            return row
        await asyncio.sleep(poll_s)
