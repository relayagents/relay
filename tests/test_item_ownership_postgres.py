"""What a caller may publish, under concurrency. SQLite has no row locks, so this needs PostgreSQL."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from relayagents.api.a2a_broker.broker import update_task
from relayagents.api.a2a_broker.types import Message, Part
from relayagents.api.routes.events import _authorize
from relayagents.core.config import Settings
from relayagents.core.db import Database
from relayagents.core.events import (
    ActionItemCreated,
    ActionItemUpdated,
    Actor,
    DecisionMade,
    Event,
    Payload,
    QuestionOpened,
)
from relayagents.core.models import A2ATaskRow, ActionItemRow
from relayagents.core.projections import apply, rebuild
from relayagents.core.store import EventStore
from relayagents.tools.rest import TOOLS_PREFIX
from tests.conftest import auth, create_item

PG_URL = os.environ.get("RELAY_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="RELAY_TEST_POSTGRES_URL not set")


@pytest.fixture
async def settings(settings: Settings) -> AsyncIterator[Settings]:
    """The usual fixtures, on a new PostgreSQL database that is dropped afterwards."""
    name = f"relay_test_{uuid4().hex}"
    url = make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    admin = create_async_engine(PG_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {name}"))
        db = Database(url)
        async with db.engine.begin() as own:
            await own.execute(text("CREATE EXTENSION vector"))
        await db.dispose()
        yield settings.model_copy(update={"database_url": url})
        await conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    await admin.dispose()


async def _blocked(session: AsyncSession) -> None:
    """Return once another connection to this database is waiting for a lock."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    async with asyncio.timeout(10):
        while not await session.scalar(waiting):
            await session.rollback()  # pg_stat_activity is cached for the length of a transaction
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("path", ["report", "events"])
async def test_a_closure_that_races_a_reassignment_is_refused(
    client: httpx.AsyncClient, services, team, path: str
) -> None:  # type: ignore[no-untyped-def]
    # Grace hands the item to Linus while her agent closes it. The closure used to pass its check
    # on the old assignee, wait for the reassignment to commit, and then close Linus's item.
    await create_item(services, "item_race", "grace")
    url, body = {
        "report": (
            f"{TOOLS_PREFIX}/report",
            {"text": "done", "item_id": "item_race", "close_item": True},
        ),
        "events": (
            "/v1/events",
            {"payload": {"type": "action_item.closed", "item_id": "item_race"}},
        ),
    }[path]
    async with services.db.session() as handoff, services.db.session() as watch:
        await apply(
            handoff,
            Event.new(
                ActionItemUpdated(item_id="item_race", assignee="linus"),
                actor=Actor.human("grace"),
                source="api",
            ),
        )
        close = asyncio.create_task(
            client.post(url, json=body, headers=auth(team["grace"]["agent"]))
        )
        await _blocked(watch)
        await handoff.commit()
        r = await close
    assert r.status_code in (400, 403) and "assigned to linus" in r.json()["detail"], r.text
    async with services.db.session() as session:
        item = await session.get(ActionItemRow, "item_race")
        assert item is not None and (item.assignee, item.status) == ("linus", "open")


