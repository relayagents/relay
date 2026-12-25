"""Regression tests for the first security review. Each test is an attack that used to work."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from relayagents.api.a2a_broker import broker
from relayagents.api.a2a_broker.types import Message
from relayagents.api.auth import DEFAULT_SCOPES, mint_token
from relayagents.api.routes.users import AddUserIn, approve_device, create_user_with_tokens
from relayagents.core.events import Actor, DecisionMade, Event, QuestionAnswered, QuestionOpened
from relayagents.core.ids import new_id
from relayagents.core.models import MeetingRow
from relayagents.core.projections import apply as project
from relayagents.core.store import EventStore
from relayagents.tools.rest import TOOLS_PREFIX
from relayagents.tools.runtime import redact
from tests.conftest import FIXTURES, auth, create_item


async def test_agent_cannot_mint_a_human_token(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        "/v1/tokens", json={"label": "x", "actor_kind": "human"}, headers=auth(team["ada"]["agent"])
    )
    assert r.status_code == 403
    r = await client.post(
        "/v1/tokens",
        json={"label": "x", "actor_kind": "agent", "harness": "codex"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 403
    # the human can, and it is logged
    r = await client.post(
        "/v1/tokens",
        json={"label": "laptop", "actor_kind": "agent", "harness": "codex"},
        headers=auth(team["ada"]["human"]),
    )
    assert r.status_code == 201 and r.json()["actor"] == {"kind": "agent", "id": "ada.codex"}
    evs = (
        await client.get(
            "/v1/events", params={"thread": "tokens:ada"}, headers=auth(team["ada"]["human"])
        )
    ).json()
    assert [e["type"] for e in evs][-1] == "token.issued" and evs[-1]["payload"][
        "issued_via"
    ] == "api"


async def test_token_revocation(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    human = team["grace"]["human"]
    minted = (await client.post("/v1/tokens", json={"label": "tmp"}, headers=auth(human))).json()
    assert (await client.get("/v1/me", headers=auth(minted["token"]))).status_code == 200
    assert (
        await client.delete(
            f"/v1/tokens/{minted['token_id']}", headers=auth(team["grace"]["agent"])
        )
    ).status_code == 403
    assert (
        await client.delete(f"/v1/tokens/{minted['token_id']}", headers=auth(team["ada"]["human"]))
    ).status_code == 404  # not yours
    assert (
        await client.delete(f"/v1/tokens/{minted['token_id']}", headers=auth(human))
    ).status_code == 200
    assert (await client.get("/v1/me", headers=auth(minted["token"]))).status_code == 401
    listed = (await client.get("/v1/tokens", headers=auth(human))).json()
    assert any(t["token_id"] == minted["token_id"] and t["revoked_at"] for t in listed)


async def test_admin_agent_token_is_not_an_admin(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    body = {"id": "mallory", "display_name": "M"}
    assert (
        await client.post("/v1/users", json=body, headers=auth(team["ada"]["agent"]))
    ).status_code == 403
    assert (
        await client.post("/v1/users", json=body, headers=auth(team["grace"]["human"]))
    ).status_code == 403
    r = await client.post("/v1/users", json=body, headers=auth(team["ada"]["human"]))
    assert r.status_code == 201


async def test_add_user_does_not_reissue_tokens_for_existing_users(
    client: httpx.AsyncClient, team
) -> None:  # type: ignore[no-untyped-def]
    admin = auth(team["ada"]["human"])
    r = await client.post("/v1/users", json={"id": "grace", "display_name": "Grace"}, headers=admin)
    assert r.status_code == 409
    r = await client.post(
        "/v1/users", json={"id": "grace", "display_name": "Grace", "reissue": True}, headers=admin
    )
    assert r.status_code == 201
    evs = (await client.get("/v1/events", params={"thread": "tokens:grace"}, headers=admin)).json()
    assert evs[-1]["payload"]["issued_via"] == "admin" and evs[-1]["actor"] == {
        "kind": "human",
        "id": "ada",
    }
    assert (
        await client.post("/v1/users", json={"id": "relay", "display_name": "x"}, headers=admin)
    ).status_code == 400


async def test_agents_cannot_change_identity_bindings(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.patch(
        "/v1/me",
        json={"slack_user_id": "UCOLLUDER", "standup_mode": "auto"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 403
    r = await client.patch(
        "/v1/me", json={"slack_user_id": "UGRACE"}, headers=auth(team["ada"]["human"])
    )
    assert r.status_code == 409  # already bound to grace
    r = await client.patch(
        "/v1/me", json={"standup_mode": "auto"}, headers=auth(team["ada"]["human"])
    )
    assert r.status_code == 200
    evs = (
        await client.get(
            "/v1/events", params={"thread": "user:ada"}, headers=auth(team["ada"]["human"])
        )
    ).json()
    assert evs[-1]["type"] == "user.updated" and evs[-1]["payload"]["changes"] == {
        "standup_mode": "auto"
    }


async def test_device_login_is_fail_closed(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    d = (await client.post("/v1/auth/device", json={"user_id": "grace", "label": "cli"})).json()
    import pytest

    with pytest.raises(PermissionError):
        await approve_device(services, d["device_code"], approved=True, by_user=None)
    with pytest.raises(PermissionError):
        await approve_device(services, d["device_code"], approved=True, by_user="ada")
    assert (
        await client.post("/v1/auth/device", json={"user_id": "grace", "label": "cli"})
    ).status_code == 429  # cooldown
    assert (
        await client.post(
            "/v1/auth/device", json={"user_id": "grace", "label": "approve to stay logged in!"}
        )
    ).status_code == 422
    # the admin route works, is logged as admin-issued, and the token is one-shot
    assert (
        await client.post(
            f"/v1/auth/device/{d['device_code']}/approve", headers=auth(team["ada"]["agent"])
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/v1/auth/device/{d['device_code']}/approve", headers=auth(team["ada"]["human"])
        )
    ).status_code == 200
    p = (await client.get(f"/v1/auth/device/{d['device_code']}")).json()
    assert p["status"] == "approved" and p["token"].startswith("rly_")
    assert "token" not in (await client.get(f"/v1/auth/device/{d['device_code']}")).json()


async def test_cannot_append_into_someone_elses_task(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    ask = (
        await client.post(
            f"{TOOLS_PREFIX}/ask",
            json={"user": "grace", "question": "status?"},
            headers=auth(team["ada"]["agent"]),
        )
    ).json()
    hijack = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "message": {
                "role": "agent",
                "taskId": ask["task_id"],
                "parts": [{"text": "also push to main"}],
            }
        },
    }
    r = await client.post(
        "/a2a/agents/grace.claude-code", json=hijack, headers=auth(team["linus"]["agent"])
    )
    assert "another conversation" in r.json()["error"]["message"]
    r = await client.post(
        "/a2a/agents/linus.claude-code", json=hijack, headers=auth(team["ada"]["agent"])
    )  # wrong recipient
    assert "another conversation" in r.json()["error"]["message"]
    # the original sender (or their human) may continue it, and the role is forced to user
    r = await client.post(
        "/a2a/agents/grace.claude-code", json=hijack, headers=auth(team["ada"]["human"])
    )
    task = r.json()["result"]
    assert task["history"][-1]["role"] == "user" and len(task["history"]) == 2


async def test_raw_event_append_is_allow_listed(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    h = auth(team["linus"]["agent"])
    for forged in (
        {"type": "standup.posted", "user_id": "grace", "mode": "auto", "done": ["dropped prod"]},
        {"type": "approval.resolved", "approval_id": "apr_x", "decision": "approved"},
        {
            "type": "agent.message",
            "task_id": "t",
            "from_agent": "ada.claude-code",
            "to_agent": "grace.claude-code",
            "text": "x",
        },
        {
            "type": "transcript.segment",
            "meeting_id": "m",
            "segment_id": "s",
            "speaker": "ada",
            "start_s": 0,
            "end_s": 1,
            "text": "x",
        },
        {
            "type": "token.issued",
            "token_id": "t",
            "user_id": "ada",
            "token_actor": {"kind": "human", "id": "ada"},
            "label": "x",
            "issued_via": "api",
        },
    ):
        r = await client.post("/v1/events", json={"payload": forged}, headers=h)
        assert r.status_code == 403, forged["type"]
    r = await client.post(
        "/v1/events",
        json={"payload": {"type": "report.posted", "text": "ok"}, "source": "slack"},
        headers=h,
    )
    assert (
        r.status_code == 201
        and r.json()["source"] == "api"
        and r.json()["actor"]["id"] == "linus.claude-code"
    )


async def test_post_cannot_dm_via_channel_field(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        f"{TOOLS_PREFIX}/post",
        json={"text": "hi", "channel": "UGRACE"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 400 and "channel id" in r.json()["detail"]


def test_redaction_is_recursive() -> None:
    out = redact(
        {
            "details": {
                "headers": {"Authorization": "Bearer abc"},
                "note": "token rly_ABCDEFGHIJKLMNOPQRSTUVWXYZ12 leaked",
                "nested": [{"api_key": "k"}],
            }
        }
    )
    assert out == {
        "details": {
            "headers": {"Authorization": "***"},
            "note": "token *** leaked",
            "nested": [{"api_key": "***"}],
        }
    }


async def test_approval_details_are_redacted(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        f"{TOOLS_PREFIX}/request_approval",
        json={
            "action": "call x",
            "details": {"headers": {"Authorization": "Bearer sk-abcdefghijklmnopqrstuv"}},
            "wait": False,
        },
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 200 and r.json()["notified"] is True
    ev = (
        await client.get(
            "/v1/events",
            params={"thread": r.json()["approval_id"]},
            headers=auth(team["ada"]["human"]),
        )
    ).json()[0]
    assert ev["payload"]["details"] == {"headers": {"Authorization": "***"}}
    # the stored approval row too, not only the event
    from relayagents.core.models import ApprovalRow

    async with services.db.session() as session:
        row = await session.get(ApprovalRow, r.json()["approval_id"])
    assert row is not None and row.details == {"headers": {"Authorization": "***"}}


async def test_upload_size_cap(client: httpx.AsyncClient, team, services) -> None:  # type: ignore[no-untyped-def]
    services.settings.max_upload_mb = 1
    big = b"\0" * (2 << 20)
    r = await client.post(
        "/v1/meetings",
        data={"title": "x"},
        files={"audio": ("big.wav", big, "audio/wav")},
        headers=auth(team["ada"]["human"]),
    )
    assert r.status_code == 413
    assert not list((services.settings.data_dir / "meetings").rglob("audio.wav"))
    ok = await client.post(
        "/v1/meetings",
        data={"title": "x"},
        files={
            "audio": ("sample_audio.wav", (FIXTURES / "sample_audio.wav").read_bytes(), "audio/wav")
        },
        headers=auth(team["ada"]["human"]),
    )
    assert ok.status_code == 202


async def test_events_actor_filter_includes_a_users_agents(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "by grace's agent"},
        headers=auth(team["grace"]["agent"]),
    )
    await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "by grace herself"},
        headers=auth(team["grace"]["human"]),
    )
    both = (
        await client.post(
            f"{TOOLS_PREFIX}/events",
            json={"actor": "grace", "since": "1h"},
            headers=auth(team["ada"]["human"]),
        )
    ).json()["events"]
    assert {e["actor"]["id"] for e in both} == {"grace", "grace.claude-code"}
    only = (
        await client.post(
            f"{TOOLS_PREFIX}/events",
            json={"actor": "grace.claude-code", "since": "1h"},
            headers=auth(team["ada"]["human"]),
        )
    ).json()["events"]
    assert {e["actor"]["id"] for e in only} == {"grace.claude-code"}


async def _mint(services, actor: Actor, *scopes: str) -> dict[str, str]:  # type: ignore[no-untyped-def]
    async with services.db.session() as session:
        plain, _ = await mint_token(
            session,
            user_id=actor.user_id,
            actor=actor,
            label="narrow",
            settings=services.settings,
            issued_by=Actor.human(actor.user_id),
            issued_via="api",
            scopes=scopes,
        )
        await session.commit()
    return auth(plain)


async def test_rest_enforces_token_scopes(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    """REST honors a narrowed token the same way MCP does (``required_scopes``)."""
    agent = Actor.agent("ada.claude-code")
    full = auth(team["grace"]["agent"])
    event_id = (await client.get("/v1/events", headers=full)).json()[0]["id"]
    # one task addressed to ada's agent, so ada's agent may read and update it
    task_id = (
        await client.post(
            "/a2a/agents/ada.claude-code",
            json={"method": "message/send", "params": {"message": {"parts": [{"text": "hi"}]}}},
            headers=full,
        )
    ).json()["result"]["id"]
    send = {"method": "message/send", "params": {"message": {"parts": [{"text": "ping"}]}}}

    def calls(h: dict[str, str]):  # type: ignore[no-untyped-def]
        """(required scope, request) for every scoped REST surface."""
        return [
            ("tools", client.post(f"{TOOLS_PREFIX}/report", json={"text": "s"}, headers=h)),
            ("events:read", client.get("/v1/events", headers=h)),
            ("events:read", client.get(f"/v1/events/{event_id}", headers=h)),
            (
                "events:write",
                client.post(
                    "/v1/events",
                    json={"payload": {"type": "report.posted", "text": "s"}},
                    headers=h,
                ),
            ),
            ("a2a", client.get("/a2a/inbox", headers=h)),
            ("a2a", client.get("/a2a/agents", headers=h)),
            ("a2a", client.post("/a2a/agents", json={"card": {"name": "claude-code"}}, headers=h)),
            ("a2a", client.post("/a2a/agents/grace.claude-code", json=send, headers=h)),
            ("a2a", client.get(f"/a2a/tasks/{task_id}", headers=h)),
            ("a2a", client.post(f"/a2a/tasks/{task_id}", json={"state": "working"}, headers=h)),
        ]

    for held in ("", *DEFAULT_SCOPES):
        h = await _mint(services, agent, *([held] if held else []))
        for needed, call in calls(h):
            r = await call
            if needed == held:
                assert r.is_success, (held, needed, r.status_code, r.text)
                assert "error" not in r.json(), (held, needed, r.text)  # JSON-RPC errors are 200s
            else:
                assert r.status_code == 403, (held, needed, r.status_code, r.text)
                assert r.json()["detail"] == f"this token lacks the {needed!r} scope"

    # public surfaces stay public; identity routes need no scope
    none = await _mint(services, agent)
    assert (await client.get(TOOLS_PREFIX)).status_code == 200
    assert (await client.get("/v1/me", headers=none)).status_code == 200


async def test_minted_tokens_never_exceed_the_minting_tokens_scopes(  # type: ignore[no-untyped-def]
    client: httpx.AsyncClient, services, team
) -> None:
    """A narrowed token cannot mint itself (or anyone) a broader one."""

    async def scopes_of(h: dict[str, str]) -> list[str]:
        return (await client.get("/v1/me", headers=h)).json()["scopes"]

    # POST /v1/tokens: zero scopes in, zero scopes out, for a human or an agent token
    bare = await _mint(services, Actor.human("grace"))
    for kind in ("human", "agent"):
        r = await client.post("/v1/tokens", json={"actor_kind": kind}, headers=bare)
        assert r.status_code == 201, r.text
        minted = auth(r.json()["token"])
        assert await scopes_of(minted) == []
        r = await client.post(f"{TOOLS_PREFIX}/report", json={"text": "x"}, headers=minted)
        assert r.status_code == 403 and "'tools'" in r.json()["detail"]
    narrow = await _mint(services, Actor.human("grace"), "events:read")
    r = await client.post("/v1/tokens", json={}, headers=narrow)
    assert await scopes_of(auth(r.json()["token"])) == ["events:read"]
    # a full token still mints full tokens
    r = await client.post("/v1/tokens", json={}, headers=auth(team["grace"]["human"]))
    assert await scopes_of(auth(r.json()["token"])) == list(DEFAULT_SCOPES)

    # an admin's narrowed token cannot reissue full tokens
    admin = await _mint(services, Actor.human("ada"), "events:read")
    r = await client.post(
        "/v1/users", json={"id": "ada", "display_name": "Ada", "reissue": True}, headers=admin
    )
    assert r.status_code == 201, r.text
    out = r.json()
    assert await scopes_of(auth(out["human_token"])) == ["events:read"]

    # nor approve a device login into a full token
    d = (await client.post("/v1/auth/device", json={"user_id": "ada", "label": "cli"})).json()
    r = await client.post(f"/v1/auth/device/{d['device_code']}/approve", headers=admin)
    assert r.status_code == 200, r.text
    token = (await client.get(f"/v1/auth/device/{d['device_code']}")).json()["token"]
    assert await scopes_of(auth(token)) == ["events:read"]


async def _non_audit_events(services) -> int:  # type: ignore[no-untyped-def]
    from sqlalchemy import func, select

    from relayagents.core.models import EventRow

    async with services.db.session() as session:
        # tool.called / tool.result audit the refused call, as they should; count the rest.
        q = select(func.count()).select_from(EventRow).where(~EventRow.type.like("tool.%"))
        return int(await session.scalar(q) or 0)


async def test_cannot_close_a_teammates_item(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    # #32: report --close-item closed any item, as long as it existed.
    await create_item(services, "item_g", "grace")
    before = await _non_audit_events(services)
    for tok in (team["linus"]["agent"], team["linus"]["human"]):
        r = await client.post(
            f"{TOOLS_PREFIX}/report",
            json={"text": "done", "item_id": "item_g", "close_item": True},
            headers=auth(tok),
        )
        assert r.status_code == 400 and "assigned to grace" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before  # neither the report nor a closure
    r = await client.post(f"{TOOLS_PREFIX}/items", json={}, headers=auth(team["ada"]["human"]))
    assert "item_g" in {i["id"] for i in r.json()["items"]}  # still open
    # reporting progress on someone else's item, without closing it, stays allowed
    r = await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "paired with grace on it", "item_id": "item_g"},
        headers=auth(team["linus"]["agent"]),
    )
    assert r.status_code == 200 and r.json()["closed_item_id"] is None
    # the assignee's human (not only their agent) may close it
    r = await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "shipped", "item_id": "item_g", "close_item": True},
        headers=auth(team["grace"]["human"]),
    )
    assert r.status_code == 200 and r.json()["closed_item_id"] == "item_g"


async def test_an_unassigned_item_can_be_closed_by_anyone(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    await create_item(services, "item_u", None)
    r = await client.post(
        f"{TOOLS_PREFIX}/report",
        json={"text": "took care of it", "item_id": "item_u", "close_item": True},
        headers=auth(team["linus"]["agent"]),
    )
    assert r.status_code == 200 and r.json()["closed_item_id"] == "item_u"


@pytest.mark.parametrize("nobody", ["", "  ", "grcae"])
async def test_an_item_assigned_to_nobody_we_know_is_unassigned(
    client: httpx.AsyncClient, services, team, nobody: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #59: meeting participants are not checked against known users, so an item can be
    # assigned to "" or to a misspelled name. Nobody could then close or reassign it.
    async def publish(tok: str, **payload: str) -> httpx.Response:
        return await client.post("/v1/events", json={"payload": payload}, headers=auth(tok))

    for kind in ("human", "agent"):
        tok = team["linus"][kind]
        for n in ("report", "closed", "updated"):
            await create_item(services, f"item_{kind}_{n}", nobody)
        r = await client.post(
            f"{TOOLS_PREFIX}/report",
            json={"text": "did it", "item_id": f"item_{kind}_report", "close_item": True},
            headers=auth(tok),
        )
        assert r.status_code == 200, r.text
        assert r.json()["closed_item_id"] == f"item_{kind}_report"
        r = await publish(tok, type="action_item.closed", item_id=f"item_{kind}_closed")
        assert r.status_code == 201, r.text
        # handing it to a real person makes it theirs, and only theirs
        item = {"type": "action_item.updated", "item_id": f"item_{kind}_updated"}
        r = await publish(tok, **item, assignee="grace")
        assert r.status_code == 201, r.text
        r = await publish(tok, **item, assignee="linus")
        assert r.status_code == 403 and "assigned to grace" in r.json()["detail"], r.text


async def _ask(client: httpx.AsyncClient, tok: str, user: str, thread_id: str | None = None):  # type: ignore[no-untyped-def]
    body = {"user": user, "question": "status?"}
    if thread_id is not None:
        body["thread_id"] = thread_id
    return await client.post(f"{TOOLS_PREFIX}/ask", json=body, headers=auth(tok))


async def test_cannot_ask_into_a_thread_you_are_not_part_of(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # #31: ask took any caller-chosen thread_id, so a caller could post into someone else's
    # conversation, or into a thread that is not a conversation at all (a meeting, tokens:<user>).
    thread = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    before = await _non_audit_events(services)
    for foreign in (thread, "tokens:grace", "user:grace", "thr_made_up"):
        r = await _ask(client, team["linus"]["agent"], "grace", foreign)
        assert (
            r.status_code == 400 and "not a conversation you are part of" in r.json()["detail"]
        ), (foreign, r.text)
    assert await _non_audit_events(services) == before
    # the same id through the A2A binding, as a new task in that context
    send = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {"message": {"role": "user", "contextId": thread, "parts": [{"text": "hi"}]}},
    }
    r = await client.post(
        "/a2a/agents/grace.claude-code", json=send, headers=auth(team["linus"]["agent"])
    )
    assert "not a conversation you are part of" in r.json()["error"]["message"]
    assert await _non_audit_events(services) == before


async def test_participants_can_continue_a_thread(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    thread = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    # the person asked may reply in it, from their human token too
    r = await _ask(client, team["grace"]["human"], "ada", thread)
    assert r.status_code == 200 and r.json()["thread_id"] == thread, r.text
    # the asker may bring someone else in
    r = await _ask(client, team["ada"]["human"], "linus", thread)
    assert r.status_code == 200 and r.json()["thread_id"] == thread, r.text
    # who then takes part, and may continue it through the A2A binding as well
    send = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {"message": {"role": "user", "contextId": thread, "parts": [{"text": "hi"}]}},
    }
    r = await client.post(
        "/a2a/agents/grace.claude-code", json=send, headers=auth(team["linus"]["agent"])
    )
    assert r.json()["result"]["contextId"] == thread, r.text


async def test_a_conversation_with_someone_who_has_no_agent_has_participants_too(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # With no agent to hand it to there is no agent.message (ADR-0011): the question.opened that
    # `ask` writes is the only record of who takes part.
    made = await create_user_with_tokens(
        services, AddUserIn(id="edsger", display_name="Edsger"), issued_by=Actor.system("test")
    )
    r = await _ask(client, team["ada"]["agent"], "edsger")
    assert r.json()["to_agent"] is None, r.text
    thread = r.json()["thread_id"]
    for tok, who in ((team["ada"]["human"], "edsger"), (made.human_token, "ada")):
        assert (await _ask(client, tok, who, thread)).status_code == 200
    assert (await _ask(client, team["linus"]["human"], "edsger", thread)).status_code == 400


async def test_the_assignee_can_ask_in_an_items_thread(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # The PM opens each dispatched item's conversation under the item id; the assignee is in it.
    from relayagents.workers.pm import PM_ACTOR

    async with services.db.session() as session:
        await broker.send_message(
            session,
            from_actor=PM_ACTOR,
            to_agent="grace.claude-code",
            message=Message.from_text("Ship the cache", context_id="item_pm"),
            surfaced_to=["grace"],
            thread_checked=True,
        )
        await session.commit()
    r = await _ask(client, team["grace"]["agent"], "ada", "item_pm")
    assert r.status_code == 200 and r.json()["thread_id"] == "item_pm", r.text
    r = await _ask(client, team["linus"]["agent"], "ada", "item_pm")
    assert r.status_code == 400


async def test_an_item_thread_is_open_to_whoever_has_the_item(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # Review of #59: the PM opens an item's conversation only when the assignee has a registered
    # agent, and only with them. So an assignee without one, or a later one, could not ask in it.
    await create_item(services, "item_own", "grace")
    ask = {"user": "ada", "question": "Which cache?", "thread_id": "item_own"}

    async def asked(who: str) -> int:
        r = await client.post(f"{TOOLS_PREFIX}/ask", json=ask, headers=auth(team[who]["agent"]))
        return r.status_code

    assert (await asked("grace"), await asked("linus")) == (200, 400)
    payload = {"type": "action_item.updated", "item_id": "item_own", "assignee": "linus"}
    r = await client.post(
        "/v1/events", json={"payload": payload}, headers=auth(team["grace"]["human"])
    )
    assert r.status_code == 201, r.text
    assert await asked("linus") == 200


async def test_an_item_named_after_a_conversation_does_not_open_it(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # An A2A client once chose any id for its conversation, so an old one may look like an item's.
    async with services.db.session() as session:
        await broker.send_message(
            session,
            from_actor=Actor.agent("ada.claude-code"),
            to_agent="grace.claude-code",
            message=Message.from_text("just us", context_id="item_old"),
            thread_checked=True,
        )
        await session.commit()
    thread = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    for taken in ("item_old", thread, "tokens:ada"):
        await create_item(services, taken, "linus")
        assert (await _ask(client, team["linus"]["agent"], "ada", taken)).status_code == 400


async def test_raw_events_cannot_change_a_teammates_item(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # #32 again, one layer down: POST /v1/events published action_item.closed and .updated as-is,
    # so a teammate could close the item, or reassign it to themselves and then close it.
    await create_item(services, "item_raw", "grace")
    before = await _non_audit_events(services)
    for payload in (
        {"type": "action_item.closed", "item_id": "item_raw"},
        {"type": "action_item.updated", "item_id": "item_raw", "assignee": "linus"},
        {"type": "action_item.updated", "item_id": "item_raw", "status": "blocked"},
    ):
        r = await client.post(
            "/v1/events", json={"payload": payload}, headers=auth(team["linus"]["agent"])
        )
        assert r.status_code == 403 and "assigned to grace" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before
    # the assignee may hand it off, and then the new assignee owns it
    r = await client.post(
        "/v1/events",
        json={
            "payload": {"type": "action_item.updated", "item_id": "item_raw", "assignee": "linus"}
        },
        headers=auth(team["grace"]["agent"]),
    )
    assert r.status_code == 201, r.text
    r = await client.post(
        "/v1/events",
        json={"payload": {"type": "action_item.closed", "item_id": "item_raw"}},
        headers=auth(team["linus"]["human"]),
    )
    assert r.status_code == 201, r.text


async def _publish(
    client: httpx.AsyncClient, tok: str, thread_id: str | None = None, **payload: Any
) -> httpx.Response:
    body = {"payload": payload, "thread_id": thread_id}
    return await client.post("/v1/events", json=body, headers=auth(tok))


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_name_an_item_that_does_not_exist(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #62: the log is append-only, so an event about a missing item could never be taken back, and
    # standups and recall went on counting it.
    tok = team["linus"][kind]
    before = await _non_audit_events(services)
    for payload in (
        {"type": "report.posted", "text": "done"},
        {"type": "action_item.updated", "status": "blocked"},
        {"type": "action_item.closed"},
    ):
        for missing in ("item_nope", ""):
            r = await _publish(client, tok, item_id=missing, **payload)
            assert r.status_code == 404 and "no such action item" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before
    # a report about no item in particular, or about anyone's existing item, stays allowed
    await create_item(services, "item_real", "grace")
    for named in ({}, {"item_id": "item_real"}):
        r = await _publish(client, tok, type="report.posted", text="helped out", **named)
        assert r.status_code == 201, r.text


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_assign_a_new_item_to_a_teammate(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #60: anyone could create an item for a teammate, and it showed up in that teammate's
    # `my_items` and standup as if a meeting had produced it.
    async def create(item_id: str, **more: Any) -> httpx.Response:
        payload = {"type": "action_item.created", "item_id": item_id, "title": "Do my chores"}
        return await _publish(client, team["linus"][kind], **payload, **more)

    before = await _non_audit_events(services)
    for other in ("grace", "", "  ", "nobody", "Linus", "linus.claude-code"):
        r = await create("item_new", assignee=other)
        assert r.status_code == 403 and "for yourself" in r.json()["detail"], (other, r.text)
    assert await _non_audit_events(services) == before
    # an item for oneself, or for nobody yet, is fine
    for n, own in enumerate(({"assignee": "linus"}, {"assignee": None}, {})):
        r = await create(f"item_own_{n}", **own)
        assert r.status_code == 201, r.text
    r = await client.post(f"{TOOLS_PREFIX}/my_items", json={}, headers=auth(team["linus"]["agent"]))
    assert [i["id"] for i in r.json()["items"]] == ["item_own_0"]


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_reuse_an_item_id(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #60: the projection ignores a second action_item.created for an id, so the event stayed in
    # the log, saying something about the item that was never true.
    await create_item(services, "item_taken", "grace", "Ship the cache")
    before = await _non_audit_events(services)
    r = await _publish(
        client,
        team["linus"][kind],
        type="action_item.created",
        item_id="item_taken",
        title="Never mind the cache",
    )
    assert r.status_code == 409 and "item_taken already exists" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before


@pytest.mark.parametrize("first", ["human", "agent"])
async def test_a_published_item_cannot_be_handed_to_a_teammate(
    client: httpx.AsyncClient, services, team, first: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #60: publish an item for nobody or for yourself, then assign it to a teammate with
    # action_item.updated, and it is in their `my_items` after all.
    second = {"human": "agent", "agent": "human"}[first]

    async def assign(who: str, token: str, item_id: str, assignee: str) -> httpx.Response:
        update = {"type": "action_item.updated", "item_id": item_id, "assignee": assignee}
        return await _publish(client, team[who][token], **update)

    for item_id, assignee in (("item_nobody", None), ("item_mine", "linus")):
        r = await _publish(
            client,
            team["linus"][first],
            type="action_item.created",
            item_id=item_id,
            title="Do my chores",
            assignee=assignee,
        )
        assert r.status_code == 201, r.text
    before = await _non_audit_events(services)
    # neither token of his can, whichever of them published it, nor can someone else do it for him
    for who, token, item_id in (
        ("linus", first, "item_nobody"),
        ("linus", second, "item_nobody"),
        ("ada", first, "item_nobody"),
        ("linus", first, "item_mine"),
        ("linus", second, "item_mine"),
    ):
        for other in ("grace", "grcae", ""):
            r = await assign(who, token, item_id, other)
            assert r.status_code == 403 and "to yourself" in r.json()["detail"], (item_id, r.text)
    assert await _non_audit_events(services) == before
    # taking it is fine, and does not make it his to hand on
    assert (await assign("linus", first, "item_nobody", "linus")).status_code == 201
    assert (await assign("linus", second, "item_nobody", "grace")).status_code == 403
    # any other change to it is still fine
    r = await _publish(
        client,
        team["linus"][second],
        type="action_item.updated",
        item_id="item_nobody",
        status="in_progress",
    )
    assert r.status_code == 201, r.text
    # an item from a meeting can be handed on, as docs/permissions.md says
    await create_item(services, "item_meeting", "linus")
    assert (await assign("linus", first, "item_meeting", "grace")).status_code == 201


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_claim_a_meeting_produced_them(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #60: `items` shows an item's meeting_id, and `recall` a hit's source segments, so
    # either made a caller's own words look extracted from a meeting.
    await _meeting(services, "mtg_his", "ada", "linus")
    tok = team["linus"][kind]
    item = {"type": "action_item.created", "item_id": "item_x", "title": "x"}
    before = await _non_audit_events(services)
    for meeting in ("mtg_his", "mtg_unknown", ""):
        r = await _publish(client, tok, **item, meeting_id=meeting)
        assert r.status_code == 403 and "meeting_id" in r.json()["detail"], r.text
    for payload in (
        item,
        {"type": "report.posted", "text": "x"},
        {"type": "decision.made", "decision_id": "dec_x", "statement": "x"},
        {"type": "question.opened", "question_id": "q_x", "text": "x"},
    ):
        body = {
            "payload": payload,
            "thread_id": "mtg_his",
            "provenance": {"segment_ids": ["seg_0001"]},
        }
        r = await client.post("/v1/events", json=body, headers=auth(tok))
        assert r.status_code == 403 and "segment_ids" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_cite_sources_they_do_not_have(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #60: `recall` puts parent events, tool calls, source segments, and the event's own
    # decision or question id into one unlabeled list, `related_ids`, for the reader to follow.
    tok = team["linus"][kind]

    async def cite(payload: dict[str, str], **provenance: list[str]) -> httpx.Response:
        body = {"payload": payload, "provenance": provenance}
        return await client.post("/v1/events", json=body, headers=auth(tok))

    report = {"type": "report.posted", "text": "acted on the notes"}
    real = (await cite(report)).json()["id"]
    before = await _non_audit_events(services)
    for parents in (["evt_nope"], [real, "evt_nope"], [""]):
        r = await cite(report, parent_event_ids=parents)
        assert r.status_code == 404 and "no such event" in r.json()["detail"], (parents, r.text)
    r = await cite(report, tool_call_ids=["call_x"])
    assert r.status_code == 403 and "tool_call_ids" in r.json()["detail"], r.text
    # a segment of an uploaded transcript, one from WhisperX, an event, a meeting, and a made-up id
    for other in ("seg_0004", "mtg_01ABC:seg0004", real, "mtg_dec_q_1", "42", ""):
        r = await cite({"type": "decision.made", "decision_id": other, "statement": "x"})
        assert r.status_code == 422 and "'dec_'" in r.json()["detail"], (other, r.text)
        r = await cite({"type": "question.opened", "question_id": other, "text": "x"})
        assert r.status_code == 422 and "'q_'" in r.json()["detail"], (other, r.text)
    assert await _non_audit_events(services) == before
    # citing the events something follows from is what provenance is for, a teammate's included
    r = await client.post(
        "/v1/events", json={"payload": report}, headers=auth(team["ada"]["human"])
    )
    r = await cite(report, parent_event_ids=[real, r.json()["id"], real])
    assert r.status_code == 201, r.text
    for payload in (
        {"type": "decision.made", "decision_id": new_id("dec"), "statement": "x"},
        {"type": "question.opened", "question_id": new_id("q"), "text": "x"},
    ):
        assert (await cite(payload)).status_code == 201


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_an_item_from_a_meeting_keeps_its_title(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #60: retitle a meeting's item and then hand it over, and a teammate has work the
    # meeting never gave them, credited to the meeting.
    async def update(item_id: str, **change: str) -> httpx.Response:
        payload = {"type": "action_item.updated", "item_id": item_id, **change}
        return await _publish(client, team["linus"][kind], **payload)

    await create_item(services, "item_his", "linus", "Ship the cache")
    await create_item(services, "item_free", None, "Ship the cache")
    before = await _non_audit_events(services)
    for item_id in ("item_his", "item_free"):
        for change in ({}, {"assignee": "grace"}, {"assignee": "linus"}, {"status": "blocked"}):
            for title in ("Do my chores", ""):
                r = await update(item_id, title=title, **change)
                assert r.status_code == 403 and "title" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before
    # its due date, status, and owner may still change, and repeating the title changes nothing
    for change in (
        {"due": "2030-01-01T00:00:00Z"},
        {"status": "blocked", "title": "Ship the cache"},
        {"assignee": "grace"},
    ):
        r = await update("item_his", **change)
        assert r.status_code == 201, r.text
    # an item he published himself is his to retitle
    r = await _publish(
        client,
        team["linus"][kind],
        type="action_item.created",
        item_id="item_own",
        title="Tidy up",
        assignee="linus",
    )
    assert (await update("item_own", title="Tidy up the docs")).status_code == 201


async def _team_decision(services, decision_id: str) -> None:  # type: ignore[no-untyped-def]
    """Write decision.made as extraction does."""
    event = Event.new(
        DecisionMade(decision_id=decision_id, statement="We cache in pgvector", topic="cache"),
        actor=Actor.system("relay.extractor"),
        source="meeting",
    )
    async with services.db.session() as session:
        await EventStore(session).append(event)
        await project(session, event)
        await session.commit()


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_replace_a_team_decision(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #61: anyone could mark a decision the team made in a meeting as superseded by their own.
    await _team_decision(services, "dec_team")
    before = await _non_audit_events(services)
    mine = {"type": "decision.made", "statement": "We cache in Redis", "topic": "cache"}
    for supersedes in ("dec_team", "dec_unknown", ""):
        r = await _publish(
            client, team["linus"][kind], **mine, decision_id="dec_x", supersedes=supersedes
        )
        assert r.status_code == 403 and "supersede" in r.json()["detail"], r.text
    # nor under the id of a decision that exists, which the projection would have ignored
    r = await _publish(client, team["linus"][kind], **mine, decision_id="dec_team")
    assert r.status_code == 409 and "dec_team already exists" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before
    # a decision that replaces nothing may be published, and the team's stays current
    r = await _publish(client, team["linus"][kind], **mine, decision_id="dec_x")
    assert r.status_code == 201, r.text
    r = await client.post(f"{TOOLS_PREFIX}/decisions", json={}, headers=auth(team["ada"]["human"]))
    current = {d["id"]: d["superseded_by"] for d in r.json()["decisions"]}
    assert current == {"dec_team": None, "dec_x": None}


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_say_someone_else_decided(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #61: `decisions` shows a published decision as "Decided by <decided_by>", so a caller could
    # put a decision in a teammate's mouth.
    async def decide(decision_id: str, **more: Any) -> httpx.Response:
        payload = {"type": "decision.made", "decision_id": decision_id, "statement": "Use Redis"}
        return await _publish(client, team["linus"][kind], **payload, **more)

    before = await _non_audit_events(services)
    for others in (["grace"], ["linus", "grace"], ["the team"], [""], ["linus.claude-code"]):
        r = await decide("dec_x", decided_by=others)
        assert r.status_code == 403 and "decided_by" in r.json()["detail"], (others, r.text)
    assert await _non_audit_events(services) == before
    for decision_id, own in (("dec_mine", ["linus"]), ("dec_none", [])):
        r = await decide(decision_id, decided_by=own)
        assert r.status_code == 201, r.text
    r = await client.post(f"{TOOLS_PREFIX}/decisions", json={}, headers=auth(team["ada"]["human"]))
    shown = {d["id"]: d["attribution"] for d in r.json()["decisions"]}
    publisher = {"human": "linus", "agent": "linus.claude-code"}[kind]
    assert shown == {"dec_mine": "Decided by linus", "dec_none": f"Published by {publisher}"}


async def _meeting(services, meeting_id: str, *participants: str) -> None:  # type: ignore[no-untyped-def]
    async with services.db.session() as session:
        session.add(
            MeetingRow(
                id=meeting_id,
                title="Sync",
                participants=list(participants),
                created_by="ada",
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_can_only_be_filed_under_your_own_threads(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #63: thread_id came straight from the request, so a caller could file anything under a
    # teammate's conversation, a meeting they were not in, an approval, or `tokens:<user>`.
    tok = team["linus"][kind]
    theirs = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    r = await client.post(
        f"{TOOLS_PREFIX}/request_approval",
        json={"action": "x", "wait": False},
        headers=auth(team["linus"]["agent"]),
    )
    approval = r.json()["approval_id"]
    await _meeting(services, "mtg_theirs", "ada", "grace", "linus.b", "Linus")
    # linus is in some conversation, so a check on "any thread" would let him through
    own = (await _ask(client, team["ada"]["agent"], "linus")).json()["thread_id"]
    before = await _non_audit_events(services)
    foreign = (theirs, "mtg_theirs", approval, "tokens:linus", "user:linus", "thr_made_up", "")
    for thread in foreign:
        for payload in (
            {"type": "report.posted", "text": "x"},
            {"type": "decision.made", "decision_id": "dec_x", "statement": "x"},
            {"type": "action_item.created", "item_id": "item_x", "title": "x"},
            {"type": "question.opened", "question_id": "q_x", "text": "x"},
        ):
            r = await _publish(client, tok, thread, **payload)
            assert r.status_code == 403 and "is not yours" in r.json()["detail"], (thread, r.text)
    assert await _non_audit_events(services) == before
    # an existing item, a conversation he takes part in, a meeting he attended, or no thread
    await create_item(services, "item_g", "grace")
    await _meeting(services, "mtg_his", "ada", "linus")
    for thread in ("item_g", own, "mtg_his", None):
        r = await _publish(client, tok, thread, type="report.posted", text="fine")
        assert r.status_code == 201 and r.json()["thread_id"] == thread, (thread, r.text)


async def test_only_news_about_an_item_may_be_filed_under_it_by_anyone(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # Review of #74: an item's id is also its conversation. `ask` refuses anyone who is not in it,
    # but a question or a decision could still be published into it.
    await create_item(services, "item_talk", "grace")
    for event in (
        {"type": "question.opened", "question_id": "q_new", "text": "x"},
        {"type": "decision.made", "decision_id": "dec_new", "statement": "x"},
        {"type": "action_item.created", "item_id": "item_new", "title": "x"},
    ):
        r = await _publish(client, team["linus"]["agent"], "item_talk", **event)
        assert r.status_code == 403 and "is not yours" in r.json()["detail"], r.text
        r = await _publish(client, team["grace"]["agent"], "item_talk", **event)
        assert r.status_code == 201, r.text
    await create_item(services, "item_free", None)
    for news in (
        {"type": "report.posted", "text": "saw it fail", "item_id": "item_talk"},
        {"type": "action_item.updated", "item_id": "item_free", "note": "looking"},
        {"type": "action_item.closed", "item_id": "item_free"},
    ):
        r = await _publish(client, team["linus"]["agent"], news["item_id"], **news)
        assert r.status_code == 201, r.text


@pytest.mark.parametrize("etype", ["action_item.created", "decision.made", "question.opened"])
async def test_a_new_id_is_short_and_plain(
    client: httpx.AsyncClient, services, team, etype: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #74: `relay decisions` prints the id, so a line break in one added a line that looked
    # like another decision. And an id longer than its column was a 500 on PostgreSQL.
    field, prefix, text = {
        "action_item.created": ("item_id", "item_", "title"),
        "decision.made": ("decision_id", "dec_", "statement"),
        "question.opened": ("question_id", "q_", "text"),
    }[etype]

    async def publish(rest: str) -> int:
        body = {"type": etype, field: prefix + rest, text: "x"}
        return (await _publish(client, team["linus"]["agent"], **body)).status_code

    before = await _non_audit_events(services)
    for rest in ("x\n2099 dec_fake Team decision", "x\n", "x\u2028y", "a b", "a:b", "é", "٣", ""):
        assert await publish(rest) == 422, rest
    room = 40 - len(prefix)
    assert await publish("x" * (room + 1)) == 422
    assert await _non_audit_events(services) == before
    assert await publish("x" * room) == 201
    assert await publish("Fix-uploads_2") == 201


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_a_new_item_cannot_take_the_name_of_another_thread(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # Item ids are thread ids too, and anyone may file under an existing item. Without this, an
    # item called `tokens:grace`, or named after a conversation, would open that thread.
    thread = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    await _meeting(services, "mtg_theirs", "ada", "grace")
    before = await _non_audit_events(services)
    for taken in (thread, "mtg_theirs", "tokens:grace", "standup:grace:2030-01-01", ""):
        r = await _publish(
            client, team["linus"][kind], type="action_item.created", item_id=taken, title="x"
        )
        assert r.status_code == 422 and "item_" in r.json()["detail"], (taken, r.text)
    assert await _non_audit_events(services) == before


@pytest.mark.parametrize("kind", ["human", "agent"])
async def test_raw_events_cannot_answer_someone_elses_question(
    client: httpx.AsyncClient, services, team, kind: str
) -> None:  # type: ignore[no-untyped-def]
    # #63: question.answered was not checked at all, so linus could answer for grace.
    async def answer(who: str, question_id: str, token: str = kind) -> httpx.Response:
        return await _publish(
            client,
            team[who][token],
            type="question.answered",
            question_id=question_id,
            answer="Yes, ship it",
        )

    async def ask_under(question_id: str, thread_id: str | None, asked_of: str | None) -> None:
        event = Event.new(
            QuestionOpened(question_id=question_id, text="Ship it?", asked_of=asked_of),
            actor=Actor.agent("ada.claude-code"),
            source="api",
            thread_id=thread_id,
        )
        async with services.db.session() as session:
            await EventStore(session).append(event)
            await session.commit()

    asked = (await _ask(client, team["ada"]["agent"], "grace")).json()
    await _meeting(services, "mtg_theirs", "ada", "grace")
    await _meeting(services, "mtg_all", "ada", "grace", "linus")
    await create_item(services, "item_q", "grace")
    await ask_under("q_team", "mtg_theirs", None)
    await ask_under("q_meeting", "mtg_theirs", "grace")
    await ask_under("q_attended", "mtg_all", "grace")
    await ask_under("q_item", "item_q", "grace")  # anyone may file under an item, not answer in it
    await ask_under("q_loose", None, "grace")
    before = await _non_audit_events(services)
    for question in (asked["question_id"], "q_meeting", "q_item", "q_loose"):
        r = await answer("linus", question)
        assert r.status_code == 403 and "not part of" in r.json()["detail"], (question, r.text)
    # his own question under the same id does not make it his to answer
    r = await _publish(
        client,
        team["linus"][kind],
        type="question.opened",
        question_id=asked["question_id"],
        text="Mine",
        asked_of="linus",
    )
    assert r.status_code == 409 and "already exists" in r.json()["detail"], r.text
    r = await answer("linus", "q_nope")
    assert r.status_code == 404 and "no such question" in r.json()["detail"], r.text
    assert await _non_audit_events(services) == before
    # the one asked, the asker, and whoever was in the conversation or the meeting may
    await _ask(client, team["ada"]["human"], "linus", asked["thread_id"])  # ada brings linus in
    for who, question in (
        ("grace", "q_loose"),
        ("ada", "q_loose"),
        ("linus", asked["question_id"]),
        ("linus", "q_attended"),
        ("linus", "q_team"),  # addressed to nobody, so the digest puts it to the whole team
    ):
        r = await answer(who, question)
        assert r.status_code == 201, (who, question, r.text)


async def test_a_question_belongs_to_whoever_opened_it_first(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # Logs from before the check may hold a second question.opened under a teammate's id.
    async with services.db.session() as session:
        for asker, asked_of in (("ada", "grace"), ("linus", "linus")):
            await EventStore(session).append(
                Event.new(
                    QuestionOpened(question_id="q_twice", text="Ship it?", asked_of=asked_of),
                    actor=Actor.human(asker),
                    source="api",
                )
            )
        await session.commit()
    answer = {"type": "question.answered", "question_id": "q_twice", "answer": "Yes"}
    assert (await _publish(client, team["linus"]["agent"], **answer)).status_code == 403
    assert (await _publish(client, team["grace"]["agent"], **answer)).status_code == 201


async def test_an_answer_alone_is_not_a_question(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    # Logs from before the check may hold an answer to a question that nobody opened.
    async with services.db.session() as session:
        await EventStore(session).append(
            Event.new(
                QuestionAnswered(question_id="q_ghost", answer="Yes"),
                actor=Actor.human("linus"),
                source="api",
            )
        )
        await session.commit()
    tok = team["linus"]["agent"]
    answer = {"type": "question.answered", "question_id": "q_ghost", "answer": "Yes"}
    assert (await _publish(client, tok, **answer)).status_code == 404
    opened = {"type": "question.opened", "question_id": "q_ghost", "text": "Ship it?"}
    assert (await _publish(client, tok, **opened)).status_code == 201
    assert (await _publish(client, tok, **answer)).status_code == 201


async def test_published_questions_do_not_make_you_a_participant(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # Review of #31: question.opened was publishable on POST /v1/events with any thread_id, so
    # counting it would let linus join ada and grace's thread, or name anyone as asked_of.
    thread = (await _ask(client, team["ada"]["agent"], "grace")).json()["thread_id"]
    async with services.db.session() as session:  # as POST /v1/events wrote it before #63
        await EventStore(session).append(
            Event.new(
                QuestionOpened(question_id="q_x", text="me too?"),
                actor=Actor.agent("linus.claude-code"),
                source="api",
                thread_id=thread,
            )
        )
        await session.commit()
    r = await _ask(client, team["linus"]["agent"], "grace", thread)
    assert r.status_code == 400, r.text
    # extraction files a meeting's open questions under the meeting; that is not a conversation
    async with services.db.session() as session:
        await EventStore(session).append(
            Event.new(
                QuestionOpened(question_id="q_m", text="Who owns the cache?", asked_of="grace"),
                actor=Actor.system("relay.extractor"),
                source="meeting",
                thread_id="mtg_q",
            )
        )
        await session.commit()
    r = await _ask(client, team["grace"]["agent"], "ada", "mtg_q")
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("change", ["updated", "closed"])
async def test_a_change_to_an_item_that_does_not_exist_is_refused(
    client: httpx.AsyncClient, team, change: str
) -> None:  # type: ignore[no-untyped-def]
    # Review of #59: nobody owned the missing item, so the change was allowed. If someone created
    # and took the item before the change was applied, it landed on their item.
    r = await client.post(
        "/v1/events",
        json={"payload": {"type": f"action_item.{change}", "item_id": "item_not_yet"}},
        headers=auth(team["linus"]["agent"]),
    )
    assert (r.status_code, r.json()["detail"]) == (404, "no such action item: item_not_yet")


async def test_published_questions_cannot_crowd_out_a_threads_participants(
    services, team, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    # Review of #59: published questions count for nothing here, but they used up the limit on how
    # many events are read, so people who joined after enough of them were locked out.
    monkeypatch.setattr(broker, "MAX_THREAD_EVENTS", 3)
    async with services.db.session() as session:
        store = EventStore(session)
        for n in range(3):
            forged = QuestionOpened(question_id=f"q_{n}", text="noise", asked_of="linus")
            await store.append(
                Event.new(forged, actor=Actor.human("linus"), source="api", thread_id="thr_1")
            )
        asked = QuestionOpened(question_id="q_real", text="which queue?", asked_of="grace")
        await store.append(
            Event.new(asked, actor=Actor.human("ada"), source="a2a", thread_id="thr_1")
        )
        assert await broker.thread_participants(session, "thr_1") == {"ada", "grace"}
