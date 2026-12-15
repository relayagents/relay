"""Regression tests for the second self-review round."""

from __future__ import annotations

from collections.abc import Sequence

import httpx
import pytest

from relayagents.api.routes.users import AddUserIn, create_user_with_tokens
from relayagents.connectors.memory.embeddings import PydanticAIEmbedder, embed_events
from relayagents.connectors.slack.chat import RecordingChatApp
from relayagents.core.config import Settings
from relayagents.core.events import Actor
from relayagents.tools.rest import TOOLS_PREFIX
from tests.conftest import auth

EMBEDDING_DIM = Settings.model_fields["embedding_dim"].default


async def test_add_user_slack_clash_is_409_and_reissue_updates_bindings(services, team) -> None:  # type: ignore[no-untyped-def]
    from fastapi import HTTPException

    who = Actor.system("relay.test")
    with pytest.raises(HTTPException) as exc:
        await create_user_with_tokens(
            services, AddUserIn(id="bob", display_name="Bob", slack_user_id="UGRACE"), issued_by=who
        )
    assert exc.value.status_code == 409
    out = await create_user_with_tokens(
        services,
        AddUserIn(
            id="grace",
            display_name="Grace",
            slack_user_id="UGRACE2",
            github_login="gh-grace",
            reissue=True,
        ),
        issued_by=who,
    )
    assert out.user.slack_user_id == "UGRACE2" and out.user.github_login == "gh-grace"


async def test_non_interactive_chat_gets_cli_instructions_not_buttons(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    services.chat = RecordingChatApp(supports_actions=False)
    r = await client.post(
        f"{TOOLS_PREFIX}/request_approval",
        json={"action": "x", "wait": False},
        headers=auth(team["ada"]["agent"]),
    )
    blocks = services.chat.dms[-1]["blocks"]
    assert all(b["type"] != "actions" for b in blocks)
    assert "relay approvals approve" in blocks[-1]["elements"][0]["text"]
    d = (await client.post("/v1/auth/device", json={"user_id": "grace", "label": "cli"})).json()
    assert d["slack"] is False and not any("Login request" in m["text"] for m in services.chat.dms)
    # the CLI path still works for the human
    r = await client.post(
        f"/v1/approvals/{r.json()['approval_id']}/resolve",
        json={"decision": "approved"},
        headers=auth(team["ada"]["human"]),
    )
    assert r.status_code == 200


async def test_approval_action_text_is_redacted(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    await client.post(
        f"{TOOLS_PREFIX}/request_approval",
        json={
            "action": "call x with Authorization: Bearer sk-abcdefghijklmnopqrstuv",
            "wait": False,
        },
        headers=auth(team["ada"]["agent"]),
    )
    listed = (await client.get("/v1/approvals", headers=auth(team["ada"]["human"]))).json()
    assert "sk-" not in listed[0]["action"] and "***" in listed[0]["action"]
    rep = await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "used token rly_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 today"},
        headers=auth(team["ada"]["agent"]),
    )
    ev = (
        await client.get(f"/v1/events/{rep.json()['event_id']}", headers=auth(team["ada"]["human"]))
    ).json()
    assert "rly_" not in ev["payload"]["text"]


async def test_bad_transcript_leaves_no_orphaned_files(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        "/v1/meetings",
        data={"title": "x"},
        files={"transcript": ("t.json", b"not json at all", "application/json")},
        headers=auth(team["ada"]["human"]),
    )
    assert r.status_code == 422
    meetings_dir = services.settings.data_dir / "meetings"
    assert not meetings_dir.exists() or not any(meetings_dir.iterdir())


class FlakyModel:
    """Fails whole batches that contain a poison input, like a provider 400."""

    model_name = "flaky"

    async def embed_documents(self, texts: Sequence[str]):  # type: ignore[no-untyped-def]
        class R:
            embeddings = [[1.0] * EMBEDDING_DIM for _ in texts]

        if any("POISON" in t for t in texts):
            raise RuntimeError("400 bad input")
        return R()


