"""Alert rules keep when a silence ends, a for-duration and a clear threshold.

    alert_rules ──┬── silenced_until    when a silence ends (NULL with silenced_at set: no end)
                  ├── for_minutes       how long the condition holds before the rule fires (0: at once)
                  └── clear_threshold   the value a firing rule gets back past to clear (NULL: the threshold)

The Alembic revision, the storage bootstrap and the metadata Alembic reads make the same columns, and the
repository saves, reads and updates them for the caller's tenant only.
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

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.storage.postgres import _PG_SCHEMA

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
NEW_COLUMNS = ("silenced_until", "for_minutes", "clear_threshold")
# As the bootstrap makes them: (data type, nullable, default).
EXPECTED = {
    "silenced_until": ("text", "YES", None),
    "for_minutes": ("integer", "NO", "0"),
    "clear_threshold": ("double precision", "YES", None),
}


def _revision() -> Path:
    paths = sorted(VERSIONS.glob("*_alert_rule_silence_hysteresis.py"))
    assert len(paths) == 1, paths
    return paths[0]


def _sql(step: str) -> list[str]:
    """The statements the revision's upgrade or downgrade runs, rendered for PostgreSQL."""
    path = _revision()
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
    """A schema of its own on a raw connection, in a transaction rolled back: nothing shared is touched."""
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
           WHERE table_schema = $1 AND table_name = 'alert_rules'""",
        schema,
    )
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


def _rule(**fields) -> dict:
    rule = {
        "id": f"rule-{uuid.uuid4().hex[:10]}",
        "service_name": "checkout",
        "operation_name": "POST /pay",
        "metric_name": f"error_rate-{uuid.uuid4().hex[:6]}",
        "condition": "gt",
        "threshold": 0.05,
        "window_minutes": 5,
        "severity": "high",
        "created_by": "test",
    }
    rule.update(fields)
    return rule


# --- the revision -----------------------------------------------------------------------------


def test_the_revision_follows_the_budget_alert_cleared_at_one():
    """Revision 027 on 024, in a file named for its number."""
    path = _revision()
    assert path.name == "027_alert_rule_silence_hysteresis.py"
    text = path.read_text()
    assert '\nrevision: str = "027"' in text
    assert '\ndown_revision: str | None = "024"' in text


def test_the_revisions_have_one_head():
    """`alembic upgrade head` has one head to go to."""
    assert len(ScriptDirectory(str(VERSIONS.parent)).get_heads()) == 1


@pytest.mark.parametrize("step", ["upgrade", "downgrade"])
def test_the_revision_touches_only_the_three_alert_rule_columns(step):
    statements = _sql(step)
    assert len(statements) == 3
    for statement, column in zip(statements, NEW_COLUMNS if step == "upgrade" else NEW_COLUMNS[::-1]):
        assert statement.startswith("ALTER TABLE alert_rules ")
        assert column in statement


async def test_the_revision_and_the_bootstrap_make_the_same_columns(_pg_storage):
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _columns(conn, schema)
        assert {c: bootstrap.get(c) for c in NEW_COLUMNS} == EXPECTED

        for statement in _sql("downgrade"):
            await conn.execute(statement)
        assert not set(NEW_COLUMNS) & set(await _columns(conn, schema))
        for statement in _sql("upgrade"):
            await conn.execute(statement)
        assert await _columns(conn, schema) == bootstrap


async def test_a_rule_saved_before_reads_as_firing_at_once_with_no_clear_threshold(_pg_storage):
    """The bootstrap adds the columns to a table that has rules already: 0 minutes, no end, no clear line."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        for statement in _sql("downgrade"):
            await conn.execute(statement)
        await conn.execute(
            """INSERT INTO alert_rules (id, service_name, operation_name, metric_name, threshold,
                                        silenced_at, created_at, updated_at)
               VALUES ('old', 'svc', 'GET /', 'error_rate', 0.1, 'then', 'then', 'then')""",
        )

        await conn.execute(_PG_SCHEMA)
        await conn.execute(_PG_SCHEMA)  # and again: a restart changes nothing

        row = await conn.fetchrow("SELECT silenced_at, silenced_until, for_minutes, clear_threshold FROM alert_rules")
        assert tuple(row) == ("then", None, 0, None)
        assert {c: (await _columns(conn, schema))[c] for c in NEW_COLUMNS} == EXPECTED


