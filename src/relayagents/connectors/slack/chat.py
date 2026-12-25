"""``ChatApp`` implementation on the Slack Web API (bot token from the single Relay app)."""

from __future__ import annotations

from html import escape
from typing import Any, cast

from aiohttp import ClientConnectorError
from slack_sdk.http_retry.builtin_async_handlers import (
    AsyncConnectionErrorRetryHandler,
    AsyncRateLimitErrorRetryHandler,
)
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse
from sqlalchemy import select

from relayagents.core.db import Database
from relayagents.core.models import UserRow
from relayagents.core.protocols import ChatMessageRef


def _body(resp: AsyncSlackResponse) -> dict[str, Any]:
    """The JSON body of a Web API response (always a dict for the methods Relay calls)."""
    return cast(dict[str, Any], resp.data)


def plain(text: str) -> str:
    """Text from outside the team, safe to put in a Slack message: one line of at most 200
    characters that cannot mention anyone, hide a link behind other words, or open a code block.

    Escaping alone does not stop mentions: in Block Kit text Slack also reads a bare "@channel".
    """
    line = "".join(c for c in " ".join(text.split()) if c.isprintable())[:200]
    return escape(line, quote=False).replace("`", "'").replace("@", "@\u200b")


class SlackChatApp:
    def __init__(self, bot_token: str, db: Database, *, supports_actions: bool = True) -> None:
        # Retry only when Slack cannot have the message: it said 429, or nothing connected. The
        # SDK's default also retries a connection that dropped, which can send a message twice.
        self.client = AsyncWebClient(
            token=bot_token,
            retry_handlers=[
                AsyncRateLimitErrorRetryHandler(max_retry_count=2),
                AsyncConnectionErrorRetryHandler(error_types=[ClientConnectorError]),
            ],
        )
        self.db = db
        self.supports_actions = supports_actions
        self._dm_cache: dict[
            str, str
        ] = {}  # keyed by Slack user id, so a rebinding takes effect at once

    async def _slack_user(self, user_id: str) -> str:
        async with self.db.session() as session:
            row = await session.scalar(select(UserRow).where(UserRow.id == user_id))
        if row is None or not row.slack_user_id:
            raise LookupError(
                f"user {user_id!r} has no slack_user_id; set it with `relay me --slack-user-id U...`"
            )
        return row.slack_user_id

    async def _dm_channel(self, user_id: str) -> str:
        slack_user = await self._slack_user(user_id)
        if slack_user in self._dm_cache:
            return self._dm_cache[slack_user]
        resp = await self.client.conversations_open(users=[slack_user])
        channel: str = _body(resp)["channel"]["id"]
        self._dm_cache[slack_user] = channel
        return channel

    async def post(
        self,
        channel: str,
        text: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        attribution: str | None = None,
    ) -> ChatMessageRef:
        body = text if not attribution else f"{text}\n_{attribution}_"
        blks = blocks
        if attribution and blocks is None:
            blks = [
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": f":robot_face: {attribution}"}],
                },
            ]
        resp = await self.client.chat_postMessage(channel=channel, text=body, blocks=blks)
        return ChatMessageRef(channel=_body(resp)["channel"], ts=_body(resp)["ts"])

    async def dm(
        self, user_id: str, text: str, *, blocks: list[dict[str, Any]] | None = None
    ) -> ChatMessageRef:
        channel = await self._dm_channel(user_id)
        resp = await self.client.chat_postMessage(channel=channel, text=text, blocks=blocks)
        return ChatMessageRef(channel=_body(resp)["channel"], ts=_body(resp)["ts"])

    async def update(
        self, ref: ChatMessageRef, text: str, *, blocks: list[dict[str, Any]] | None = None
    ) -> None:
        await self.client.chat_update(channel=ref.channel, ts=ref.ts, text=text, blocks=blocks)


class RecordingChatApp:
    """In-memory ChatApp for tests and `RELAY_ENVIRONMENT=test`. Records every call."""

    def __init__(self, *, supports_actions: bool = True) -> None:
        self.posts: list[dict[str, Any]] = []
        self.dms: list[dict[str, Any]] = []
        self.supports_actions = supports_actions
        self._n = 0

    def _ref(self, channel: str) -> ChatMessageRef:
        self._n += 1
        return ChatMessageRef(channel=channel, ts=f"{self._n}.000")

    async def post(
        self,
        channel: str,
        text: str,
        *,
        blocks: list[dict[str, Any]] | None = None,
        attribution: str | None = None,
    ) -> ChatMessageRef:
        self.posts.append(
            {"channel": channel, "text": text, "blocks": blocks, "attribution": attribution}
        )
        return self._ref(channel)

    async def dm(
        self, user_id: str, text: str, *, blocks: list[dict[str, Any]] | None = None
    ) -> ChatMessageRef:
        self.dms.append({"user_id": user_id, "text": text, "blocks": blocks})
        return self._ref(f"D{user_id}")

    async def update(
        self, ref: ChatMessageRef, text: str, *, blocks: list[dict[str, Any]] | None = None
    ) -> None:
        self.posts.append(
            {"channel": ref.channel, "ts": ref.ts, "text": text, "blocks": blocks, "update": True}
        )
