"""Workers starting together don't race on schema setup (the M2 smoke test deadlock)."""

from __future__ import annotations

import asyncio
import uuid
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from agenttel_server.config import settings
from agenttel_server.platform.storage.postgres import PostgresStorage


def _with_database(url: str, name: str) -> str:
    parts = urlsplit(url.replace("postgresql+psycopg2://", "postgresql://"))
    return urlunsplit(parts._replace(path=f"/{name}"))


async def test_concurrent_startups_on_a_fresh_database_all_succeed():
    admin_url = _with_database(settings.database_url, "postgres")
    name = f"lock_test_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(admin_url)
    await admin.execute(f'CREATE DATABASE "{name}"')
    try:
        url = _with_database(settings.database_url, name)
        workers = [PostgresStorage(url, min_size=1, max_size=3) for _ in range(4)]
        await asyncio.gather(*(w.initialize() for w in workers))
        await asyncio.gather(*(w.apply_schema("CREATE TABLE IF NOT EXISTS lock_probe (id TEXT)") for w in workers))
        for w in workers:
            await w.close()
        check = await asyncpg.connect(url)
        tables = await check.fetchval("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
        await check.close()
        assert tables > 20
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
