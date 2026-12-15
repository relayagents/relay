"""Application behavior on migrated PostgreSQL + pgvector. See CONTRIBUTING.md."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from relayagents.core import approvals, projections
from relayagents.core.db import Database
from relayagents.core.events import (
    ActionItemClosed,
    ActionItemCreated,
    Actor,
    Event,
    Provenance,
    ReportPosted,
)
from relayagents.core.models import EMBEDDING_DIM, ActionItemRow, ApprovalRow
from relayagents.core.store import EventStore


@pytest.fixture
async def postgres() -> AsyncIterator[Database]:
    """Migrate a new database per test. Replay must never run against the supplied database."""
    dsn = os.getenv("RELAY_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("set RELAY_TEST_POSTGRES_URL to run the PostgreSQL suite")
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg" or url.query:
        pytest.fail("Use a postgresql+asyncpg URL without query parameters")
    name = f"relay_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    db = Database(url.set(database=name).render_as_string(hide_password=False))
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f"CREATE DATABASE {name}"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "alembic",
                    "upgrade",
                    "head",
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "RELAY_DATABASE_URL": db.url},
                )
                status = await proc.wait()
                assert status == 0, "PostgreSQL migrations failed"
                yield db
            finally:
                await db.dispose()
                await conn.execute(text(f"DROP DATABASE {name}"))
    finally:
        await admin.dispose()


def created() -> Event:
    return Event.new(
        ActionItemCreated(item_id="item_1", title="Cache café results", assignee="grace"),
        actor=Actor.human("ada"),
        source="meeting",
        thread_id="mtg_1",
        provenance=Provenance(segment_ids=["seg_1"]),
        ts=datetime(2026, 4, 2, 12, 1, 2, 123456, tzinfo=UTC),
    )


async def test_transaction_visibility_and_rollback(postgres: Database) -> None:
    event = created()
    async with postgres.session() as writer, postgres.session() as reader:
        await EventStore(writer).append(event)
        await projections.apply(writer, event)
        assert await EventStore(writer).get(event.id) == event
        assert await writer.get(ActionItemRow, "item_1") is not None
        assert await EventStore(reader).get(event.id) is None
        assert await reader.get(ActionItemRow, "item_1") is None
        await writer.rollback()
    async with postgres.session() as reader:
        assert await EventStore(reader).count() == 0
        assert await reader.get(ActionItemRow, "item_1") is None


async def test_storage_and_replay_follow_append_order(postgres: Database) -> None:
    first = created()
    last = Event.new(
        ActionItemClosed(item_id="item_1"),
        actor=Actor.agent("grace.cli"),
        source="cli",
        thread_id=first.thread_id,
        provenance=Provenance(parent_event_ids=[first.id]),
        ts=first.ts,
    )
    async with postgres.session() as session:
        # Persist only the log, simulating a rebuild from missing projections.
        await EventStore(session).append_many([first, last])
        await session.commit()
    async with postgres.session() as session:
        store = EventStore(session)
        assert [e async for e in store.iter_all(batch=1)] == [first, last]
        assert await store.query(thread_id=first.thread_id, descending=True) == [last, first]
        for _ in range(2):
            assert await projections.rebuild(session, store) == 2
            await session.commit()
    async with postgres.session() as session:
        row = await session.get(ActionItemRow, "item_1")
        assert row and row.title == "Cache café results" and row.status == "closed"
        assert (row.source_event_id, row.last_event_id) == (first.id, last.id)
        assert await EventStore(session).query() == [first, last]


async def test_two_approval_resolvers_have_one_winner(postgres: Database) -> None:
    async with postgres.session() as session:
        request = await approvals.request(
            session,
            requester=Actor.agent("ada.cli"),
            requested_of="ada",
            action="Create the cache issue",
            action_type="github.issue.create",
        )
        await session.commit()

    ready = asyncio.Barrier(2)

    async def resolve(decision: str) -> tuple[str, bool]:
        async with postgres.session() as session:
            # Retain both pending rows so each contender enters the conditional UPDATE.
            pending = await session.get(ApprovalRow, request.id)
            assert pending and pending.status == "pending"
            await ready.wait()
            row, won = await approvals.resolve_once(
                session, approval_id=request.id, decision=decision, resolved_by="ada"
            )
            await session.commit()
            return row.status, won

    async with asyncio.timeout(15):
        results = await asyncio.gather(resolve("approved"), resolve("denied"))
    assert sum(won for _, won in results) == 1
    expected = "approved" if results[0][1] else "denied"
    assert {status for status, _ in results} == {expected}
    async with postgres.session() as session:
        events = await EventStore(session).query(thread_id=request.id)
        assert [e.type for e in events] == ["approval.requested", "approval.resolved"]
        assert events[1].payload.model_dump()["decision"] == expected
        assert events[1].provenance.parent_event_ids == [events[0].id]


async def test_pgvector_cosine_ranking_and_backlog(postgres: Database) -> None:
    def vector(x: float, y: float) -> list[float]:
        return [x, y] + [0.0] * (EMBEDDING_DIM - 2)

    events = [
        Event.new(ReportPosted(text=label), actor=Actor.human("ada"), source="cli")
        for label in ("near", "parallel", "pending")
    ]
    async with postgres.session() as session:
        store = EventStore(session)
        await store.append_many(events)
        # Different magnitudes distinguish cosine similarity from Euclidean distance.
        await store.set_embeddings([(events[0].id, vector(3, 4)), (events[1].id, vector(10, 0))])
        await session.commit()
    async with postgres.session() as session:
        store = EventStore(session)
        assert await store.unembedded(["report.posted"]) == events[2:]
        hits = await store.vector_search(vector(1, 0))
        assert [event for event, _ in hits] == [events[1], events[0]]
        assert [score for _, score in hits] == pytest.approx([1.0, 0.6])
        assert await store.vector_search(vector(1, 0), limit=1) == hits[:1]
        await store.clear_embeddings()
        assert await store.vector_search(vector(1, 0)) == []


async def test_watcher_race_and_replay_on_postgres(postgres: Database, settings) -> None:
    """Two workers fetching the same window must commit only one pair of notifications."""
    from relayagents.connectors.slack.chat import RecordingChatApp
    from relayagents.core.models import UserRow
    from relayagents.core.protocols import RepositoryChanges
    from relayagents.tools.context import Services
    from relayagents.workers.watcher import poll
    from tests.test_pr_watcher import REPO, START, Host, minute, pull

    chat = RecordingChatApp()
    services = Services(db=postgres, settings=settings, chat=chat)
    async with postgres.session() as session:
        for login in ("ada", "grace"):
            session.add(UserRow(id=login, display_name=login, github_login=login, created_at=START))
        await session.commit()

    await poll(services, Host(pull(1, "ada", "x", created=-1)), REPO, now=START)
    ready = asyncio.Barrier(2)

    class RacingHost(Host):
        async def changes(self, repo: str, since: datetime | None) -> RepositoryChanges:
            await ready.wait()
            return self.batch

    host = RacingHost(pull(2, "grace", "x"))
    async with asyncio.timeout(15):
        await asyncio.gather(*(poll(services, host, REPO, now=minute(5)) for _ in range(2)))

    async with postgres.session() as session:
        store = EventStore(session)
        assert [e.type for e in await store.query()] == ["pr.opened", "overlap.detected"]
        await projections.rebuild(session, store)
        await session.commit()
    await poll(services, Host(pull(2, "grace", "y")), REPO, now=minute(10))
    await poll(services, Host(pull(2, "grace", "x")), REPO, now=minute(15))
    async with postgres.session() as session:
        assert len(await EventStore(session).query(types=["overlap.detected"])) == 1
        assert set(await projections.open_pulls(session, REPO)) == {1, 2}
    assert sorted(message["user_id"] for message in chat.dms) == ["ada", "grace"]
