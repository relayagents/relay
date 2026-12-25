from __future__ import annotations

from typing import Any

import httpx
import pytest
import structlog.testing

from relayagents.api.routes.users import AddUserIn, create_user_with_tokens
from relayagents.core.events import Actor
from relayagents.tools.rest import TOOLS_PREFIX
from tests.conftest import auth


async def test_agents_register_themselves_not_add_user(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    # The fixture registered one agent per user, as `relay setup-agent` does.
    r = await client.get("/a2a/agents/grace.claude-code/.well-known/agent-card.json")
    assert r.status_code == 200
    card = r.json()
    assert card["name"] == "grace.claude-code"
    assert card["supportedInterfaces"][0]["url"].endswith("/a2a/agents/grace.claude-code")
    listed = (await client.get("/a2a/agents", headers=auth(team["ada"]["human"]))).json()
    assert {a["agent_id"] for a in listed} == {
        "ada.claude-code",
        "grace.claude-code",
        "linus.claude-code",
    }
    # add-user mints the human token only (ADR-0011): no agent token, no AgentCard.
    r = await client.post(
        "/v1/users", json={"id": "mallory", "display_name": "M"}, headers=auth(team["ada"]["human"])
    )
    assert r.status_code == 201, r.text
    assert set(r.json()) == {"user", "human_token", "relay_url"}
    listed = (await client.get("/a2a/agents", headers=auth(team["ada"]["human"]))).json()
    assert not any(a["agent_id"].startswith("mallory.") for a in listed)


async def test_ask_flows_through_the_broker(client: httpx.AsyncClient, team, services) -> None:  # type: ignore[no-untyped-def]
    ada_agent, grace_agent = team["ada"]["agent"], team["grace"]["agent"]
    # ada's agent asks grace's agent
    r = await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "@grace", "question": "Is the cache table merged?"},
        headers=auth(ada_agent),
    )
    assert r.status_code == 200, r.text
    ask = r.json()
    assert ask["to_agent"] == "grace.claude-code" and ask["state"] == "submitted"
    # grace's human was told (principle 7)
    # told as a person: the agent having it too does not mean the agent will act on it (ADR-0011)
    assert any(
        d["user_id"] == "grace"
        and "asked you" in d["text"]
        and "`grace.claude-code` also has it" in d["text"]
        for d in services.chat.dms
    )
    # grace's agent long-polls its inbox
    inbox = (await client.get("/a2a/inbox", params={"wait": 0}, headers=auth(grace_agent))).json()
    assert [t["id"] for t in inbox] == [ask["task_id"]]
    assert inbox[0]["history"][0]["parts"][0]["text"] == "Is the cache table merged?"
    # a human token cannot read an agent inbox
    assert (await client.get("/a2a/inbox", headers=auth(team["grace"]["human"]))).status_code == 403
    # grace's agent answers
    r = await client.post(
        f"/a2a/tasks/{ask['task_id']}",
        json={
            "state": "completed",
            "message": {"role": "agent", "parts": [{"text": "Merged this morning."}]},
        },
        headers=auth(grace_agent),
    )
    assert r.status_code == 200 and r.json()["status"]["state"] == "completed"
    # ada's human was told of the outcome
    assert any(
        d["user_id"] == "ada" and "Merged this morning" in d["text"] for d in services.chat.dms
    )
    # everything is events, threaded
    evs = (
        await client.get("/v1/events", params={"thread": ask["thread_id"]}, headers=auth(ada_agent))
    ).json()
    assert [e["type"] for e in evs] == ["agent.message", "question.opened", "agent.message"]
    assert evs[-1]["payload"]["state"] == "completed"


async def test_jsonrpc_message_send(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "message": {"role": "user", "parts": [{"text": "hello from a generic A2A client"}]}
        },
    }
    r = await client.post(
        "/a2a/agents/linus.claude-code", json=body, headers=auth(team["ada"]["agent"])
    )
    assert r.status_code == 200
    task = r.json()["result"]
    assert task["status"]["state"] == "submitted" and task["metadata"]["to"] == "linus.claude-code"
    got = await client.post(
        "/a2a/agents/linus.claude-code",
        json={"jsonrpc": "2.0", "id": 2, "method": "tasks/get", "params": {"id": task["id"]}},
        headers=auth(team["ada"]["agent"]),
    )
    assert got.json()["result"]["id"] == task["id"]
    bad = await client.post(
        "/a2a/agents/nobody.claude-code", json=body, headers=auth(team["ada"]["agent"])
    )
    assert "unknown agent" in bad.json()["error"]["message"]


