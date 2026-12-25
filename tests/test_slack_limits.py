"""Long messages reach Slack whole. Slack refuses a message that breaks one of its size limits, so
one busy day used to mean no standup, digest or meeting summary at all."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from relayagents.api.slack.app import _resolve_from_slack
from relayagents.connectors.slack.chat import SlackChatApp
from relayagents.core import approvals
from relayagents.core.blocks import sections
from relayagents.core.events import ActionItemCreated, Actor, Event, ReportPosted, StandupPosted
from relayagents.core.models import MeetingRow
from relayagents.core.store import EventStore
from relayagents.tools.context import Services
from relayagents.workers.digest import post_digest
from relayagents.workers.pm import dispatch
from relayagents.workers.standup import (
    StandupDraft,
    open_standup_edit_modal,
    post_standup_from_draft,
    post_standup_from_modal,
    submit,
)

ADA = Actor.human("ada")
LONG = [f"{n}: " + "word " * 30 + f"[evt_{n:026}]" for n in range(120)]


class Slack:
    """The Web API calls Relay makes, refusing what Slack refused in December 2026. The limits on
    a form's number of fields and on a field's text are from Slack's documentation."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.views: list[dict[str, Any]] = []
        self.told: list[dict[str, Any]] = []

    @staticmethod
    def check(blocks: list[dict[str, Any]], most: int) -> None:
        assert 1 <= len(blocks) <= most, "invalid_blocks: number of blocks"
        for block in blocks:
            if block["type"] == "section":
                assert 1 <= len(block["text"]["text"]) <= 3000, "invalid_blocks: section text"
            if block["type"] == "input":
                assert len(block["element"]["initial_value"]) <= 3000, "invalid initial_value"
            for element in block.get("elements", []):
                assert len(element.get("value", "")) <= 2000, "invalid_blocks: button value"

    async def conversations_open(self, users: list[str]) -> Any:
        return SimpleNamespace(data={"channel": {"id": f"D{users[0]}"}})

    async def chat_postMessage(self, **message: Any) -> Any:  # noqa: N802 (Slack's name)
        self.check(message["blocks"], 50)
        self.sent.append(message)
        return SimpleNamespace(data={"channel": message["channel"], "ts": f"{len(self.sent)}.0"})

    async def chat_update(self, **message: Any) -> None:
        self.check(message["blocks"], 50)
        self.updates.append(message)

    async def chat_postEphemeral(self, **message: Any) -> None:  # noqa: N802
        self.told.append(message)

    async def views_open(self, *, trigger_id: str, view: dict[str, Any]) -> None:
        self.check(view["blocks"], 100)
        assert len(view["private_metadata"]) <= 3000, "invalid private_metadata"
        self.views.append(view)


@pytest.fixture
def slack(services: Services, team: Any) -> Slack:
    chat = SlackChatApp("xoxb-test", services.db)
    chat.client = client = Slack()  # type: ignore[assignment]
    services.chat = chat
    return client


def shown(message: dict[str, Any]) -> str:
    return "\n".join(b["text"]["text"] for b in message["blocks"] if b["type"] == "section")


def click(message: dict[str, Any], button: int, user: str = "UADA") -> dict[str, Any]:
    (actions,) = [b for b in message["blocks"] if b["type"] == "actions"]
    return {
        "actions": [actions["elements"][button]],
        "user": {"id": user},
        "channel": {"id": message["channel"]},
        "message": {"ts": "1.0"},
        "trigger_id": "t",
    }


async def standups(services: Services) -> list[StandupPosted]:
    async with services.db.session() as session:
        found = await EventStore(session).query(types=["standup.posted"])
    return [e.payload for e in found if isinstance(e.payload, StandupPosted)]


@pytest.fixture
async def draft(services: Services, slack: Slack) -> StandupDraft:
    draft = StandupDraft(
        user_id="ada",
        done=LONG,
        doing=["one thing"],
        questions=["Still on it?"],
        cited_event_ids=[f"evt_{n:026}" for n in range(120)],
    )
    await submit(services, draft, actor=ADA)
    return draft


async def test_a_long_standup_draft_arrives_whole_and_posts_whole(
    services: Services, slack: Slack, draft: StandupDraft
) -> None:
    (dm,) = slack.sent
    assert all(line in shown(dm) for line in [*LONG, "one thing", "Still on it?"])
    await post_standup_from_draft(services, click(dm, 0), slack)
    post = slack.sent[1]
    words = " ".join(shown(post).split())  # each heading is one line there, divided at spaces
    assert post["channel"] == "C_TEAM" and all(line in words for line in LONG)
    (posted,) = await standups(services)
    assert posted.model_dump(include=set(StandupDraft.model_fields)) == draft.model_dump()
    assert "Standup posted" in slack.updates[-1]["text"]


