"""The k8s telemetry tables on Postgres: the Alembic revisions both ways, the storage bootstrap, and the
metadata Alembic reads (platform/storage/schema.py), all the same table.

Each test runs in a schema of its own on a raw connection, in a transaction that is rolled back: nothing
shared is touched. The revisions are rendered to SQL offline (Alembic's as_sql mode) and run there. They're
found by the tail of their file name, so a renumbered file needs no change here.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from agenttel_server.platform.storage import schema
from agenttel_server.platform.storage.postgres import _PG_SCHEMA

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
# table: the tail of its revision's file name
TABLES = {"k8s_metric_points": "*_k8s_metric_points.py", "k8s_events": "*_k8s_events.py"}
# A later revision on k8s_events: its detail codes column.
DETAIL_CODES = "*_k8s_event_detail_codes.py"


def _revision(pattern: str) -> Path:
    (path,) = VERSIONS.glob(pattern)
    return path


def _detail_codes_revision() -> Path:
    found = sorted(VERSIONS.glob(DETAIL_CODES))
    assert len(found) == 1, found
    return found[0]


def _revisions(table: str) -> list[Path]:
    """The revisions that make a table as the bootstrap does, in order: its own, then any later one on it."""
    if table == "k8s_events":
        later = _detail_codes_revision()
        return [_revision(TABLES[table]), later]
    return [_revision(TABLES[table])]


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


async def _table(conn, schema_name: str, table: str) -> tuple[dict[str, tuple], dict[str, str]]:
    """(columns: name -> (type, nullable, default), indexes: name -> definition) of one table."""
    columns = await conn.fetch(
        """SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = $2""",
        schema_name, table,
    )
    indexes = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = $1 AND tablename = $2", schema_name, table,
    )
    return (
        {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in columns},
        {r["indexname"]: r["indexdef"].replace(f'"{schema_name}".', "").replace(f"{schema_name}.", "")
         for r in indexes},
    )


@pytest.mark.parametrize("table", sorted(TABLES))
async def test_the_revision_makes_the_table_the_bootstrap_does_and_takes_it_away(_pg_storage, table):
    revisions = _revisions(table)
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _table(conn, name, table)
        assert bootstrap[0] and len(bootstrap[1]) >= 2  # the key, and the time index at least

        for revision in reversed(revisions):
            for statement in _sql(revision, "downgrade"):
                await conn.execute(statement)
        assert await _table(conn, name, table) == ({}, {})
        for _ in range(2):  # IF NOT EXISTS: reruns on a database that has it
            for revision in revisions:
                for statement in _sql(revision, "upgrade"):
                    await conn.execute(statement)
            assert await _table(conn, name, table) == bootstrap


def _default(column) -> str | None:
    """A column's server default as information_schema shows it."""
    if column.server_default is None:
        return None
    arg = column.server_default.arg
    return arg if type(column.type).__name__ == "Integer" else f"'{arg}'::text"


@pytest.mark.parametrize("table", sorted(TABLES))
async def test_the_metadata_alembic_reads_has_the_table_as_the_bootstrap_makes_it(_pg_storage, table):
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        columns, indexes = await _table(conn, name, table)

    metadata = schema.target_metadata.tables[table]
    types = {"Text": "text", "Float": "double precision", "Integer": "integer"}
    described = {
        column.name: (
            types[type(column.type).__name__],
            "YES" if column.nullable else "NO",
            _default(column),
        )
        for column in metadata.columns
    }
    assert described == columns
    assert {index.name for index in metadata.indexes} | {f"{table}_pkey"} == set(indexes)
    for index in metadata.indexes:
        listed = ", ".join(column.name for column in index.columns)
        where = index.dialect_options["postgresql"]["where"]
        if where is None:
            assert indexes[index.name].endswith(f"USING btree ({listed})"), index.name
        else:  # a partial index: Postgres shows its predicate in parentheses, a text literal cast to text
            shown = indexes[index.name].replace("''::text", "''")
            assert shown.endswith(f"USING btree ({listed}) WHERE ({where})"), (index.name, indexes[index.name])
    assert [column.name for column in metadata.primary_key.columns] == ["id"]


def test_the_revisions_chain_on_and_leave_one_head():
    """Each revision follows another, so `alembic upgrade head` has one head to go to."""
    scripts = ScriptDirectory(str(VERSIONS.parent))
    for pattern in TABLES.values():
        text = _revision(pattern).read_text()
        [revision] = [s for s in scripts.walk_revisions() if f'revision: str = "{s.revision}"' in text]
        assert revision.down_revision is not None
    assert len(scripts.get_heads()) == 1


def test_the_revisions_are_030_on_029_and_031_on_030():
    metric_points = _revision(TABLES["k8s_metric_points"]).read_text()
    events = _revision(TABLES["k8s_events"]).read_text()
    assert 'revision: str = "030"' in metric_points and 'down_revision: str | None = "029"' in metric_points
    assert 'revision: str = "031"' in events and 'down_revision: str | None = "030"' in events
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1


async def _run(conn, path: Path, step: str) -> None:
    for statement in _sql(path, step):
        await conn.execute(statement)


async def test_revision_032_adds_the_detail_codes_column_the_bootstrap_has_and_takes_it_away(_pg_storage):
    revision = _detail_codes_revision()
    async with _scratch_schema(_pg_storage) as (conn, name):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _table(conn, name, "k8s_events")
    assert bootstrap[0]["detail_codes"] == ("text", "NO", "''::text")

    async with _scratch_schema(_pg_storage) as (conn, name):
        await _run(conn, _revision(TABLES["k8s_events"]), "upgrade")
        at_031 = await _table(conn, name, "k8s_events")
        assert "detail_codes" not in at_031[0]
        # A row stored before the column: it reads no codes.
        await conn.execute(
            "INSERT INTO k8s_events (id, tenant_id, uid, recorded_at, first_seen_at) VALUES ('a', 't', 'u', 'x', 'x')",
        )
        await _run(conn, revision, "upgrade")
        assert await _table(conn, name, "k8s_events") == bootstrap
        assert await conn.fetchval("SELECT detail_codes FROM k8s_events WHERE id = 'a'") == ""
        await _run(conn, revision, "upgrade")  # IF NOT EXISTS: reruns
        assert await _table(conn, name, "k8s_events") == bootstrap
        await _run(conn, revision, "downgrade")
        assert await _table(conn, name, "k8s_events") == at_031
        await _run(conn, revision, "downgrade")  # IF EXISTS: reruns
        assert await _table(conn, name, "k8s_events") == at_031
        assert await conn.fetchval("SELECT count(*) FROM k8s_events") == 1

    column = schema.target_metadata.tables["k8s_events"].c["detail_codes"]
    assert (type(column.type).__name__, column.nullable, column.server_default.arg) == ("Text", False, "")


def test_the_revisions_are_032_on_031():
    text = _detail_codes_revision().read_text()
    assert 'revision: str = "032"' in text and 'down_revision: str | None = "031"' in text
    assert ScriptDirectory(str(VERSIONS.parent)).get_heads() == ["032"]
