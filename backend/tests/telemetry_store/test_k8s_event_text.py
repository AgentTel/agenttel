"""A k8s Event's message text is never kept as the event: only its object, reason, type and count are.

An Event's message can hold anything a probe or a controller prints, image and secret names among them, so the k8s
events tables have no column for it and no read returns it. Each case runs on every store (memory, Postgres,
ClickHouse).
"""

from __future__ import annotations

from agenttel_server.models.telemetry_store import K8sEvent
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.test_k8s_telemetry_schema import TABLES, _revision, _scratch_schema, _sql

TEXT_COLUMNS = {"message", "note"}


async def _pg_columns(conn, schema_name: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = $1 AND table_name = 'k8s_events'",
        schema_name,
    )
    return {r["column_name"] for r in rows}


async def test_the_events_tables_have_no_text_column(each_store, request):  # noqa: F811
    assert not TEXT_COLUMNS & set(K8sEvent.model_fields)
    kind = request.node.callspec.params["each_store"]
    if kind == "postgres":
        pg = request.getfixturevalue("_pg_storage")
        async with _scratch_schema(pg) as (conn, name):
            await conn.execute(_PG_SCHEMA)
            bootstrap = await _pg_columns(conn, name)
        async with _scratch_schema(pg) as (conn, name):
            for statement in _sql(_revision(TABLES["k8s_events"]), "upgrade"):
                await conn.execute(statement)
            upgraded = await _pg_columns(conn, name)
        assert {"uid", "reason", "type", "count"} <= bootstrap
        assert bootstrap == upgraded
        assert not TEXT_COLUMNS & bootstrap
    elif kind == "clickhouse":
        rows = (await each_store._admin.query(
            "SELECT name FROM system.columns WHERE database = {db:String} AND table = 'k8s_events'",
            parameters={"db": each_store._database},
        )).result_rows
        columns = {name for (name,) in rows}
        assert {"uid", "reason", "type", "count"} <= columns
        assert not TEXT_COLUMNS & columns