async def test_the_draft_shown_is_the_draft_that_is_posted(
    services: Services, slack: Slack
) -> None:
    secret = "sk-abcdefghijklmnopqrstuv"
    await submit(services, StandupDraft(user_id="ada", done=[f"set the key {secret}"]), actor=ADA)
    (dm,) = slack.sent
    await post_standup_from_draft(services, click(dm, 0), slack)
    (posted,) = await standups(services)
    assert posted.done[0].startswith("set the key") and posted.done[0] in shown(dm)
    assert secret not in shown(dm)


async def test_a_long_draft_can_be_edited_and_posted(
    services: Services, slack: Slack, draft: StandupDraft
) -> None:
    await open_standup_edit_modal(services, click(slack.sent[0], 1), slack)
    (view,) = slack.views
    fields = [(b["block_id"], b["label"]["text"], b["element"]) for b in view["blocks"]]
    assert [f[1] for f in fields if "continued" not in f[1]] == ["Done", "Doing", "Blocked"]
    assert len({f[0] for f in fields}) == len(fields) > 3
    values = {f[0]: {"v": {"value": f[2]["initial_value"]}} for f in fields}
    (doing,) = [f[0] for f in fields if f[1] == "Doing"]
    values[doing]["v"]["value"] = "• something else"
    body = {"view": {**view, "state": {"values": values}}, "user": {"id": "UADA"}}
    await post_standup_from_modal(services, body, slack)
    (posted,) = await standups(services)
    assert posted.done == LONG and posted.doing == ["something else"] and not posted.blocked
    assert posted.cited_event_ids == draft.cited_event_ids
    assert "(edited)" in shown(slack.updates[-1])


async def test_a_form_opened_before_an_upgrade_still_posts(
    services: Services, slack: Slack, draft: StandupDraft
) -> None:
    approval_id = click(slack.sent[0], 1)["actions"][0]["value"]
    names = ("done", "doing", "blocked")  # each had one field then
    view = {
        "private_metadata": json.dumps({"approval_id": approval_id, "channel": "D", "ts": "1"}),
        "blocks": [{"block_id": name} for name in names],
        "state": {"values": {name: {"v": {"value": f"{name}: x"}} for name in names}},
    }
    await post_standup_from_modal(services, {"view": view, "user": {"id": "UADA"}}, slack)
    (posted,) = await standups(services)
    assert (posted.done, posted.doing, posted.blocked) == (
        ["done: x"],
        ["doing: x"],
        ["blocked: x"],
    )


async def test_only_its_owner_can_open_or_post_a_draft(
    services: Services, slack: Slack, draft: StandupDraft
) -> None:
    for handler, button in ((post_standup_from_draft, 0), (open_standup_edit_modal, 1)):
        await handler(services, click(slack.sent[0], button, user="UGRACE"), slack)
    assert [t["user"] for t in slack.told] == ["UGRACE"] * 2
    meta = json.dumps(
        {"approval_id": click(slack.sent[0], 1)["actions"][0]["value"], "channel": "D", "ts": "1"}
    )
    body = {"view": {"private_metadata": meta, "state": {"values": {}}}, "user": {"id": "UGRACE"}}
    await post_standup_from_modal(services, body, slack)
    assert not slack.views and not slack.updates and not await standups(services)


async def test_editing_a_draft_that_was_never_saved_says_so(
    services: Services, slack: Slack, draft: StandupDraft
) -> None:
    body = click(slack.sent[0], 1)
    body["actions"] = [{"value": "apr_gone"}]
    await open_standup_edit_modal(services, body, slack)
    assert not slack.views and "no longer valid" in slack.updates[-1]["text"]


async def test_without_buttons_a_long_draft_still_arrives_whole(
    services: Services, slack: Slack
) -> None:
    services.chat.supports_actions = False  # type: ignore[union-attr]
    await submit(services, StandupDraft(user_id="ada", done=LONG), actor=ADA)
    (dm,) = slack.sent
    assert all(line in shown(dm) for line in LONG)
    assert {b["type"] for b in dm["blocks"]} == {"section"}


async def test_a_long_digest_is_posted(services: Services, slack: Slack) -> None:
    async with services.db.session() as session:
        for line in LONG:
            await EventStore(session).append(
                Event.new(ReportPosted(text=line), actor=ADA, source="api")
            )
        await session.commit()
    event = await post_digest(services, now=datetime.now(UTC) + timedelta(minutes=1))
    (post,) = slack.sent
    assert all(line in shown(post) for line in LONG)
    assert event.payload.message_ref == "1.0"  # type: ignore[union-attr]


