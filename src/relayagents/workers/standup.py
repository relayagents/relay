"""Per-user standup support (vertical slice 2).

Relay builds the draft from events and applies the user's posting mode. The workers' per-minute
cron (`run_due_standups`) does this at each user's `standup_time` (ADR-0011); `relay standup
draft` / `submit` let a person or their agent do the same by hand. Nothing adds facts to a draft:
every line cites an event id. Relay renders the Block Kit draft with Approve/Edit buttons and
posts only on a click (mode=draft) or immediately with attribution (mode=auto). Nothing posts
when mode=off.

In draft mode the click is a real approval: ``submit`` opens an ``ApprovalRow`` (+
``approval.requested``) and the button handlers resolve it (``approval.resolved``) before posting.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relayagents.connectors.slack.chat import plain
from relayagents.core import approvals
from relayagents.core.events import (
    ActionItemClosed,
    ActionItemUpdated,
    Actor,
    ApprovalRequested,
    Event,
    Provenance,
    PullMerged,
    PullOpened,
    PullSnapshot,
    ReportPosted,
    StandupPosted,
)
from relayagents.core.indexing import index_later
from relayagents.core.models import StandupClaimRow, UserRow
from relayagents.core.projections import list_items
from relayagents.core.store import EventStore
from relayagents.core.suggestions import resolve_identities
from relayagents.tools.context import Services

DRAFT_TTL_S = 12 * 3600

log = structlog.get_logger()
SCHEDULER = Actor.system("relay.standup")
CATCH_UP = timedelta(hours=2)  # a standup missed by a busy or restarting worker still goes out


class StandupDraft(BaseModel):
    user_id: str
    done: list[str] = Field(default_factory=list)
    doing: list[str] = Field(default_factory=list)
    blocked: list[str] = Field(default_factory=list)
    questions: list[str] = Field(
        default_factory=list,
        description="Anything without an event becomes a question, never an assertion.",
    )
    cited_event_ids: list[str] = Field(default_factory=list)


def reports_closed_as_done(events: list[Event]) -> set[str]:
    """Reports that `report --close-item` turned into a done closure.

    That tool call writes the report and then the closure, naming the report as its one parent,
    so the closure already says the same thing under Done/Shipped. Only that exact pair matches:
    one parent, the same author, the same item. Callers can publish closures with provenance of
    their choosing, so the author check keeps anyone from hiding a teammate's report, and the
    item check keeps a closure from hiding a report about something else.
    """
    reports = {
        e.id: (e.actor.user_id, e.payload.item_id)
        for e in events
        if isinstance(e.payload, ReportPosted) and e.payload.item_id
    }
    out = set()
    for e in events:
        p = e.payload
        if not (isinstance(p, ActionItemClosed) and p.resolution == "done"):
            continue
        parents = e.provenance.parent_event_ids
        if len(parents) == 1 and reports.get(parents[0]) == (e.actor.user_id, p.item_id):
            out.add(parents[0])
    return out


PULL_TYPES = ("pr.opened", "pr.updated", "pr.closed", "pr.merged")


def pull_line(p: PullSnapshot) -> str:
    return f"{p.repo}#{p.number} {plain(p.title)}"


def superseded_openings(events: list[Event]) -> set[str]:
    """An opening stops being Doing on close, merge or conversion to draft."""
    doing: dict[tuple[str, int], str] = {}
    superseded = set()
    for event in events:
        p = event.payload
        if not isinstance(p, PullSnapshot):
            continue
        key = p.repo, p.number
        if (p.draft or p.closed_at) and key in doing:
            superseded.add(doing.pop(key))
        if isinstance(p, PullOpened):
            doing[key] = event.id
    return superseded


async def gather(
    session: AsyncSession, user_id: str, *, hours: int = 24, now: datetime | None = None
) -> StandupDraft:
    """The sourced skeleton: every line cites an event id. The agent may reword but not add facts."""
    now = now or datetime.now(UTC)
    store, since = EventStore(session), now - timedelta(hours=hours)
    events = await store.query(since=since, user_id=user_id, limit=1000)
    draft = StandupDraft(user_id=user_id)
    closed_reports = reports_closed_as_done(events)
    for e in events:
        p = e.payload
        if isinstance(p, ActionItemClosed) and p.resolution == "done":
            draft.done.append(f"{p.note or 'closed ' + p.item_id} [{e.id}]")
        elif isinstance(p, ReportPosted):
            if e.id in closed_reports:
                continue
            draft.doing.append(f"{p.text} [{e.id}]")
        elif isinstance(p, ActionItemUpdated) and p.status == "blocked":
            draft.blocked.append(f"{p.note or p.item_id} [{e.id}]")
        else:
            continue
        draft.cited_event_ids.append(e.id)
    # The watcher records GitHub logins. Whose they are is looked up now, so a corrected login
    # corrects the standup too.
    pulls = await store.query(since=since, types=PULL_TYPES, limit=5000)
    logins = {e.payload.author for e in pulls if isinstance(e.payload, PullSnapshot)}
    people, _ = await resolve_identities(session, logins)
    superseded = superseded_openings(pulls)
    for e in pulls:
        p = e.payload
        if not isinstance(p, PullOpened | PullMerged) or people.get(p.author) != user_id:
            continue
        if e.id not in superseded:
            lines = draft.done if isinstance(p, PullMerged) else draft.doing
            lines.append(f"{pull_line(p)} [{e.id}]")
            draft.cited_event_ids.append(e.id)
    open_items = await list_items(session, assignee=user_id, status="open")
    reported = {
        e.payload.item_id  # type: ignore[attr-defined]
        for e in events
        if isinstance(e.payload, ReportPosted) and e.payload.item_id
    }
    for item in open_items:
        if item.id not in reported:
            draft.questions.append(
                f"Still working on '{item.title}' ({item.id})? No report in the last {hours}h."
            )
    return draft


def draft_blocks(draft: StandupDraft, *, approval_id: str | None = None) -> list[dict[str, Any]]:
    def section(title: str, xs: list[str]) -> str:
        return f"*{title}*\n" + ("\n".join(f"• {x}" for x in xs) if xs else "• _nothing_")

    text = "\n".join(
        [
            section("Done", draft.done),
            section("Doing", draft.doing),
            section("Blocked", draft.blocked),
        ]
    )
    if draft.questions:
        text += "\n*Open questions*\n" + "\n".join(f"• {q}" for q in draft.questions)
    payload = json.dumps({**draft.model_dump(), "approval_id": approval_id})
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f":sunrise: *Standup draft for {draft.user_id}* (nothing posts until you click)\n{text}",
            },
        },
        {
            "type": "actions",
            "block_id": "standup",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Approve & post"},
                    "action_id": "standup_approve",
                    "value": payload,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Edit"},
                    "action_id": "standup_edit",
                    "value": payload,
                },
            ],
        },
    ]


def render_standup(draft: StandupDraft, display_name: str) -> str:
    def block(title: str, xs: list[str]) -> str:
        return f"*{title}:* " + ("; ".join(xs) if xs else "—")

    return f"*{display_name}*\n" + "\n".join(
        [block("Done", draft.done), block("Doing", draft.doing), block("Blocked", draft.blocked)]
    )


async def submit(
    services: Services,
    draft: StandupDraft,
    *,
    actor: Actor,
    now: datetime | None = None,
    on_posted: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Apply the user's posting mode. Emits approval.* and standup.posted as appropriate, stamped
    with ``now`` (the scheduler's tick) when given. ``on_posted`` runs as soon as the standup is
    in the team channel, before it is recorded."""
    async with services.db.session() as session:
        user = await session.get(UserRow, draft.user_id)
        if user is None:
            raise KeyError(draft.user_id)
        mode = user.standup_mode
        if mode == "off":
            return {"mode": "off", "posted": False}
        if mode == "auto":
            ev = await _post(
                services,
                session,
                draft,
                user,
                mode="auto",
                actor=actor,
                now=now,
                on_posted=on_posted,
            )
            await session.commit()
            return {"mode": "auto", "posted": True, "event_id": ev.id}
        # draft mode: open a real approval (row + event) and DM the draft with buttons.
        row = await approvals.request(
            session,
            requester=actor,
            requested_of=draft.user_id,
            action=f"post standup for {draft.user_id}",
            action_type="standup.post.draft",
            details={"draft": draft.model_dump()},
            ttl_s=DRAFT_TTL_S,
            chat=None,
            now=now,
        )
        if services.chat is not None:
            if services.chat.supports_actions:
                ref = await services.chat.dm(
                    draft.user_id,
                    "Your standup draft is ready.",
                    blocks=draft_blocks(draft, approval_id=row.id),
                )
            else:
                ref = await services.chat.dm(
                    draft.user_id,
                    f"Your standup draft is ready ({row.id}). Post it with `relay approvals approve {row.id}` or edit it with `relay standup submit`.",
                    blocks=draft_blocks(draft, approval_id=row.id)[:1],
                )
            row.chat_channel, row.chat_ts = ref.channel, ref.ts
        await session.commit()
        return {"mode": "draft", "posted": False, "approval_id": row.id, "event_id": row.event_id}


