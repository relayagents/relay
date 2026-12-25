"""Every contact test again on PostgreSQL, whose ILIKE, JSON columns, and time zones are not
SQLite's. Set RELAY_TEST_POSTGRES_URL to a server where the role may create databases."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from relayagents.core.config import Settings
from tests.test_suggest_contact import *  # noqa: F403

PG_URL = os.environ.get("RELAY_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="RELAY_TEST_POSTGRES_URL not set")


@pytest.fixture
async def settings(settings: Settings) -> AsyncIterator[Settings]:
    """The usual test settings, on a new database per test; the one in the URL is not touched."""
    url = make_url(PG_URL)
    name = f"relay_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {name}"))
        try:
            database_url = url.set(database=name).render_as_string(hide_password=False)
            yield settings.model_copy(update={"database_url": database_url})
        finally:
            await conn.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
    await admin.dispose()