async def test_a_long_meeting_summary_is_posted(services: Services, slack: Slack) -> None:
    meeting = MeetingRow(id="mtg_1", title="Planning")
    items = [
        Event.new(ActionItemCreated(item_id=f"item_{n}", title=line), actor=ADA, source="meeting")
        for n, line in enumerate(LONG)
    ]
    async with services.db.session() as session:
        out = await dispatch(session, services, meeting, items)
    assert out["summary_posted"] and "summary_error" not in out
    assert all(line in shown(slack.sent[0]) for line in LONG)


async def test_a_digest_that_slack_refuses_leaves_a_log_line(
    services: Services, slack: Slack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(slack, "chat_postMessage", lambda **_: 1 / 0)
    with capture_logs() as logs:
        event = await post_digest(services)
    assert event.payload.message_ref is None  # type: ignore[union-attr]
    assert [(entry["event"], entry["error_type"]) for entry in logs] == [
        ("digest.post_failed", "ZeroDivisionError")
    ]


async def test_a_long_approval_without_buttons_arrives_whole(
    services: Services, slack: Slack
) -> None:
    services.chat.supports_actions = False  # type: ignore[union-attr]
    async with services.db.session() as session:
        row = await approvals.request(
            session,
            requester=Actor.agent("ada.codex"),
            requested_of="ada",
            action="\n".join(LONG),
            action_type="github.issue.create",
            chat=services.chat,
        )
    (dm,) = slack.sent
    assert all(f"> {line}" in shown(dm) for line in LONG)
    assert f"relay approvals approve {row.id}" in dm["blocks"][-1]["elements"][0]["text"]


@pytest.mark.parametrize("action", ["x" * 7000, "\n".join(LONG)], ids=["one line", "many lines"])
async def test_a_long_approval_arrives_whole_and_loses_its_buttons_once_settled(
    services: Services, slack: Slack, action: str
) -> None:
    async with services.db.session() as session:
        row = await approvals.request(
            session,
            requester=Actor.agent("ada.codex"),
            requested_of="ada",
            action=action,
            action_type="github.issue.create",
            chat=services.chat,
        )
        await session.commit()
    (dm,) = slack.sent
    await _resolve_from_slack(services, click(dm, 0), slack, "approved")
    (settled,) = slack.updates
    assert "Approved" in shown(settled)
    for message in (dm, settled):
        # Every line of the action is quoted, so none of it can pass for Relay's own words.
        quoted = [ln[2:] for ln in shown(message).split("\n") if ln.startswith("> ")]
        assert "".join(quoted) == action.replace("\n", "")
        assert len(shown(message).split("\n")) == len(quoted) + 2
    assert row.id in shown(dm) and row.id in shown(settled)


def test_a_line_too_long_for_one_section_is_cut_at_a_space() -> None:
    parts = [b["text"]["text"] for b in sections("> " + "word " * 2000)]
    assert len(parts) == 4 and all(p.startswith("> word ") and p.endswith("word ") for p in parts)
    # There may be no space to cut at, or only the one after the quote mark.
    assert [len(b["text"]["text"]) for b in sections("> " + "x" * 6000)] == [3000, 3000, 6]
    assert [len(b["text"]["text"]) for b in sections(" " + "x" * 6000)] == [3000, 3000, 1]


@pytest.mark.parametrize(
    "text, parts",
    [
        ("", 0),
        ("\n", 0),
        ("short", 1),
        ("a\nb", 1),
        ("word " * 599 + "words", 1),  # 3000 characters
        ("word " * 600 + "x", 2),
        ("x" * 9001, 4),
        ("> " + "x" * 9000, 4),
        ("x" * 2998 + "\ny", 1),  # 3000 with the line break
        ("x" * 2999 + "\ny", 2),
        ("x" * 3000 + "\n\n" + "y" * 3000, 2),
        ("ab\n" * 5000, 5),
    ],
    ids=range(12),
)
def test_sections_hold_all_of_a_text(text: str, parts: int) -> None:
    found = [b["text"]["text"] for b in sections(text)]
    assert len(found) == parts and all(part.strip() and len(part) <= 3000 for part in found)
    joined = "\n".join(found)
    if text.startswith("> "):
        assert all(part.startswith("> ") for part in found)
        joined = "> " + joined.replace("> ", "")
    assert "".join(joined.split()) == "".join(text.split())