def local_now(user: UserRow, now: datetime) -> datetime:
    try:
        tz = ZoneInfo(user.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        log.warning("standup.bad_timezone", user=user.id, timezone=user.timezone)
        tz = UTC  # type: ignore[assignment]
    return now.astimezone(tz)


def due_since(user: UserRow, local: datetime) -> timedelta | None:
    """How long ago today's standup time passed, if it did within the catch-up window. A late or
    restarted cron still sends it, and a time skipped by a DST jump runs once the clock is past it."""
    if user.standup_mode == "off":
        return None
    try:
        hour, minute = (int(x) for x in user.standup_time.split(":"))
        at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        return None
    late = local - at  # same tzinfo: wall-clock difference
    return late if timedelta(0) <= late < CATCH_UP else None


async def scheduled_today(session: AsyncSession, user_id: str, local: datetime) -> bool:
    """True once the scheduler has drafted or posted this user's standup during their local day.
    Only the scheduler's own records count: a draft approved after midnight, or a standup
    submitted by hand, does not stand in for the next day's."""
    start = datetime.combine(local.date(), time(0), tzinfo=local.tzinfo)
    end = datetime.combine(local.date() + timedelta(days=1), time(0), tzinfo=local.tzinfo)
    events = await EventStore(session).query(
        types=["standup.posted", "approval.requested"],
        actor_id=SCHEDULER.id,
        since=start.astimezone(UTC),
        until=end.astimezone(UTC),
        limit=10_000,  # at most one per user per day
    )
    return any(
        (isinstance(e.payload, StandupPosted) and e.payload.user_id == user_id)
        or (isinstance(e.payload, ApprovalRequested) and e.payload.requested_of == user_id)
        for e in events
    )


async def run_due_standups(services: Services, *, now: datetime | None = None) -> list[str]:
    """Called every minute by the workers: draft and submit for each user whose time has come.
    Returns the users whose standup went out; one user's failure does not stop the others."""
    now = now or datetime.now(UTC)
    async with services.db.session() as session:
        users = (await session.scalars(select(UserRow).where(UserRow.standup_mode != "off"))).all()
    done: list[str] = []
    for user in users:
        try:
            local = local_now(user, now)
            late = due_since(user, local)
            if late is None:
                continue
            if user.standup_mode == "draft" and (services.chat is None or not user.slack_user_id):
                if late < timedelta(minutes=1):  # say so once, not every minute of the window
                    log.info("standup.no_dm_target", user=user.id)
                continue
            async with services.db.session() as session:
                if await scheduled_today(session, user.id, local):
                    continue
                # Gathering is read-only. A stalled or terminated worker must not reserve
                # the day before it has a draft ready to deliver.
                draft = await gather(session, user.id, now=now)
            if not await claim_standup(services, user.id, local, now):
                continue  # an overlapping tick already has this user's standup for today
            posted = False

            def mark_posted() -> None:
                nonlocal posted
                posted = True

            try:
                await submit(services, draft, actor=SCHEDULER, now=now, on_posted=mark_posted)
            except BaseException:
                if posted:
                    # The team already has it; a retry would post it twice. Keep the claim.
                    log.error("standup.posted_not_recorded", user=user.id)
                    raise
                # Nothing reached the team channel, so the next minute retries; that includes a
                # CancelledError (worker shutdown, arq timeout), which `except Exception` misses.
                # Shielded so a second cancel cannot abandon the release halfway.
                await asyncio.shield(release_standup(services, user.id, local))
                raise
        except Exception:
            log.exception("standup.scheduled_failed", user=user.id)
            continue
        done.append(user.id)
    return done


async def claim_standup(services: Services, user_id: str, local: datetime, now: datetime) -> bool:
    """Claim this user's standup for their local day. Of overlapping ticks, only the one whose
    insert commits gets True; the primary key turns the others away."""
    try:
        async with services.db.session() as session:
            session.add(StandupClaimRow(user_id=user_id, local_date=local.date(), claimed_at=now))
            await session.commit()
    except IntegrityError:
        return False
    return True


async def release_standup(services: Services, user_id: str, local: datetime) -> None:
    """Drop a claim whose delivery failed, so a later tick in the catch-up window tries again."""
    async with services.db.session() as session:
        await session.execute(
            delete(StandupClaimRow).where(
                StandupClaimRow.user_id == user_id, StandupClaimRow.local_date == local.date()
            )
        )
        await session.commit()


async def _post(
    services: Services,
    session: AsyncSession,
    draft: StandupDraft,
    user: UserRow,
    *,
    mode: str,
    actor: Actor,
    now: datetime | None = None,
    on_posted: Callable[[], None] | None = None,
) -> Event:
    now = now or datetime.now(UTC)
    channel = services.settings.slack_team_channel
    ref = None
    if services.chat is not None and channel:
        ref = await services.chat.post(
            channel,
            render_standup(draft, user.display_name),
            attribution=(
                f"posted by Relay for {user.display_name}"
                if mode == "auto" and actor.kind == "system"
                else f"posted by {user.display_name}'s agent"
                if mode == "auto"
                else f"approved by {user.display_name}"
            ),
        )
        if on_posted is not None:
            on_posted()
    ev = Event.new(
        StandupPosted(
            user_id=user.id,
            mode=mode,  # type: ignore[arg-type]
            done=draft.done,
            doing=draft.doing,
            blocked=draft.blocked,
            questions=draft.questions,
            cited_event_ids=draft.cited_event_ids,
            channel=ref.channel if ref else None,
            message_ref=ref.ts if ref else None,
        ),
        actor=actor,
        source="slack",
        thread_id=f"standup:{user.id}:{local_now(user, now):%Y-%m-%d}",  # the user's own day
        ts=now,
        provenance=Provenance(parent_event_ids=list(draft.cited_event_ids)),
    )
    await EventStore(session).append(ev)
    await index_later(services, [ev])
    return ev


async def post_approved_draft(
    services: Services, session: AsyncSession, approval: Any
) -> Event | None:
    """Called when a `standup.post.draft` approval is approved outside Slack (CLI/REST):
    post the draft stored in the approval's details."""
    if approval.action_type != "standup.post.draft" or approval.status != "approved":
        return None
    draft = StandupDraft.model_validate(
        approval.details.get("draft") or {"user_id": approval.requested_of}
    )
    if draft.user_id != approval.requested_of:
        # The approver may post only their own standup, never one that names someone else.
        return None
    user = await session.get(UserRow, draft.user_id)
    if user is None:
        return None
    return await _post(services, session, draft, user, mode="draft", actor=Actor.human(user.id))


# ---- Slack button handlers (called from api.slack.app) ----------------------------------------


def _unpack(value: str) -> tuple[StandupDraft, str | None]:
    raw = json.loads(value)
    approval_id = raw.pop("approval_id", None)
    return StandupDraft.model_validate(raw), approval_id


async def _approve_and_post(
    services: Services,
    session: AsyncSession,
    draft: StandupDraft,
    user: UserRow,
    approval_id: str | None,
) -> Event | str:
    """Post the draft on the owner's click, or say why not: only the click that resolves the
    approval posts, so a double click, a Slack retry, or an earlier CLI approval cannot post twice,
    and a draft past its expiry is not posted at all. A draft that names an approval with no row
    (its commit failed after Slack took the DM; a later tick sent a fresh one) posts nothing."""
    if approval_id:
        try:
            row, won = await approvals.resolve_once(
                session, approval_id=approval_id, decision="approved", resolved_by=user.id
            )
        except KeyError:
            return "missing"
        if not won:
            return row.status
    return await _post(services, session, draft, user, mode="draft", actor=Actor.human(user.id))


NOT_POSTED = {
    "approved": (":white_check_mark:", "This standup was already posted."),
    "expired": (
        ":hourglass:",
        "This draft expired. The next one arrives at your standup time, or run `relay standup draft`.",
    ),
    "denied": (":no_entry:", "This draft was declined, so it was not posted."),
    "missing": (
        ":warning:",
        "This draft is no longer valid, so it was not posted. Use your newest draft, or run "
        "`relay standup draft`.",
    ),
}


def _posted_blocks(ev: Event | str, *, edited: bool = False) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(ev, str):
        emoji, text = NOT_POSTED.get(ev, (":warning:", f"This draft is {ev}; nothing was posted."))
        return text, [{"type": "section", "text": {"type": "mrkdwn", "text": f"{emoji} {text}"}}]
    label = "Standup posted (edited)." if edited else "Standup posted."
    return f"Standup posted ({ev.id}).", [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f":white_check_mark: {label} `{ev.id}`"},
        }
    ]


