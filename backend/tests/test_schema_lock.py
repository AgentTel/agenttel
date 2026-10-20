"""Workers starting together don't race on schema setup (the M2 smoke test deadlock)."""

from __future__ import annotations

import asyncio

import asyncpg

from agenttel_server.platform.storage.postgres import PostgresStorage


async def test_concurrent_startups_on_a_fresh_database_all_succeed(fresh_database_url):
    workers = [PostgresStorage(fresh_database_url, min_size=1, max_size=3) for _ in range(4)]
    await asyncio.gather(*(w.initialize() for w in workers))
    await asyncio.gather(*(w.apply_schema("CREATE TABLE IF NOT EXISTS lock_probe (id TEXT)") for w in workers))
    for w in workers:
        await w.close()
    check = await asyncpg.connect(fresh_database_url)
    tables = await check.fetchval("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
    await check.close()
    assert tables > 20
