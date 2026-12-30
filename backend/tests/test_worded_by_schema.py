"""Revision 024: worded_by on approvals and slo_proposals; the storage bootstrap and schema.py have the same.

Each schema test runs in a schema of its own on a raw connection, in a transaction that is rolled back, as
test_slo_proposal_agent_target_storage does.
"""

from __future__ import annotations

import pytest

from agenttel_server.platform.storage import schema
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.test_slo_proposal_agent_target_storage import VERSIONS, _scratch_schema, _sql

TABLES = ("approvals", "slo_proposals")
NEW = {(t, "worded_by") for t in TABLES}


def _revision():
    (path,) = VERSIONS.glob("024_*.py")
    return path


def _statements(step: str) -> list[str]:
    return [s for s in _sql(_revision(), step) if s.upper() not in ("COMMIT", "BEGIN")]


async def _columns(conn, schema_name: str) -> dict[tuple[str, str], tuple]:
    rows = await conn.fetch(
        """SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = ANY($2::text[])""",
        schema_name, list(TABLES),
    )
    return {(r["table_name"], r["column_name"]): (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


async def _before(conn) -> None:
    """The tables as they were before revision 024: the bootstrap's, less what it adds."""
    await conn.execute(_PG_SCHEMA)
    for table, column in NEW:
        await conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def test_the_revision_follows_023_and_leaves_one_head():
    from alembic.script import ScriptDirectory

    text = _revision().read_text()
    assert 'revision: str = "024"' in text and 'down_revision: str | None = "023"' in text
    assert ScriptDirectory(str(VERSIONS.parent)).get_heads() == ["024"]


async def test_the_revision_adds_the_columns_and_takes_them_away(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, name):
        await _before(conn)
        before = await _columns(conn, name)
        assert not NEW & set(before)

        for statement in _statements("upgrade"):
            await conn.execute(statement)
        upgraded = await _columns(conn, name)
        assert set(upgraded) == set(before) | NEW
        for key in NEW:
            assert upgraded[key] == ("text", "YES", None)

        for statement in _statements("upgrade"):  # IF NOT EXISTS: a second run changes nothing
            await conn.execute(statement)
        assert await _columns(conn, name) == upgraded

        for statement in _statements("downgrade"):
            await conn.execute(statement)
        assert await _columns(conn, name) == before


async def test_the_bootstrap_has_what_the_revision_adds(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        fresh = await _columns(conn, name)
        await _before(conn)
        for statement in _statements("upgrade"):
            await conn.execute(statement)
        migrated = await _columns(conn, name)
    assert fresh == migrated


@pytest.mark.parametrize(("table", "column"), sorted(NEW))
def test_schema_py_has_the_column(table, column):
    found = schema.target_metadata.tables[table].c[column]
    assert found.nullable and found.type.python_type is str
