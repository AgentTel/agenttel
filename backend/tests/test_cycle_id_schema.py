"""Revision 028: cycle_id on audit_entries, approvals and llm_usage; the storage bootstrap and schema.py have the
same.

Each schema test runs in a schema of its own on a raw connection, in a transaction that is rolled back, as
test_slo_proposal_agent_target_storage does. The revision builds its indexes CONCURRENTLY, which no transaction
can, so here they're built plainly: what they index is what's checked.
"""

from __future__ import annotations

import pytest
from alembic.script import ScriptDirectory

from agenttel_server.platform.storage import schema
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.test_slo_proposal_agent_target_storage import VERSIONS, _scratch_schema, _sql

CYCLE_TABLES = ("audit_entries", "approvals", "llm_usage")
NEW = {(t, "cycle_id") for t in CYCLE_TABLES}


def _revision():
    (path,) = VERSIONS.glob("028_*.py")
    return path


def _in_a_transaction(step: str) -> list[str]:
    return [
        s.replace(" CONCURRENTLY", "") for s in _sql(_revision(), step)
        if s.upper() not in ("COMMIT", "BEGIN")
    ]


async def _columns(conn, schema_name: str) -> dict[tuple[str, str], tuple]:
    rows = await conn.fetch(
        """SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = ANY($2::text[])""",
        schema_name, list(CYCLE_TABLES),
    )
    return {(r["table_name"], r["column_name"]): (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


async def _indexes(conn, schema_name: str) -> dict[str, str]:
    rows = await conn.fetch("SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = $1", schema_name)
    return {r["indexname"]: r["indexdef"] for r in rows if r["indexname"].endswith("_cycle")}


async def _before(conn) -> None:
    """The tables as they were before revision 028: the bootstrap's, less what it adds."""
    await conn.execute(_PG_SCHEMA)
    for table in CYCLE_TABLES:
        await conn.execute(f"DROP INDEX IF EXISTS idx_{table}_cycle")
    for table, column in NEW:
        await conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def test_the_revision_follows_027_and_leaves_one_head():
    text = _revision().read_text()
    assert 'revision: str = "028"' in text and 'down_revision: str | None = "027"' in text
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1


def test_the_revision_builds_its_indexes_without_holding_writes():
    rendered = _sql(_revision(), "upgrade")
    creates = [s for s in rendered if s.startswith("CREATE INDEX")]
    assert len(creates) == 3 and all("CONCURRENTLY" in s for s in creates)


async def test_the_revision_adds_the_columns_and_indexes_and_takes_them_away(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, name):
        await _before(conn)
        before = await _columns(conn, name)
        assert not NEW & set(before)

        for statement in _in_a_transaction("upgrade"):
            await conn.execute(statement)
        upgraded = await _columns(conn, name)
        assert set(upgraded) == set(before) | NEW
        for key in NEW:
            assert upgraded[key] == ("text", "YES", None)
        indexes = await _indexes(conn, name)
        assert set(indexes) == {f"idx_{t}_cycle" for t in CYCLE_TABLES}
        for table in CYCLE_TABLES:
            assert "(tenant_id, cycle_id) WHERE (cycle_id IS NOT NULL)" in indexes[f"idx_{table}_cycle"]

        for statement in _in_a_transaction("upgrade"):  # IF NOT EXISTS: a second run changes nothing
            await conn.execute(statement)
        assert await _columns(conn, name) == upgraded

        for statement in _in_a_transaction("downgrade"):
            await conn.execute(statement)
        assert await _columns(conn, name) == before
        assert await _indexes(conn, name) == {}


async def test_the_bootstrap_has_what_the_revision_adds(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        fresh, fresh_indexes = await _columns(conn, name), await _indexes(conn, name)
        await _before(conn)
        await conn.execute(_PG_SCHEMA)
        again, again_indexes = await _columns(conn, name), await _indexes(conn, name)
        for statement in _in_a_transaction("upgrade"):
            await conn.execute(statement)
        migrated = await _columns(conn, name)
    assert fresh == again == migrated
    assert fresh_indexes == again_indexes and len(fresh_indexes) == 3


# schema.py mirrors no llm_usage table (none before this revision either)
@pytest.mark.parametrize(("table", "column"), sorted(k for k in NEW if k[0] != "llm_usage"))
def test_schema_py_has_the_column(table, column):
    found = schema.target_metadata.tables[table].c[column]
    assert found.nullable and found.type.python_type is str