async def test_embedder_falls_back_per_item_on_batch_failure(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    emb = PydanticAIEmbedder.__new__(PydanticAIEmbedder)
    emb.model_name = "flaky"
    emb.dim = EMBEDDING_DIM
    emb._embedder = FlakyModel()  # type: ignore[assignment]
    vecs = await emb.embed_documents(["fine", "POISON", "also fine", "x" * 20000])
    assert [v is None for v in vecs] == [False, True, False, False]
    assert len(vecs[3]) == EMBEDDING_DIM  # type: ignore[arg-type]


async def test_embed_events_skips_rejected_inputs(services) -> None:  # type: ignore[no-untyped-def]
    from relayagents.core.events import DecisionMade, Event
    from relayagents.core.store import EventStore

    async with services.db.session() as session:
        a = await EventStore(session).append(
            Event.new(
                DecisionMade(decision_id="a", statement="fine"),
                actor=Actor.human("ada"),
                source="meeting",
            )
        )
        b = await EventStore(session).append(
            Event.new(
                DecisionMade(decision_id="b", statement="POISON"),
                actor=Actor.human("ada"),
                source="meeting",
            )
        )
        await session.commit()
    emb = PydanticAIEmbedder.__new__(PydanticAIEmbedder)
    emb.model_name = "flaky"
    emb.dim = EMBEDDING_DIM
    emb._embedder = FlakyModel()  # type: ignore[assignment]
    assert await embed_events(services.db, emb, [a, b]) == 1


async def test_new_events_are_queued_for_indexing(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    class Queue:
        def __init__(self) -> None:
            self.jobs: list[tuple[str, tuple]] = []

        async def enqueue_job(self, name: str, *args, **kw):  # type: ignore[no-untyped-def]
            self.jobs.append((name, args))

    services.queue = Queue()
    await client.post(
        f"{TOOLS_PREFIX}/report", json={"text": "indexed?"}, headers=auth(team["ada"]["agent"])
    )
    await client.post(
        "/v1/events",
        json={"payload": {"type": "decision.made", "decision_id": "d", "statement": "s"}},
        headers=auth(team["ada"]["human"]),
    )
    assert [j[0] for j in services.queue.jobs] == ["index_events", "index_events"]
    assert all(len(j[1][0]) == 1 and j[1][0][0].startswith("evt_") for j in services.queue.jobs)


async def test_agents_cannot_resolve_via_rest(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        f"{TOOLS_PREFIX}/request_approval",
        json={"action": "x", "wait": False},
        headers=auth(team["grace"]["agent"]),
    )
    assert (
        await client.post(
            f"/v1/approvals/{r.json()['approval_id']}/resolve",
            json={"decision": "approved"},
            headers=auth(team["grace"]["agent"]),
        )
    ).status_code == 403


# ---- round 3 -----------------------------------------------------------------------------------


def test_redaction_leaves_ordinary_words_alone() -> None:
    from relayagents.core.redact import redact

    assert redact("the bearer of bad news: prod is down") == "the bearer of bad news: prod is down"
    assert redact("Authorization: Bearer abcdefghijklmnopqrstuvwxyz") == "Authorization: ***"


async def test_cli_approval_of_a_standup_draft_posts_it(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    services.chat = RecordingChatApp(supports_actions=False)
    agent, human = team["grace"]["agent"], team["grace"]["human"]
    await client.post(f"{TOOLS_PREFIX}/report", json={"text": "cache landed"}, headers=auth(agent))
    draft = (await client.get("/v1/standups/draft", headers=auth(agent))).json()
    sub = (await client.post("/v1/standups", json=draft, headers=auth(agent))).json()
    assert sub["mode"] == "draft" and "relay approvals approve" in services.chat.dms[-1]["text"]
    r = await client.post(
        f"/v1/approvals/{sub['approval_id']}/resolve",
        json={"decision": "approved"},
        headers=auth(human),
    )
    assert r.status_code == 200 and r.json()["posted_event_id"].startswith("evt_")
    standup, retired = services.chat.posts[-2:]
    assert standup["channel"] == "C_TEAM" and "cache landed" in standup["text"]
    # The draft DM is replaced, so it cannot be posted a second time from Slack.
    assert retired["update"] and retired["text"].startswith(":white_check_mark: Approved")
    evs = (
        await client.get("/v1/events", params={"type": ["standup.posted"]}, headers=auth(human))
    ).json()
    assert len(evs) == 1 and evs[0]["actor"] == {"kind": "human", "id": "grace"}


async def test_reissue_can_promote_and_change_timezone(services, team) -> None:  # type: ignore[no-untyped-def]
    out = await create_user_with_tokens(
        services,
        AddUserIn(
            id="grace", display_name="Grace", timezone="Europe/Berlin", is_admin=True, reissue=True
        ),
        issued_by=Actor.system("relay.test"),
    )
    assert out.user.is_admin is True and out.user.timezone == "Europe/Berlin"
    out = await create_user_with_tokens(
        services,
        AddUserIn(id="grace", display_name="Grace", timezone="UTC", reissue=True),
        issued_by=Actor.system("relay.test"),
    )
    assert out.user.timezone == "UTC" and out.user.is_admin is True  # no silent demotion


async def test_ask_and_standups_are_queued_for_indexing(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    class Queue:
        def __init__(self) -> None:
            self.jobs: list[str] = []

        async def enqueue_job(self, name: str, *args, **kw):  # type: ignore[no-untyped-def]
            self.jobs.append(name)

    services.queue = Queue()
    await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "grace", "question": "who owns the pager?"},
        headers=auth(team["ada"]["agent"]),
    )
    await client.patch(
        "/v1/me", json={"standup_mode": "auto"}, headers=auth(team["grace"]["human"])
    )
    draft = (await client.get("/v1/standups/draft", headers=auth(team["grace"]["agent"]))).json()
    await client.post("/v1/standups", json=draft, headers=auth(team["grace"]["agent"]))
    assert services.queue.jobs == ["index_events", "index_events"]


async def test_embed_backlog_sweeps_unembedded_events(services) -> None:  # type: ignore[no-untyped-def]
    from relayagents.core.events import DecisionMade, Event
    from relayagents.core.store import EventStore
    from relayagents.workers.jobs import embed_backlog

    class Dim:
        model_name = "dim"

        async def embed_query(self, text: str) -> list[float]:
            return [1.0] * EMBEDDING_DIM

        async def embed_documents(self, texts: Sequence[str]):  # type: ignore[no-untyped-def]
            return [[1.0] * EMBEDDING_DIM for _ in texts]

    async with services.db.session() as session:
        for i in range(3):
            await EventStore(session).append(
                Event.new(
                    DecisionMade(decision_id=f"d{i}", statement=f"decision {i}"),
                    actor=Actor.human("ada"),
                    source="meeting",
                )
            )
        await session.commit()
    assert await embed_backlog({"services": services}) == 0  # no embedder → no-op
    services.embedder = Dim()
    assert await embed_backlog({"services": services}) == 3
    assert await embed_backlog({"services": services}) == 0  # nothing left


@pytest.mark.parametrize("close", [False, True])
async def test_report_on_an_unknown_item_is_rejected_before_anything_is_logged(
    client: httpx.AsyncClient, services, team, close: bool
) -> None:  # type: ignore[no-untyped-def]
    # First compose boot: `relay report --item-id item_nope` succeeded, and with --close-item it
    # appended action_item.closed for an item that never existed, which the log cannot take back.
    from sqlalchemy import func, select

    from relayagents.core.models import EventRow

    async def count() -> int:
        async with services.db.session() as session:
            # tool.called / tool.result audit the refused call, as they should; count the rest.
            q = select(func.count()).select_from(EventRow).where(~EventRow.type.like("tool.%"))
            return int(await session.scalar(q) or 0)

    before = await count()
    r = await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "done", "item_id": "item_nope", "close_item": close},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 400 and "item_nope" in r.json()["detail"]
    assert await count() == before


async def test_backlog_advances_past_rejected_page_and_wraps(services) -> None:  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock

    from relayagents.core.events import DecisionMade, Event
    from relayagents.core.store import EventStore
    from relayagents.workers.jobs import embed_backlog

    async with services.db.session() as session:
        store = EventStore(session)
        for i in range(201):
            await store.append(
                Event.new(
                    DecisionMade(decision_id=f"d{i}", statement=f"decision {i}"),
                    actor=Actor.human("ada"),
                    source="meeting",
                )
            )
        await session.commit()

    cursor: dict[str, int] = {}
    redis = AsyncMock()
    redis.get.side_effect = cursor.get
    redis.set.side_effect = lambda key, value, **kw: cursor.update({key: value})
    redis.delete.side_effect = cursor.pop
    services.embedder = AsyncMock()
    services.embedder.embed_documents.side_effect = [
        [None] * 200,
        [[1.0] * EMBEDDING_DIM],
        [None] * 200,
    ]
    ctx = {"services": services, "redis": redis}
    assert await embed_backlog(ctx) == 0
    assert await embed_backlog(ctx) == 1
    assert await embed_backlog(ctx) == 0
    assert services.embedder.embed_documents.await_count == 3