async def test_ask_unknown_user_is_a_clean_error(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    r = await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "nobody", "question": "?"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 400 and "unknown user" in r.json()["detail"]


async def test_ask_without_an_agent_reaches_the_human(
    client: httpx.AsyncClient, team, services
) -> None:  # type: ignore[no-untyped-def]
    await create_user_with_tokens(
        services,
        AddUserIn(id="nora", display_name="Nora", slack_user_id="UNORA"),
        issued_by=Actor.system("relay.test"),
    )
    r = await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "nora", "question": "Which GPU partition?"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["to_agent"] is None and body["task_id"] is None
    assert body["state"] == "human_only" and body["notified"] is True
    dm = services.chat.dms[-1]
    assert dm["user_id"] == "nora" and "asked you" in dm["text"] and "GPU partition" in dm["text"]
    assert "Reply to `ada` directly" in dm["text"]  # Relay does not collect the answer
    evs = (
        await client.get(
            "/v1/events", params={"thread": body["thread_id"]}, headers=auth(team["ada"]["human"])
        )
    ).json()
    assert [e["type"] for e in evs] == ["question.opened"]


async def test_ask_records_the_question_even_when_the_dm_fails(  # type: ignore[no-untyped-def]
    client: httpx.AsyncClient, team, services, monkeypatch
) -> None:
    async def boom(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise LookupError("user has no slack_user_id")

    monkeypatch.setattr(services.chat, "dm", boom)
    with structlog.testing.capture_logs() as logs:
        r = await client.post(
            f"{TOOLS_PREFIX}/ask",
            json={"user": "grace", "question": "Still on it?"},
            headers=auth(team["ada"]["agent"]),
        )
    assert r.status_code == 200, r.text
    (failed,) = [e for e in logs if e["event"] == "ask.dm_failed"]
    assert failed["error_type"] == "LookupError"
    assert "slack_user_id" not in str(failed)  # an SDK error can echo the request payload
    assert r.json()["notified"] is False  # the caller learns nobody was told in Slack
    evs = (
        await client.get(
            "/v1/events",
            params={"thread": r.json()["thread_id"]},
            headers=auth(team["ada"]["human"]),
        )
    ).json()
    assert "question.opened" in [e["type"] for e in evs]


async def test_auth_required_is_refused_cleanly(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    # A2A's TaskState includes auth_required, but agent.message has no such state, so the update
    # used to fail validating its own event. Relay asks for access through approvals instead.
    ask = (
        await client.post(
            f"{TOOLS_PREFIX}/ask",
            json={"user": "grace", "question": "can you deploy?"},
            headers=auth(team["ada"]["agent"]),
        )
    ).json()
    r = await client.post(
        f"/a2a/tasks/{ask['task_id']}",
        json={"state": "auth_required", "message": {"role": "agent", "parts": [{"text": "?"}]}},
        headers=auth(team["grace"]["agent"]),
    )
    assert r.status_code == 400 and "request_approval" in r.json()["detail"], r.text


async def _task(client: httpx.AsyncClient, team, sender: str = "ada", to: str = "grace") -> str:  # type: ignore[no-untyped-def]
    """A task from one agent to another, by message/send."""
    send = {"method": "message/send", "params": {"message": {"parts": [{"text": "deploy?"}]}}}
    r = await client.post(
        f"/a2a/agents/{to}.claude-code", json=send, headers=auth(team[sender]["agent"])
    )
    return r.json()["result"]["id"]


async def _update(client: httpx.AsyncClient, tok: str, task_id: str, **body: Any) -> httpx.Response:
    return await client.post(f"/a2a/tasks/{task_id}", json=body, headers=auth(tok))


SAID = {"message": {"role": "agent", "parts": [{"text": "All done!"}]}}
MADE = {"artifacts": [{"name": "report", "parts": [{"text": "All done!"}]}]}


async def test_the_sender_can_only_cancel_a_task(client: httpx.AsyncClient, services, team) -> None:  # type: ignore[no-untyped-def]
    # #64: the agent that sent a task could also complete or fail it, and put words in the
    # recipient's mouth: the update is an "agent" message, and is DMed as the outcome.
    task_id = await _task(client, team)

    async def seen() -> tuple[dict, int, int]:
        me = auth(team["ada"]["agent"])
        task = (await client.get(f"/a2a/tasks/{task_id}", headers=me)).json()
        events = (await client.get("/v1/events", params={"limit": 1000}, headers=me)).json()
        return task, len(events), len(services.chat.dms)

    before = await seen()
    for body in (
        *({"state": s} for s in ("submitted", "working", "input_required", "completed", "failed")),
        {"state": "rejected"},
        {"state": "completed", **SAID},
        {"state": "canceled", **SAID},
        {"state": "canceled", **MADE},
    ):
        r = await _update(client, team["ada"]["agent"], task_id, **body)
        assert r.status_code == 400 and "only cancel" in r.json()["detail"], (body, r.text)
    # an agent on neither side cannot even cancel it
    r = await _update(client, team["linus"]["agent"], task_id, state="canceled")
    assert r.status_code == 400 and "does not belong" in r.json()["detail"], r.text
    assert await seen() == before
    r = await _update(client, team["ada"]["agent"], task_id, state="canceled")
    assert r.status_code == 200 and r.json()["status"]["state"] == "canceled", r.text


async def test_the_recipient_works_the_task(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    task_id = await _task(client, team)
    for body in (
        {"state": "working"},
        {"state": "input_required", **SAID},
        {"state": "working", **MADE},
        {"state": "completed", **SAID, **MADE},
    ):
        r = await _update(client, team["grace"]["agent"], task_id, **body)
        assert r.status_code == 200 and r.json()["status"]["state"] == body["state"], r.text
    assert len(r.json()["artifacts"]) == 2 and len(r.json()["history"]) == 3
    # it may also turn a task down, or drop it
    for state in ("rejected", "canceled", "failed"):
        r = await _update(client, team["grace"]["agent"], await _task(client, team), state=state)
        assert r.status_code == 200, r.text
    # an agent that sends itself a task is its recipient
    own = await _task(client, team, "ada", "ada")
    r = await _update(client, team["ada"]["agent"], own, state="completed", **SAID)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("final", ["completed", "failed", "rejected", "canceled"])
async def test_a_finished_task_stays_finished(client: httpx.AsyncClient, team, final: str) -> None:  # type: ignore[no-untyped-def]
    # #64: a task that was over could be moved again by either side.
    ada, grace = team["ada"]["agent"], team["grace"]["agent"]
    task_id = await _task(client, team)
    who = ada if final == "canceled" else grace
    assert (await _update(client, who, task_id, state=final)).status_code == 200
    for tok, state in ((grace, "working"), (grace, "completed"), (ada, "canceled")):
        r = await _update(client, tok, task_id, state=state)
        assert r.status_code == 400 and f"already {final}" in r.json()["detail"], r.text
    # the sender reopens it by saying something more, as before
    more = {"message": {"taskId": task_id, "parts": [{"text": "one more thing"}]}}
    r = await client.post(
        "/a2a/agents/grace.claude-code",
        json={"method": "message/send", "params": more},
        headers=auth(ada),
    )
    assert r.json()["result"]["status"]["state"] == "submitted", r.text
    assert (await _update(client, grace, task_id, state="working")).status_code == 200


def test_ask_render_says_when_nobody_was_told() -> None:
    from relayagents.tools.registry import TOOLS
    from relayagents.tools.schemas import AskOutput

    (spec,) = [t for t in TOOLS if t.name == "ask"]
    render = spec.render
    assert render is not None
    out = AskOutput(thread_id="thr_1", question_id="q_1", state="human_only", notified=False)
    assert "not delivered" in render(out) and "told the person" not in render(out)
    out = AskOutput(thread_id="thr_1", question_id="q_1", state="human_only", notified=True)
    assert "told the person in Slack" in render(out)


async def test_the_most_recently_seen_agent_gets_the_task(client: httpx.AsyncClient, team) -> None:  # type: ignore[no-untyped-def]
    # grace adds a second agent; it is the newest, so it is the one asks go to
    r = await client.post(
        "/v1/tokens",
        json={"actor_kind": "agent", "harness": "codex", "label": "agent:codex"},
        headers=auth(team["grace"]["human"]),
    )
    codex = auth(r.json()["token"])
    r = await client.post(
        "/a2a/agents", json={"harness": "codex", "card": {"name": "grace.codex"}}, headers=codex
    )
    assert r.status_code in (200, 201), r.text
    r = await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "grace", "question": "Which branch?"},
        headers=auth(team["ada"]["agent"]),
    )
    assert r.json()["to_agent"] == "grace.codex"
