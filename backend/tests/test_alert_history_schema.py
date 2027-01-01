"""Revision 029: the alert_history table; the storage bootstrap and schema.py have the same.

Each schema test runs in a schema of its own on a raw connection, in a transaction that is rolled back, as
test_slo_proposal_agent_target_storage does.
"""

from __future__ import annotations

from alembic.script import ScriptDirectory

from agenttel_server.platform.storage import schema
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.test_slo_proposal_agent_target_storage import VERSIONS, _scratch_schema, _sql

TABLE = "alert_history"
KEY = ("tenant_id", "source", "alert_key", "change", "channel")
COLUMNS = {
    "id": ("text", "NO", None),
    "tenant_id": ("text", "NO", None),
    "source": ("text", "NO", None),
    "alert_key": ("text", "NO", None),
    "change": ("text", "NO", None),
    "channel": ("text", "NO", "''::text"),
    "service": ("text", "NO", "''::text"),
    "severity": ("text", "NO", "''::text"),
    "details": ("jsonb", "NO", "'{}'::jsonb"),
    "cycle_id": ("text", "YES", None),
    "changed_at": ("timestamp with time zone", "NO", None),
    "recorded_at": ("timestamp with time zone", "NO", "now()"),
}


def _revision():
    (path,) = VERSIONS.glob("029_*.py")
    return path


def _statements(step: str) -> list[str]:
    return [s for s in _sql(_revision(), step) if s.upper() not in ("COMMIT", "BEGIN")]


async def _all_columns(conn, schema_name: str) -> dict[tuple[str, str], tuple]:
    rows = await conn.fetch(
        """SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1""",
        schema_name,
    )
    return {(r["table_name"], r["column_name"]): (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


async def _columns(conn, schema_name: str) -> dict[str, tuple]:
    return {column: shape for (table, column), shape in (await _all_columns(conn, schema_name)).items() if table == TABLE}


async def _indexes(conn, schema_name: str) -> dict[str, str]:
    rows = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = $1 AND tablename = $2", schema_name, TABLE,
    )
    return {r["indexname"]: r["indexdef"] for r in rows}


async def _before(conn) -> None:
    """The schema as it was before revision 029: the bootstrap's, less the table."""
    await conn.execute(_PG_SCHEMA)
    await conn.execute(f"DROP TABLE {TABLE}")


def _check_indexes(indexes: dict[str, str]) -> None:
    assert set(indexes) == {"alert_history_pkey", "uq_alert_history_change", "idx_alert_history_tenant_time"}
    assert indexes["uq_alert_history_change"].startswith("CREATE UNIQUE INDEX")
    assert f"({', '.join(KEY)})" in indexes["uq_alert_history_change"]
    assert "(tenant_id, changed_at DESC)" in indexes["idx_alert_history_tenant_time"]
    assert "(id)" in indexes["alert_history_pkey"]


def test_the_revision_follows_028_and_leaves_one_head():
    text = _revision().read_text()
    assert 'revision: str = "029"' in text and 'down_revision: str | None = "028"' in text
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1


async def test_the_revision_makes_the_table_and_takes_it_away(_pg_storage):
    upgrade, downgrade = _statements("upgrade"), _statements("downgrade")
    async with _scratch_schema(_pg_storage) as (conn, name):
        await _before(conn)
        before = await _all_columns(conn, name)
        assert await _columns(conn, name) == {}

        for statement in upgrade:
            await conn.execute(statement)
        assert await _columns(conn, name) == COLUMNS
        _check_indexes(await _indexes(conn, name))
        upgraded = await _all_columns(conn, name)
        assert {k: v for k, v in upgraded.items() if k[0] != TABLE} == before

        for statement in upgrade:  # IF NOT EXISTS: a second run changes nothing
            await conn.execute(statement)
        assert await _all_columns(conn, name) == upgraded

        for statement in downgrade:
            await conn.execute(statement)
        assert await _all_columns(conn, name) == before
        assert await _indexes(conn, name) == {}


async def test_the_bootstrap_has_what_the_revision_makes(_pg_storage):
    upgrade = _statements("upgrade")
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        fresh, fresh_indexes = await _columns(conn, name), await _indexes(conn, name)
        await conn.execute(_PG_SCHEMA)  # a second start changes nothing
        again, again_indexes = await _columns(conn, name), await _indexes(conn, name)
        await _before(conn)
        for statement in upgrade:
            await conn.execute(statement)
        migrated, migrated_indexes = await _columns(conn, name), await _indexes(conn, name)
    assert fresh == again == migrated == COLUMNS
    assert fresh_indexes == again_indexes == migrated_indexes
    _check_indexes(fresh_indexes)


def test_schema_py_has_the_table_and_its_unique_index():
    table = schema.target_metadata.tables[TABLE]
    assert set(table.c.keys()) == set(COLUMNS)
    assert [c.name for c in table.primary_key.columns] == ["id"]
    for column, (_, nullable, _) in COLUMNS.items():
        assert table.c[column].nullable is (nullable == "YES"), column
    assert table.c["details"].type.__class__.__name__ == "JSONB"
    assert table.c["changed_at"].type.timezone and table.c["recorded_at"].type.timezone
    indexes = {index.name: index for index in table.indexes}
    assert set(indexes) == {"uq_alert_history_change", "idx_alert_history_tenant_time"}
    unique = indexes["uq_alert_history_change"]
    assert unique.unique and [c.name for c in unique.columns] == list(KEY)
    assert not indexes["idx_alert_history_tenant_time"].unique
