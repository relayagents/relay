"""The watcher's races and replay on migrated PostgreSQL. Skips without RELAY_TEST_POSTGRES_URL."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from relayagents.connectors.slack.chat import RecordingChatApp
from relayagents.core import projections
from relayagents.core.db import Database
from relayagents.core.models import UserRow
from relayagents.core.protocols import PullRequest
from relayagents.core.store import EventStore
from relayagents.tools.context import Services
from relayagents.workers.watcher import poll
from tests.test_pr_watcher import REPO, START, Host, RacingHost, minute, pull


@pytest.fixture
async def postgres() -> AsyncIterator[Database]:
    """A new, migrated database per test, so nothing runs against the supplied one."""
    dsn = os.getenv("RELAY_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("set RELAY_TEST_POSTGRES_URL to run the PostgreSQL suite")
    url = make_url(dsn)
    name = f"relay_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    db = Database(url.set(database=name).render_as_string(hide_password=False))
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f"CREATE DATABASE {name}"))
            try:
                proc = await asyncio.create_subprocess_exec(
                    *(sys.executable, "-m", "alembic", "upgrade", "head"),
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "RELAY_DATABASE_URL": db.url},
                )
                assert await proc.wait() == 0, "PostgreSQL migrations failed"
                yield db
            finally:
                await db.dispose()
                await conn.execute(text(f"DROP DATABASE {name}"))
    finally:
        await admin.dispose()


async def test_racing_polls_and_replay(postgres: Database, settings) -> None:
    """Two workers reading the same window start watching once, record once and announce once."""
    chat = RecordingChatApp()
    services = Services(db=postgres, settings=settings, chat=chat)
    async with postgres.session() as session:
        for login in ("ada", "grace"):
            session.add(UserRow(id=login, display_name=login, github_login=login, created_at=START))
        await session.commit()

    async def race(now: datetime, *pulls: PullRequest) -> None:
        host = RacingHost(*pulls, polls=2)
        async with asyncio.timeout(15):
            await asyncio.gather(*(poll(services, host, REPO, now=now) for _ in range(2)))

    await race(START, pull(1, "ada", "x", created=-1))
    # Characters that PostgreSQL refuses in text columns must not stop the repository.
    await race(minute(5), pull(2, "grace", "x", title="nul \x00, half a surrogate pair \ud800"))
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