async def post_standup_from_draft(services: Services, body: dict[str, Any], client: Any) -> None:
    draft, approval_id = _unpack(body["actions"][0]["value"])
    async with services.db.session() as session:
        user = await session.get(UserRow, draft.user_id)
        if user is None or user.slack_user_id != body["user"]["id"]:
            await client.chat_postEphemeral(
                channel=body["channel"]["id"],
                user=body["user"]["id"],
                text="Only the owner can post their standup.",
            )
            return
        ev = await _approve_and_post(services, session, draft, user, approval_id)
        await session.commit()
    text, blocks = _posted_blocks(ev)
    await client.chat_update(
        channel=body["channel"]["id"], ts=body["message"]["ts"], text=text, blocks=blocks
    )


async def open_standup_edit_modal(services: Services, body: dict[str, Any], client: Any) -> None:
    draft, approval_id = _unpack(body["actions"][0]["value"])

    def field(block_id: str, label: str, xs: list[str]) -> dict[str, Any]:
        return {
            "type": "input",
            "block_id": block_id,
            "label": {"type": "plain_text", "text": label},
            "optional": True,
            "element": {
                "type": "plain_text_input",
                "multiline": True,
                "action_id": "v",
                "initial_value": "\n".join(xs),
            },
        }

    await client.views_open(
        trigger_id=body["trigger_id"],
        view={
            "type": "modal",
            "callback_id": "standup_edit_submit",
            "private_metadata": json.dumps(
                {
                    "user_id": draft.user_id,
                    "cited_event_ids": draft.cited_event_ids,
                    "approval_id": approval_id,
                    "channel": body["channel"]["id"],
                    "ts": body["message"]["ts"],
                }
            ),
            "title": {"type": "plain_text", "text": "Edit standup"},
            "submit": {"type": "plain_text", "text": "Post"},
            "blocks": [
                field("done", "Done", draft.done),
                field("doing", "Doing", draft.doing),
                field("blocked", "Blocked", draft.blocked),
            ],
        },
    )


async def post_standup_from_modal(services: Services, body: dict[str, Any], client: Any) -> None:
    meta = json.loads(body["view"]["private_metadata"])
    values = body["view"]["state"]["values"]

    def lines(block_id: str) -> list[str]:
        raw = (values.get(block_id, {}).get("v", {}).get("value") or "").strip()
        return [ln.strip("• ").strip() for ln in raw.splitlines() if ln.strip()]

    draft = StandupDraft(
        user_id=meta["user_id"],
        done=lines("done"),
        doing=lines("doing"),
        blocked=lines("blocked"),
        cited_event_ids=meta["cited_event_ids"],
    )
    async with services.db.session() as session:
        user = await session.get(UserRow, draft.user_id)
        if user is None or user.slack_user_id != body["user"]["id"]:
            return
        ev = await _approve_and_post(services, session, draft, user, meta.get("approval_id"))
        await session.commit()
    text, blocks = _posted_blocks(ev, edited=True)
    with contextlib.suppress(Exception):
        await client.chat_update(channel=meta["channel"], ts=meta["ts"], text=text, blocks=blocks)
