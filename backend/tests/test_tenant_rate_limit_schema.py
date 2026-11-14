"""The tenants table's rate limit column: the Alembic revision both ways, and the storage bootstrap.

Each test runs in a schema of its own on a raw connection, in a transaction that is rolled back:
nothing shared is touched, and nothing is dropped. The migrations are rendered to SQL offline
(Alembic's as_sql mode) and run there.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations

from agenttel_server.platform.storage.postgres import _PG_SCHEMA

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _revision(pattern: str) -> Path:
    (path,) = VERSIONS.glob(pattern)
    return path


def _sql(path: Path, step: str) -> list[str]:
    """The statements a migration's upgrade or downgrade runs, rendered for PostgreSQL."""
    spec = importlib.util.spec_from_file_location(f"revision_{uuid.uuid4().hex}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(module, step)()
    return [s.strip() for s in out.getvalue().split(";\n") if s.strip()]


@contextlib.asynccontextmanager
async def _scratch_schema(pg) -> AsyncIterator:
    async with pg._pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            name = f"scratch_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{name}"')
            await conn.execute(f'SET LOCAL search_path TO "{name}"')
            yield conn, name
        finally:
            await transaction.rollback()


async def _columns(conn, schema: str) -> dict[str, tuple]:
    rows = await conn.fetch(
        """SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'tenants'""",
        schema,
    )
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


async def _row(conn, tenant_id: str) -> dict:
    # As one jsonb value: a row type that changes under a cached statement can't be read again.
    return json.loads(await conn.fetchval("SELECT to_jsonb(t) FROM tenants t WHERE id = $1", tenant_id))


async def test_the_rate_limit_revision_upgrades_and_downgrades(_pg_storage):
    """From the tenants table as Alembic created it, up and back down to exactly that."""
    created = next(s for s in _sql(_revision("003_*.py"), "upgrade") if s.startswith("CREATE TABLE tenants"))
    revision = _revision("*_tenant_rate_limit.py")

    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(created)
        await conn.execute(
            "INSERT INTO tenants (id, name, slug, created_at) VALUES ('t1', 'T', 't1', '2026-11-14T00:00:00+00:00')",
        )
        before, before_row = await _columns(conn, schema), await _row(conn, "t1")

        for statement in _sql(revision, "upgrade"):
            await conn.execute(statement)
        upgraded, upgraded_row = await _columns(conn, schema), await _row(conn, "t1")

        assert upgraded["rate_limit_rpm"] == ("integer", "YES", None)
        dropped = set(before) - set(upgraded)
        assert len(dropped) == 1
        assert set(upgraded) == set(before) - dropped | {"rate_limit_rpm"}
        assert upgraded_row["rate_limit_rpm"] is None
        assert {k: v for k, v in upgraded_row.items() if k != "rate_limit_rpm"} == {
            k: v for k, v in before_row.items() if k not in dropped
        }

        for statement in _sql(revision, "downgrade"):
            await conn.execute(statement)

        assert await _columns(conn, schema) == before
        assert await _row(conn, "t1") == before_row


async def test_a_database_the_bootstrap_created_goes_back_with_the_downgrade(_pg_storage):
    """No Alembic there: after `alembic stamp 015`, the downgrade gives an older image the column it reads."""
    created = next(s for s in _sql(_revision("003_*.py"), "upgrade") if s.startswith("CREATE TABLE tenants"))
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(created)
        alembic_made = await _columns(conn, schema)

    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        await conn.execute("INSERT INTO tenants (id, name, slug, created_at) VALUES ('t1', 'T', 't1', 'then')")
        (column,) = set(alembic_made) - set(await _columns(conn, schema))

        for statement in _sql(_revision("*_tenant_rate_limit.py"), "downgrade"):
            await conn.execute(statement)

        columns = await _columns(conn, schema)
        assert columns[column] == alembic_made[column]
        assert "rate_limit_rpm" not in columns
        assert (await _row(conn, "t1"))[column] is not None


async def test_the_bootstrap_adds_the_column_to_an_old_tenants_table(_pg_storage):
    """It never drops a column: a spare one an older table has stays, filled by its default."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(
            """CREATE TABLE tenants (
                   id TEXT PRIMARY KEY, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL,
                   legacy TEXT NOT NULL DEFAULT 'x', is_active INTEGER NOT NULL DEFAULT 1,
                   created_at TEXT NOT NULL, updated_at TEXT
               )""",
        )
        await conn.execute("INSERT INTO tenants (id, name, slug, created_at) VALUES ('old', 'Old', 'old', 'then')")

        await conn.execute(_PG_SCHEMA)

        columns = await _columns(conn, schema)
        assert columns["rate_limit_rpm"] == ("integer", "YES", None)
        assert "legacy" in columns
        assert (await _row(conn, "old"))["rate_limit_rpm"] is None
        # What save_tenant writes still goes in, the spare column taking its default.
        await conn.execute(
            """INSERT INTO tenants (id, name, slug, is_active, created_at, updated_at)
               VALUES ('new', 'New', 'new', 1, 'now', 'now')""",
        )
        assert (await _row(conn, "new"))["legacy"] == "x"


async def test_a_fresh_database_has_the_column_and_none_other(_pg_storage):
    async with _pg_storage._pool.acquire() as conn:
        columns = await _columns(conn, await conn.fetchval("SELECT current_schema()"))

    assert set(columns) == {"id", "name", "slug", "rate_limit_rpm", "is_active", "created_at", "updated_at"}
    assert columns["rate_limit_rpm"] == ("integer", "YES", None)
