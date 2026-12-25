"""The Slack Web API client: what it retries, and text from outside the team."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from aiohttp import ClientConnectorError, web
from slack_sdk.errors import SlackApiError

from relayagents.connectors.slack.chat import SlackChatApp, plain
from relayagents.core.db import Database

pytestmark = pytest.mark.usefixtures("team")


class FakeSlack:
    """Answers chat.postMessage with the planned replies in turn, then with success."""

    def __init__(self) -> None:
        self.plan: list[str] = []
        self.posts = 0
        self.url = ""

    async def handle(self, request: web.Request) -> web.Response:
        if request.path.endswith("conversations.open"):
            return web.json_response({"ok": True, "channel": {"id": "D1"}})
        self.posts += 1
        reply = self.plan.pop(0) if self.plan else "ok"
        if reply == "429":
            body = {"ok": False, "error": "ratelimited"}
            return web.json_response(body, status=429, headers={"Retry-After": "7"})
        if reply == "drop":
            assert request.transport is not None
            request.transport.close()  # Slack has the message; Relay never hears back
        return web.json_response({"ok": True, "channel": "D1", "ts": "1.0"})


@pytest.fixture
async def slack() -> AsyncIterator[FakeSlack]:
    fake = FakeSlack()
    app = web.Application()
    app.router.add_post("/{method}", fake.handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    fake.url = f"http://127.0.0.1:{runner.addresses[0][1]}/"
    yield fake
    await runner.cleanup()


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("slack_sdk.http_retry.builtin_async_handlers.asyncio.sleep", sleep)
    return slept


def chat(slack: FakeSlack, db: Database) -> SlackChatApp:
    app = SlackChatApp("xoxb-test", db)
    app.client.base_url = slack.url
    return app


async def test_a_rate_limited_dm_waits_and_is_sent_once(slack, services, waits) -> None:
    slack.plan = ["429", "429"]
    assert (await chat(slack, services.db).dm("ada", "hi")).ts == "1.0"
    assert slack.posts == 3
    assert [int(w) for w in waits] == [7, 7]


async def test_a_lasting_rate_limit_is_an_error(slack, services, waits) -> None:
    slack.plan = ["429"] * 9
    with pytest.raises(SlackApiError):
        await chat(slack, services.db).dm("ada", "hi")
    assert slack.posts == 3


async def test_a_dropped_connection_never_sends_twice(slack, services) -> None:
    """The SDK retries these by default, although Slack may already have the message."""
    slack.plan = ["drop"]
    with pytest.raises(Exception, match="disconnected"):
        await asyncio.wait_for(chat(slack, services.db).dm("ada", "hi"), 10)
    assert slack.posts == 1


async def test_a_connection_that_never_opened_is_tried_again(slack, services, waits) -> None:
    app = chat(slack, services.db)
    app.client.base_url = "http://127.0.0.1:1/"
    with pytest.raises(ClientConnectorError):
        await app.dm("ada", "hi")
    assert len(waits) == 1


@pytest.mark.parametrize(
    "text, safe",
    [
        ("<!channel> <@U1>", "&lt;!channel&gt; &lt;@\u200bU1&gt;"),
        ("<https://evil.example|docs>", "&lt;https://evil.example|docs&gt;"),
        ("ask @everyone", "ask @\u200beveryone"),  # Slack also reads the bare form in blocks
        ("one\n*Blocked*\r\n\u2028two", "one *Blocked* two"),
        ("```open", "'''open"),
        ("a\u202eb\x00c", "abc"),  # right-to-left override, and a control character
        ("Fix R&D", "Fix R&amp;D"),
    ],
)
def test_text_from_outside_the_team_is_inert(text: str, safe: str) -> None:
    assert plain(text) == safe


def test_long_text_from_outside_the_team_is_cut_before_it_is_escaped() -> None:
    assert plain("<" * 300) == "&lt;" * 200