async def test_the_metadata_alembic_reads_has_alert_rules_as_the_bootstrap_makes_it(_pg_storage):
    """platform/storage/schema.py has every alert_rules column, with the bootstrap's type, nullability and default."""
    from agenttel_server.platform.storage import schema as metadata

    assert hasattr(metadata, "alert_rules")
    alert_rules = metadata.alert_rules
    types = {"Text": "text", "Integer": "integer", "Float": "double precision"}
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        bootstrap = await _columns(conn, schema)

    assert set(alert_rules.c.keys()) == set(bootstrap)
    for column in alert_rules.c:
        data_type, nullable, default = bootstrap[column.name]
        assert types[type(column.type).__name__] == data_type, column.name
        assert column.nullable == (nullable == "YES") or column.primary_key, column.name
        stored = None if column.server_default is None else str(column.server_default.arg)
        # The bootstrap's text defaults read as 'value'::text; numbers as they are.
        assert stored == (default.split("::")[0].strip("'") if default else None), column.name


# --- the repository ----------------------------------------------------------------------------


async def test_a_rule_keeps_its_silence_end_for_duration_and_clear_threshold():
    until = "2030-01-01T00:00:00+00:00"
    rule = _rule(silenced_at="2029-12-31T23:00:00+00:00", silenced_until=until, for_minutes=10, clear_threshold=0.03)
    await storage.save_alert_rule(rule)

    got = await storage.get_alert_rule(rule["id"])
    assert (got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == (until, 10, 0.03)
    [listed] = [r for r in await storage.list_alert_rules() if r["id"] == rule["id"]]
    assert (listed.get("silenced_until"), listed.get("for_minutes"), listed.get("clear_threshold")) == (until, 10, 0.03)


async def test_a_rule_saved_without_them_fires_at_once_and_clears_at_its_threshold():
    rule = _rule()
    await storage.save_alert_rule(rule)

    got = await storage.get_alert_rule(rule["id"])
    assert (got["silenced_at"], got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == (
        None, None, 0, None,
    )


async def test_saving_a_rule_again_writes_the_new_fields():
    rule = _rule(for_minutes=5, clear_threshold=0.04)
    await storage.save_alert_rule(rule)
    await storage.save_alert_rule({**rule, "for_minutes": 15, "clear_threshold": 0.02, "silenced_until": "later"})

    got = await storage.get_alert_rule(rule["id"])
    assert (got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == ("later", 15, 0.02)


async def test_an_update_sets_and_clears_the_new_fields():
    rule = _rule()
    await storage.save_alert_rule(rule)

    assert await storage.update_alert_rule(
        rule["id"],
        {"silenced_at": "now", "silence_reason": "deploy", "silenced_until": "soon", "for_minutes": 3,
         "clear_threshold": 0.01},
    )
    got = await storage.get_alert_rule(rule["id"])
    assert (got["silenced_at"], got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == (
        "now", "soon", 3, 0.01,
    )

    assert await storage.update_alert_rule(
        rule["id"], {"silenced_at": None, "silence_reason": None, "silenced_until": None, "clear_threshold": None},
    )
    got = await storage.get_alert_rule(rule["id"])
    assert (got["silenced_at"], got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == (
        None, None, 3, None,
    )


async def test_another_tenant_cant_silence_or_change_a_rule():
    rule = _rule()
    await storage.save_alert_rule(rule)
    owner = get_tenant_id()

    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    try:
        assert await storage.get_alert_rule(rule["id"]) is None
        assert not await storage.update_alert_rule(
            rule["id"], {"silenced_at": "now", "silenced_until": "later", "for_minutes": 60, "clear_threshold": 9.0},
        )
    finally:
        set_tenant_id(owner)

    got = await storage.get_alert_rule(rule["id"])
    assert (got["silenced_at"], got.get("silenced_until"), got.get("for_minutes"), got.get("clear_threshold")) == (
        None, None, 0, None,
    )
