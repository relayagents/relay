"""Racing `relay meeting retry` on PostgreSQL. Set RELAY_TEST_POSTGRES_URL to run it, for example
postgresql+asyncpg://relay:relay@localhost:5432/relay; each test makes and drops its own database."""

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

from relayagents.core.config import Settings
from relayagents.tools.context import Services

from .test_meeting_recovery import ArqLikeQueue, _add_meeting, _status
from .test_meeting_retry import _retry


@pytest.fixture
async def settings(settings: Settings) -> AsyncIterator[Settings]:
    """conftest's settings on a new PostgreSQL database, so its other fixtures follow."""
    dsn = os.getenv("RELAY_TEST_POSTGRES_URL")
    if not dsn:
        pytest.skip("set RELAY_TEST_POSTGRES_URL to race retries on PostgreSQL")
    url, name = make_url(dsn), f"relay_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {name}"))
        try:
            database_url = url.set(database=name).render_as_string(hide_password=False)
            yield settings.model_copy(update={"database_url": database_url})
        finally:
            await conn.execute(text(f"DROP DATABASE {name}"))
    await admin.dispose()


async def _until_blocked(session: AsyncSession, writers: int) -> None:
    """Every writer has read the meeting and now waits at its UPDATE for the row ``session`` holds."""
    waiting = text(
        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid)"
        " WHERE NOT l.granted AND a.datname = current_database()"
    )
    async with asyncio.timeout(10):
        while (await session.scalar(waiting)) != writers:
            await asyncio.sleep(0.02)


async def test_of_two_retries_at_once_one_wins(
    client: httpx.AsyncClient,
    app,  # type: ignore[no-untyped-def]
    team,  # type: ignore[no-untyped-def]
    services: Services,
) -> None:
    app.state.redis = queue = ArqLikeQueue()
    await _add_meeting(services, "mtg_1", "failed", transcript_path="/t.json")
    async with services.db.session() as holder:
        await holder.execute(text("SELECT 1 FROM meetings WHERE id = 'mtg_1' FOR UPDATE"))
        retries = [asyncio.create_task(_retry(client, team["ada"]["human"])) for _ in range(2)]
        await _until_blocked(holder, 2)
        await holder.rollback()
    lost, won = sorted(await asyncio.gather(*retries), key=lambda r: -r.status_code)

    assert (won.status_code, lost.status_code) == (200, 409)
    assert won.json()["enqueued"] is True and "is queued now" in lost.json()["detail"]
    assert await _status(services, "mtg_1") == "queued" and len(queue.jobs) == 1


async def test_a_worker_that_finishes_first_beats_a_forced_retry(
    client: httpx.AsyncClient,
    app,  # type: ignore[no-untyped-def]
    team,  # type: ignore[no-untyped-def]
    services: Services,
) -> None:
    app.state.redis = queue = ArqLikeQueue()
    await _add_meeting(services, "mtg_1", "extracting", transcript_path="/t.json")
    async with services.db.session() as worker:
        await worker.execute(text("UPDATE meetings SET status = 'done' WHERE id = 'mtg_1'"))
        retry = asyncio.create_task(_retry(client, team["ada"]["human"], force=True))
        await _until_blocked(worker, 1)
        await worker.commit()

    r = await retry

    assert r.status_code == 409 and "is done now" in r.json()["detail"]
    assert await _status(services, "mtg_1") == "done" and queue.jobs == []