async def test_two_callers_cannot_both_create_one_item_id(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # The check for a taken id cannot see a creation that has not committed yet. The projection's
    # primary key can, and the event must not stay in the log when it does.
    payload = {"type": "action_item.created", "item_id": "item_new", "title": "Mine"}
    async with services.db.session() as first, services.db.session() as watch:
        await apply(
            first,
            Event.new(
                ActionItemCreated(item_id="item_new", title="Ship the cache", assignee="grace"),
                actor=Actor.system("relay.extractor"),
                source="meeting",
            ),
        )
        second = asyncio.create_task(
            client.post(
                "/v1/events", json={"payload": payload}, headers=auth(team["linus"]["agent"])
            )
        )
        await _blocked(watch)
        await first.commit()
        r = await second
    assert r.status_code == 409, r.text
    async with services.db.session() as session:
        assert await EventStore(session).query(types=["action_item.created"]) == []
        item = await session.get(ActionItemRow, "item_new")
        assert item is not None and item.title == "Ship the cache"


async def test_questions_are_looked_up_in_the_event_payload(
    client: httpx.AsyncClient, team
) -> None:  # type: ignore[no-untyped-def]
    # The lookup reads a JSON field, which PostgreSQL and SQLite each do their own way.
    r = await client.post(
        f"{TOOLS_PREFIX}/ask",
        json={"user": "grace", "question": "Ship it?"},
        headers=auth(team["ada"]["agent"]),
    )
    question = r.json()["question_id"]
    for who, question_id, status in (
        ("linus", question, 403),
        ("grace", "q_nope", 404),
        ("grace", question, 201),
    ):
        payload = {"type": "question.answered", "question_id": question_id, "answer": "Yes"}
        r = await client.post(
            "/v1/events", json={"payload": payload}, headers=auth(team[who]["agent"])
        )
        assert r.status_code == status, r.text


async def test_a_task_that_is_canceled_meanwhile_cannot_be_completed(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # #64: a finished task stays finished, also when both sides update it at the same moment.
    send = {"method": "message/send", "params": {"message": {"parts": [{"text": "deploy?"}]}}}
    r = await client.post(
        "/a2a/agents/grace.claude-code", json=send, headers=auth(team["ada"]["agent"])
    )
    task_id = r.json()["result"]["id"]
    async with services.db.session() as cancel, services.db.session() as watch:
        await update_task(
            cancel,
            agent_actor=Actor.agent("ada.claude-code"),
            task_id=task_id,
            state="canceled",
            message=None,
        )
        complete = asyncio.create_task(
            client.post(
                f"/a2a/tasks/{task_id}",
                json={"state": "completed"},
                headers=auth(team["grace"]["agent"]),
            )
        )
        await _blocked(watch)
        await cancel.commit()
        r = await complete
    assert r.status_code == 400 and "already canceled" in r.json()["detail"], r.text


async def test_a_task_continued_while_its_recipient_finishes_it_is_open_again(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # Review of #74: the sender read the task before the recipient finished it. The new message
    # then replaced the recipient's in the history, on a task nobody could work any more.
    url, ada = "/a2a/agents/grace.claude-code", auth(team["ada"]["agent"])

    def send(text: str, **task: str) -> dict[str, object]:
        message = {"parts": [{"text": text}], **task}
        return {"method": "message/send", "params": {"message": message}}

    r = await client.post(url, json=send("deploy?"), headers=ada)
    task_id = r.json()["result"]["id"]
    async with services.db.session() as finish, services.db.session() as watch:
        await update_task(
            finish,
            agent_actor=Actor.agent("grace.claude-code"),
            task_id=task_id,
            state="completed",
            message=Message(role="agent", parts=[Part(text="deployed")]),
        )
        more = asyncio.create_task(
            client.post(url, json=send("and tag it?", taskId=task_id), headers=ada)
        )
        await _blocked(watch)
        await finish.commit()
        task = (await more).json()["result"]
    async with services.db.session() as session:
        stored = await session.get(A2ATaskRow, task_id)
        assert stored is not None and stored.state == "submitted"
    said = [part["text"] for message in task["history"] for part in message["parts"]]
    assert said == ["deploy?", "deployed", "and tag it?"]


@pytest.mark.parametrize(
    "payload",
    [
        ActionItemCreated(item_id="item_same", title="Split the queue"),
        DecisionMade(decision_id="dec_same", statement="One queue"),
        QuestionOpened(question_id="q_same", text="Which queue?"),
    ],
    ids=lambda payload: payload.type,
)
async def test_a_new_id_is_held_from_the_check_until_the_event_is_written(
    client: httpx.AsyncClient, services, team, payload: Payload
) -> None:  # type: ignore[no-untyped-def]
    # Review of #74: two requests could both find an id free, and then both write it to the log.
    event = Event.new(payload, actor=Actor.human("ada"), source="api")
    async with services.db.session() as first, services.db.session() as watch:
        await _authorize(first, event, "ada")
        second = asyncio.create_task(
            client.post(
                "/v1/events",
                json={"payload": payload.model_dump(mode="json")},
                headers=auth(team["linus"]["agent"]),
            )
        )
        await _blocked(watch)
        await EventStore(first).append(event)
        await apply(first, event)
        await first.commit()
        r = await second
    assert r.status_code == 409 and "already exists" in r.json()["detail"], r.text


async def test_a_replay_does_not_leave_items_unowned_meanwhile(
    client: httpx.AsyncClient, services, team
) -> None:  # type: ignore[no-untyped-def]
    # `relay replay` deletes and re-inserts every item in one transaction. A change that waited on
    # the deleted row found nothing, took the item for nobody's, and applied to the new row.
    await create_item(services, "item_replay", "grace")
    async with services.db.session() as replay, services.db.session() as watch:
        await rebuild(replay, EventStore(replay))
        payload = {"type": "action_item.updated", "item_id": "item_replay", "assignee": "linus"}
        take = asyncio.create_task(
            client.post(
                "/v1/events", json={"payload": payload}, headers=auth(team["linus"]["agent"])
            )
        )
        await _blocked(watch)
        await replay.commit()
        r = await take
    assert r.status_code == 403 and "assigned to grace" in r.json()["detail"], r.text


async def test_a_replay_and_an_extraction_do_not_block_each_other(services) -> None:  # type: ignore[no-untyped-def]
    # Review of #59: a replay locked the items and then waited for a decision that extraction had
    # just superseded, while extraction waited to add its next item. PostgreSQL ended one of them.
    def made(payload: DecisionMade | ActionItemCreated) -> Event:
        return Event.new(payload, actor=Actor.system("relay.extractor"), source="meeting")

    async def replay() -> None:
        async with services.db.session() as session:
            await rebuild(session, EventStore(session))
            await session.commit()

    async with services.db.session() as extraction, services.db.session() as watch:

        async def write(payload: DecisionMade | ActionItemCreated) -> None:
            event = made(payload)
            await EventStore(extraction).append(event)
            await apply(extraction, event)

        await write(DecisionMade(decision_id="dec_old", statement="Redis"))
        await extraction.commit()
        await write(DecisionMade(decision_id="dec_new", statement="arq", supersedes="dec_old"))
        replaying = asyncio.create_task(replay())
        await _blocked(watch)
        await write(ActionItemCreated(item_id="item_next", title="Move the jobs"))
        await extraction.commit()
        await replaying
    async with services.db.session() as session:
        assert await session.get(ActionItemRow, "item_next") is not None
