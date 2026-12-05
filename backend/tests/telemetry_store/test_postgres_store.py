"""What only the Postgres telemetry store does: the background SLI index and rows written before it."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import os
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agenttel_server.models.telemetry_store import OperationKey, SpanQuery, SpanRecord, TraceQuery
from agenttel_server.platform.telemetry_store import postgres
from agenttel_server.platform.telemetry_store.base import TelemetryQueryLimitError
from agenttel_server.platform.telemetry_store.postgres import (
    _ENTRY_KEYS_SQL,
    LOOKUP_TIMEOUT_MS,
    SLI_ENTRY_INDEX,
    SLI_INDEX,
    SLI_INDEX_LOCK_KEY,
    SPAN_ERRORS_INDEX,
    PostgresTelemetryStore,
)
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to


async def _index_valid(pg) -> bool | None:
    async with pg.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = $1",
            SLI_INDEX,
        )


async def test_a_lookup_stops_at_its_time_limit_and_leaves_the_connection_as_it_was(_pg_storage, monkeypatch):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    async with store._lookup_conn() as conn:
        assert await conn.fetchval("SHOW statement_timeout") == f"{LOOKUP_TIMEOUT_MS // 1000}s"

    monkeypatch.setattr("agenttel_server.platform.telemetry_store.postgres.LOOKUP_TIMEOUT_MS", 50)
    started = time.perf_counter()
    with pytest.raises(TelemetryQueryLimitError):
        async with store._lookup_conn() as conn:
            await conn.fetch("SELECT pg_sleep(5)")
    assert time.perf_counter() - started < 3

    async with _pg_storage.pool.acquire() as conn:
        assert await conn.fetchval("SHOW statement_timeout") == "0"


@pytest.mark.parametrize(("find", "query", "budget", "timeout_ms"), [
    ("find_traces", TraceQuery(), None, None),
    ("find_spans", SpanQuery(), None, None),
    ("find_spans", SpanQuery(), 5, 5000),  # a drill-down's: its own budget, not the lookup limit
])
async def test_trace_and_span_lookups_run_under_the_time_limit(_pg_storage, find, query, budget, timeout_ms):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    seen: list[tuple[str, int | None]] = []
    original = store._lookup_conn

    def spying(timeout_ms=None):
        seen.append((find, timeout_ms))
        return original(timeout_ms)

    store._lookup_conn = spying
    asked = {"budget": budget} if budget is not None else {}
    assert await getattr(store, find)("no-such-tenant", query, **asked) == []
    assert seen == [(find, timeout_ms)]


@pytest.mark.parametrize("lookup", [True, False], ids=["a drill-down's", "a chart's or an agent's"])
async def test_a_drill_downs_series_read_runs_under_the_lookup_limit(_pg_storage, monkeypatch, lookup):
    """A drill-down's sli_series (lookup=True) reads its cells under the lookup limit, as sli_breakdown
    does; the charts' and the agents' reads keep the pool's own."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    limits: list[str] = []
    original = store._cells

    async def cells(conn, *args, **kwargs):
        limits.append(await conn.fetchval("SHOW statement_timeout"))
        return await original(conn, *args, **kwargs)

    monkeypatch.setattr(store, "_cells", cells)
    now = datetime.now(timezone.utc)

    await store.sli_series(
        "no-such-tenant", [OperationKey("svc", None)], now - HOUR, now, MINUTE, lookup=lookup, now=now,
    )

    assert limits == [f"{LOOKUP_TIMEOUT_MS // 1000}s" if lookup else "0"]
    async with _pg_storage.pool.acquire() as conn:
        assert await conn.fetchval("SHOW statement_timeout") == "0"


async def test_the_sli_index_is_built_once_and_rebuilt_when_invalid(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    assert await _index_valid(_pg_storage) is True
    await store.ensure_sli_index()  # idempotent
    assert await _index_valid(_pg_storage) is True

    # A CREATE INDEX CONCURRENTLY that fails part-way leaves an invalid index.
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = $1::regclass", SLI_INDEX,
        )
    assert await _index_valid(_pg_storage) is False
    await store.ensure_sli_index()
    assert await _index_valid(_pg_storage) is True


async def test_the_sli_index_matches_the_sli_query(_pg_storage):
    """The index leads with the SLI query's equality filters, then its time range.

    A structural check: whether the planner picks it depends on table statistics.
    """
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    async with _pg_storage.pool.acquire() as conn:
        definition = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", SLI_INDEX)
    assert definition.endswith("(tenant_id, service_name, operation_name, recorded_at)")


async def test_writes_keep_working_while_the_index_builds(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    spans = [
        SpanRecord(trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name="svc",
                   operation_name="op", start_time=now - timedelta(milliseconds=5), end_time=now,
                   duration_ms=5.0)
        for _ in range(50)
    ]
    await asyncio.gather(store.ensure_sli_index(), store.write_spans(tenant, spans))
    assert len(await store.get_trace(tenant, spans[0].trace_id)) == 1


async def test_rows_written_before_the_store_still_count(_pg_storage):
    """Old rows have no is_error or sample_weight: status_code = 2 means error, weight is 1."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    when = (base + timedelta(seconds=30)).isoformat()
    async with _pg_storage.pool.acquire() as conn:
        for status in (2, 1):
            await conn.execute(
                """INSERT INTO spans (id, tenant_id, trace_id, service_name, operation_name, span_kind,
                       status_code, start_time, end_time, duration_ms, attributes, events, recorded_at)
                   VALUES ($1, $2, $3, 'svc', 'op', 'SERVER', $4, '', '', 40.0, '{}', '[]', $5)""",
                uuid.uuid4().hex, tenant, uuid.uuid4().hex, status, when,
            )
    key = OperationKey("svc", "op")
    [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets
    assert (bucket.total, bucket.errors) == (2.0, 1.0)


def _old_span(tenant_end: datetime, trace: str) -> SpanRecord:
    return SpanRecord(
        trace_id=trace, span_id=uuid.uuid4().hex[:16], service_name="svc", operation_name="op",
        start_time=tenant_end - timedelta(milliseconds=5), end_time=tenant_end, duration_ms=5.0,
    )


async def test_retention_deletes_in_batches(_pg_storage, monkeypatch):
    from agenttel_server.models.telemetry_store import RetentionSettings
    from agenttel_server.platform.telemetry_store import postgres as pg_store

    monkeypatch.setattr(pg_store, "RETENTION_BATCH_ROWS", 2)
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant, now = f"test_{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    old_trace, fresh_trace = uuid.uuid4().hex, uuid.uuid4().hex
    await store.write_spans(tenant, [_old_span(now - timedelta(days=9), old_trace) for _ in range(5)])
    await store.write_spans(tenant, [_old_span(now - timedelta(hours=1), fresh_trace)])

    batches = []
    real = store._delete_before

    async def counting(table, cutoff):
        deleted = await real(table, cutoff)
        batches.append((table, deleted))
        return deleted

    monkeypatch.setattr(store, "_delete_before", counting)
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=30))
    assert await store.get_trace(tenant, old_trace) == []
    assert len(await store.get_trace(tenant, fresh_trace)) == 1
    assert dict(batches)["spans"] >= 5  # in batches of 2: three statements, not one


async def test_the_retention_run_leaves_no_row_past_the_setting(_pg_storage):
    """What the setting says is what stays in the tables, whenever the rows were written: rows written
    while the retention was longer, and rows written after it was lowered, are gone after the next run,
    and every read inside the retention answers as it did. The tables are plain ones (no TimescaleDB,
    so no chunks): the run's DELETE is all there is."""
    from agenttel_server.models.telemetry_store import (
        LogQuery,
        LogRecord,
        MetricPoint,
        RetentionSettings,
    )

    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant, now = f"test_{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    kept = [now - timedelta(days=6), now - timedelta(days=2), now - timedelta(hours=1)]

    async def write(when: datetime) -> str:
        trace = uuid.uuid4().hex
        await store.write_spans(tenant, [_old_span(when, trace)])
        await store.write_metric_points(tenant, [MetricPoint(
            service_name="svc", operation_name="op", metric_name="m", timestamp=when, value=1.0,
        )])
        await store.write_logs(tenant, [LogRecord(timestamp=when, service_name="svc", body=trace)])
        return trace

    await store.apply_retention(RetentionSettings(raw_days=30, log_days=30))
    traces = {when: await write(when) for when in [now - timedelta(days=20), now - timedelta(days=12), *kept]}
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=7))
    await write(now - timedelta(days=9))  # written after the change, already past it

    async def reads():
        week = {"start": now - timedelta(days=7), "end": now}
        return (
            [await store.get_trace(tenant, traces[when]) for when in kept],
            await store.find_spans(tenant, SpanQuery(**week)),
            await store.metric_series(tenant, "svc", "op", "m", week["start"], now, HOUR, now=now),
            await store.search_logs(tenant, LogQuery(**week)),
        )

    before = await reads()
    assert [len(trace) for trace in before[0]] == [1, 1, 1] and len(before[1]) == len(before[3]) == 3
    await store.apply_retention(RetentionSettings(raw_days=7, log_days=7))  # the next run

    cutoff = now - timedelta(days=7)
    async with _pg_storage.pool.acquire() as conn:
        for table in ("spans", "metrics_timeseries", "telemetry_events"):
            left = await conn.fetchval(
                f"SELECT count(*) FROM {table} WHERE tenant_id = $1 AND recorded_at::timestamptz < $2",  # noqa: S608
                tenant, cutoff,
            )
            assert left == 0, table
    assert await reads() == before


async def test_a_table_the_retention_run_cant_clean_stops_no_other(_pg_storage, monkeypatch):
    """Each table is cleaned whatever another did: spans failing leaves metric points and telemetry
    events cleaned, and the run raises at the end naming spans, for the pass to try again, with the kind
    of store error it met (counted as any other call's)."""
    from agenttel_server.models.telemetry_store import LogRecord, MetricPoint, RetentionSettings
    from agenttel_server.platform.telemetry_store import base

    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant, old = f"test_{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc) - timedelta(days=20)
    await store.write_spans(tenant, [_old_span(old, uuid.uuid4().hex)])
    await store.write_metric_points(tenant, [MetricPoint(
        service_name="svc", operation_name="op", metric_name="m", timestamp=old, value=1.0,
    )])
    await store.write_logs(tenant, [LogRecord(timestamp=old, service_name="svc", body="old")])
    delete_before = store._delete_before

    async def spans_fail(table: str, cutoff: str) -> int:
        if table == "spans":  # as _conn reports a connection lost mid-delete
            raise base.TelemetryStoreUnavailableError("Postgres unavailable: injected")
        return await delete_before(table, cutoff)

    monkeypatch.setattr(store, "_delete_before", spans_fail)
    with pytest.raises(Exception) as raised:  # which one is checked below
        await store.apply_retention(RetentionSettings(raw_days=7, log_days=7))

    async with _pg_storage.pool.acquire() as conn:
        left = {
            table: await conn.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id = $1", tenant)  # noqa: S608
            for table in ("spans", "metrics_timeseries", "telemetry_events")
        }
    assert left == {"spans": 1, "metrics_timeseries": 0, "telemetry_events": 0}
    assert isinstance(raised.value, base.TelemetryRetentionError) and raised.value.failed == ["spans"]
    assert raised.value.kinds == ["unavailable"]


async def test_search_logs_returns_the_newest_rows_up_to_the_limit(_pg_storage):
    from agenttel_server.models.telemetry_store import LogQuery, LogRecord

    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant, now = f"test_{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    await store.write_logs(tenant, [
        LogRecord(timestamp=now - timedelta(seconds=i), service_name="svc", body=f"log {i}") for i in range(30)
    ])
    records = await store.search_logs(tenant, LogQuery(limit=5))
    assert [r.body for r in records] == [f"log {i}" for i in range(5)]


async def test_sampling_weights_keep_double_precision(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    end = floor_to(datetime.now(timezone.utc) - timedelta(hours=1), MINUTE)
    weight = 2**56 / (2**56 - 0x5 * 2**52)  # ot=th:5, 1.4545...: not exact in float32
    span = _old_span(end, uuid.uuid4().hex).model_copy(update={"sample_weight": weight})
    await store.write_spans(tenant, [span])
    key = OperationKey("svc", "op")
    [bucket] = (await store.sli_series(tenant, [key], end, end + MINUTE, MINUTE))[key].buckets
    assert bucket.total == weight


async def test_history_starts_inside_retention_even_before_the_old_spans_are_deleted(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(hours=1)
    for end in (now - timedelta(days=8), fresh):
        await store.write_spans(tenant, [SpanRecord(
            trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="",
            service_name="svc", operation_name="op", start_time=end, end_time=end, duration_ms=1.0,
            attributes={}, resource_attributes={},
        )])

    assert await store.history_start(tenant) == fresh


async def test_the_entry_lookup_uses_its_own_index(_pg_storage):
    """Every SLI read asks this. Off idx_spans_sli it read every call out of a key with no deciding
    span, about a second per million. So: enough rows for the planner to choose, as analyzed, on the
    real table with all its indexes, for every shape of key: a named operation and a whole service,
    with deciding spans and without. Only deciding spans are in the index, and only they're found: a
    scheduled job's runs (INTERNAL roots) aren't. Rolled back, so no other test sees them."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    async with _pg_storage.pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute(
                """INSERT INTO spans (id, tenant_id, trace_id, parent_span_id, service_name, operation_name, span_kind,
                                      status_code, start_time, end_time, duration_ms, recorded_at, is_error, sample_weight)
                   SELECT $1 || g, $1, 'x', CASE WHEN g % 10 = 1 THEN '' ELSE 'p' END,
                          CASE WHEN g % 10 = 2 THEN 'worker' ELSE 'svc' END,
                          CASE g % 10 WHEN 0 THEN 'served' WHEN 1 THEN 'nightly' WHEN 2 THEN 'poll' ELSE 'calls' END,
                          CASE g % 10 WHEN 0 THEN 'SERVER' WHEN 1 THEN 'INTERNAL' WHEN 2 THEN 'INTERNAL' ELSE 'CLIENT' END,
                          1, '2026-06-01', '2026-06-01', 5.0, '2026-06-01', false, 1.0
                   FROM generate_series(1, 20000) g""",
                tenant,
            )
            await conn.execute("ANALYZE spans")
            plans = {
                shape: "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN {_ENTRY_KEYS_SQL}", tenant, *args, "2026-01-01"))
                for shape, args in {
                    "operations with and without": (["svc", "svc", "svc"], ["served", "calls", "nightly"], []),
                    "services with and without": ([], [], ["svc", "worker"]),
                }.items()
            }
            found = await conn.fetch(
                _ENTRY_KEYS_SQL, tenant, ["svc", "svc", "svc"], ["served", "calls", "nightly"], ["svc", "worker", "none"], "2026-01-01",
            )
            definition = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", SLI_ENTRY_INDEX)
        finally:
            await transaction.rollback()
    for shape, plan in plans.items():
        assert SLI_ENTRY_INDEX in plan, (shape, plan)
        assert "Seq Scan on spans" not in plan, (shape, plan)
    assert sorted((row["service_name"], row["operation_name"] or "") for row in found) == [("svc", ""), ("svc", "served")]
    assert "parent_span_id" not in definition  # deciding spans only: a missing parent decides nothing


async def test_an_operations_newest_failures_walk_the_errors_index(_pg_storage):
    """A drill-down lists an operation's newest failures over a bar. Off idx_spans_sli that walked back
    through every request from the range's end: a hundred read for each one listed, at 1% failing. The
    errors index holds failures alone. Enough rows for the planner to choose, as analyzed, on the real
    table with all its indexes; rolled back, so no other test sees them."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    end = floor_to(datetime.now(timezone.utc), MINUTE)
    async with _pg_storage.pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            await conn.execute(
                """INSERT INTO spans (id, tenant_id, trace_id, parent_span_id, service_name, operation_name, span_kind,
                                      status_code, start_time, end_time, duration_ms, recorded_at, is_error, sample_weight)
                   SELECT $1 || g, $1, md5(g::text), '', 'svc', CASE WHEN g % 2 = 0 THEN 'pay' ELSE 'refund' END,
                          'SERVER', 1, t, t, 5.0, t, g % 100 = 0, 1.0
                   FROM generate_series(1, 20000) g,
                        LATERAL (SELECT to_char($2::timestamptz - g * interval '1 second', 'YYYY-MM-DD"T"HH24:MI:SS')
                                        || '+00:00' AS t) AS at""",
                tenant, end,
            )
            await conn.execute("ANALYZE spans")
            query = SpanQuery(service_name="svc", operation_name="pay", errors_only=True, limit=20)
            sql, params = postgres._find_spans_sql(tenant, query, end - timedelta(hours=6), end)
            plan = "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN {sql}", *params))
            found = await conn.fetch(sql, *params)
            definition = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", SPAN_ERRORS_INDEX)
        finally:
            await transaction.rollback()
    assert SPAN_ERRORS_INDEX in plan and "Seq Scan on spans" not in plan, plan
    assert [row["id"] for row in found] == [f"{tenant}{g}" for g in range(100, 2100, 100)]  # the newest 20 failures
    assert definition.endswith("WHERE COALESCE(is_error, (status_code = 2))")


BACKEND = Path(postgres.__file__).parents[3]


def _migration_017():
    spec = importlib.util.spec_from_file_location("alembic_017", BACKEND / "alembic" / "versions" / "017_span_errors_index.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_alembic_builds_the_errors_index_the_store_builds():
    """Word for word, so on a database that runs Alembic the store finds it there, and the planner can use
    it for the lookup's condition; under the store's own lock on its index builds."""
    migration = _migration_017()

    built = f"{SPAN_ERRORS_INDEX} {postgres._SLI_INDEXES[SPAN_ERRORS_INDEX]}"
    assert built == migration._INDEX
    assert built.endswith(f"WHERE {postgres._IS_ERROR_SQL}")
    assert migration._LOCK_KEY == SLI_INDEX_LOCK_KEY


class _MigrationConnection:
    """What a migration's upgrade() asks of Alembic (``op``, its bind and its context), on one connection of
    the test's: the migration runs in a thread, as it's synchronous, and its statements on the test's loop.
    ``before`` is called with each statement before it runs."""

    def __init__(self, conn, before=lambda sql: None) -> None:
        self.conn, self.before, self.loop, self.statements = conn, before, asyncio.get_running_loop(), []

    def _run(self, call, sql: str):
        self.before(sql)
        self.statements.append(sql)
        return asyncio.run_coroutine_threadsafe(call(sql), self.loop).result()

    # op.get_bind().execute(sa.text(...)).scalar(): the migration's queries
    def execute(self, clause):
        value = self._run(self.conn.fetchval, str(clause))
        return SimpleNamespace(scalar=lambda: value)

    def as_op(self) -> SimpleNamespace:
        return SimpleNamespace(
            get_bind=lambda: self,
            get_context=lambda: SimpleNamespace(autocommit_block=contextlib.nullcontext),  # asyncpg commits each one
            execute=lambda sql: self._run(self.conn.execute, sql),  # its DDL, on the simple protocol as Alembic's
        )


async def _upgrade_017(monkeypatch, connection: _MigrationConnection) -> None:
    migration = _migration_017()
    monkeypatch.setattr(migration, "op", connection.as_op())
    monkeypatch.setattr(migration, "context", SimpleNamespace(is_offline_mode=lambda: False))
    monkeypatch.setattr(migration, "_LOCK_RETRY_SECONDS", 0.05)
    await asyncio.to_thread(migration.upgrade)


async def _errors_index_valid(conn) -> bool | None:
    return await conn.fetchval(
        "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = $1",
        SPAN_ERRORS_INDEX,
    )


async def test_alembic_017_builds_under_the_stores_lock(_pg_storage, monkeypatch):
    """A process starting while the migration builds finds the lock taken, and looks again later, rather than
    find the index invalid mid-build and build it a second time. And the migration builds only once the
    store's own build has let go of the lock, tried each time, never waited on in a statement."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    seen_by_the_store: list[bool] = []
    loop = asyncio.get_running_loop()

    def a_process_starts(sql: str) -> None:
        if sql.startswith("CREATE INDEX"):
            seen_by_the_store.append(asyncio.run_coroutine_threadsafe(store.ensure_sli_index(), loop).result())

    async with _pg_storage.pool.acquire() as holder, _pg_storage.pool.acquire() as conn:
        connection = _MigrationConnection(conn, before=a_process_starts)
        assert await holder.fetchval("SELECT pg_try_advisory_lock($1)", SLI_INDEX_LOCK_KEY)  # the store, building
        try:
            migrating = asyncio.create_task(_upgrade_017(monkeypatch, connection))
            await asyncio.sleep(0.5)
            assert not migrating.done()
            assert not any("INDEX" in sql for sql in connection.statements), connection.statements
        finally:
            await holder.execute("SELECT pg_advisory_unlock($1)", SLI_INDEX_LOCK_KEY)
        await asyncio.wait_for(migrating, timeout=10)
        assert await holder.fetchval("SELECT pg_try_advisory_lock($1)", SLI_INDEX_LOCK_KEY)  # given back
        await holder.execute("SELECT pg_advisory_unlock($1)", SLI_INDEX_LOCK_KEY)

    assert seen_by_the_store == [False]
    assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {SPAN_ERRORS_INDEX} ON spans" in "\n".join(connection.statements)


async def test_alembic_017_rebuilds_an_index_a_build_left_invalid(_pg_storage, monkeypatch):
    """A build cut short (a timeout, a Ctrl-C) leaves an invalid index. IF NOT EXISTS would keep it and the
    revision would be stamped, with the planner never using it: the migration rebuilds it."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute("UPDATE pg_index SET indisvalid = false WHERE indexrelid = $1::regclass", SPAN_ERRORS_INDEX)
        assert await _errors_index_valid(conn) is False
        connection = _MigrationConnection(conn)
        try:
            await _upgrade_017(monkeypatch, connection)
            assert await _errors_index_valid(conn) is True
        finally:
            await store.ensure_sli_index()  # valid again, whatever happened
    assert f"REINDEX INDEX CONCURRENTLY {SPAN_ERRORS_INDEX}" in connection.statements


def test_alembic_017_previews_its_sql_offline():
    """`alembic upgrade --sql`, which the migration guide runs first, can't look at the database: the
    migration prints its CREATE rather than fail on a bind that isn't there."""
    result = subprocess.run(
        [sys.executable, "-c", "from alembic.config import main; main(argv=['upgrade', '016:017', '--sql'])"],
        cwd=BACKEND,
        env={
            **{k: v for k, v in os.environ.items() if k != "DATABASE_PASSWORD_FILE"},
            "DATABASE_URL": "postgresql://agenttel@postgres:5432/agenttel",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_migration_017()._INDEX}" in result.stdout, result.stdout


async def test_a_read_answers_the_same_before_the_entry_index_is_built(_pg_storage):
    """It builds in the background on upgrade, and that mustn't change a figure."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    end = now - timedelta(hours=1)
    key = OperationKey("svc", "op")
    await store.write_spans(tenant, [
        SpanRecord(trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="p", service_name="svc",
                   operation_name="op", start_time=end, end_time=end, duration_ms=5.0, span_kind=kind, sample_weight=weight)
        for kind, weight in (("SERVER", 3.0), ("CLIENT", 5.0))
    ])
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")

    assert (await store.sli_window(tenant, [key], now - timedelta(days=1), now))[key].total == 3.0


async def _entry_index_valid(pg) -> bool | None:
    async with pg.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = $1",
            SLI_ENTRY_INDEX,
        )


async def test_a_failed_index_build_is_tried_again_without_a_restart(_pg_storage, monkeypatch):
    """A build that fails, as one cut off by a Postgres restart does, left the index invalid until the
    backend next started: every SLI read ran without it meanwhile. It's tried again, after a wait."""
    monkeypatch.setattr(postgres, "SLI_INDEX_RETRY_SECONDS", (0.01,), raising=False)
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")
    tries = 0
    build = store.ensure_sli_index

    async def failing_once() -> bool:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise OSError("the server closed the connection during index validation")
        return await build()

    store.ensure_sli_index = failing_once
    await asyncio.wait_for(store._ensure_sli_index_logged(), timeout=30)

    assert tries == 2
    assert await _entry_index_valid(_pg_storage) is True


async def test_a_process_that_finds_another_building_looks_again(_pg_storage, monkeypatch):
    """Another process holding the build lock may fail too, or stop: this one checks again, and builds
    what's still missing once the lock is free."""
    monkeypatch.setattr(postgres, "SLI_INDEX_RETRY_SECONDS", (0.05,), raising=False)
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")
    async with _pg_storage.pool.acquire() as other:
        assert await other.fetchval("SELECT pg_try_advisory_lock($1)", postgres.SLI_INDEX_LOCK_KEY)
        building = asyncio.create_task(store._ensure_sli_index_logged())
        await asyncio.sleep(0.3)
        assert not building.done()  # still waiting its turn
        await other.execute("SELECT pg_advisory_unlock($1)", postgres.SLI_INDEX_LOCK_KEY)
        await asyncio.wait_for(building, timeout=30)

    assert await _entry_index_valid(_pg_storage) is True


async def test_the_entry_lookup_stops_at_the_lookup_time_limit(_pg_storage, monkeypatch):
    """Without its index the lookup reads every call out of a key with none: 50 s for a million in
    review. It stops at the lookup limit, and the read reads as too costly, so the agents keep the
    budgets they last saved rather than wait on it."""
    monkeypatch.setattr(postgres, "LOOKUP_TIMEOUT_MS", 50)
    monkeypatch.setattr(
        postgres, "_ENTRY_KEYS_SQL", f"SELECT q.* FROM ({postgres._ENTRY_KEYS_SQL}) AS q, (SELECT pg_sleep(5)) AS slow",
    )
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    now = datetime.now(timezone.utc)
    key = OperationKey("svc", "op")

    started = time.perf_counter()
    with pytest.raises(TelemetryQueryLimitError):
        await store.sli_window(f"test_{uuid.uuid4().hex[:8]}", [key], now - timedelta(days=1), now)
    assert time.perf_counter() - started < 3

    async with _pg_storage.pool.acquire() as conn:
        assert await conn.fetchval("SHOW statement_timeout") == "0"


async def _build_backend(conn) -> int | None:
    """The backend running the entry index's build, if any."""
    return await conn.fetchval(
        "SELECT pid FROM pg_stat_activity WHERE query LIKE 'CREATE INDEX CONCURRENTLY%' AND query LIKE $1",
        f"%{SLI_ENTRY_INDEX}%",
    )


async def test_a_build_whose_process_dies_stops_rather_than_hold_spans(_pg_storage):
    """A backend killed while its build waits (SIGKILL, out of memory, a stop past its grace) left the
    build running in Postgres, holding its lock on spans: the restarted backend's schema step queued
    behind it, ingest's inserts behind that, and the API stayed down until the build ended. Postgres
    now stops a build whose client is gone, leaving the index invalid for the retry to rebuild."""
    import asyncpg

    url = _pg_storage._database_url
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")
    older = await asyncpg.connect(url)  # a query older than the build, which it waits for
    dying = await asyncpg.connect(url)  # the killed process's connection
    store = PostgresTelemetryStore(_pg_storage, build_index=False)

    @asynccontextmanager
    async def on_the_dying_connection():
        yield dying

    store._conn = on_the_dying_connection
    pid = None
    try:
        snapshot = older.transaction(isolation="repeatable_read")
        await snapshot.start()
        await older.fetchval("SELECT 1")
        building = asyncio.create_task(store.ensure_sli_index())
        async with _pg_storage.pool.acquire() as conn:
            for _ in range(200):
                if pid := await _build_backend(conn):
                    break
                await asyncio.sleep(0.05)
            assert pid, "the build never started"
            await asyncio.sleep(0.5)
            dying.terminate()  # the socket closes, with no goodbye: as a killed process's does
            with contextlib.suppress(Exception):
                await building
            for _ in range(150):
                if not await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid):
                    break
                await asyncio.sleep(0.1)
            still_running = await conn.fetchval("SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid)
            if still_running:
                await conn.execute("SELECT pg_terminate_backend($1)", pid)
        assert not still_running, "the build kept running with its client gone"
        assert await _entry_index_valid(_pg_storage) is False
    finally:
        await older.close()
        if not dying.is_closed():
            await dying.close()
    await PostgresTelemetryStore(_pg_storage, build_index=False).ensure_sli_index()
    assert await _entry_index_valid(_pg_storage) is True


async def test_a_build_leaves_its_connection_as_it_was(_pg_storage):
    """Its client check is for the build alone: a pooled connection goes back without it."""
    import asyncpg

    conn = await asyncpg.connect(_pg_storage._database_url)
    store = PostgresTelemetryStore(_pg_storage, build_index=False)

    @asynccontextmanager
    async def on_this_connection():
        yield conn

    store._conn = on_this_connection
    try:
        async with _pg_storage.pool.acquire() as other:
            await other.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")
        assert await store.ensure_sli_index() is True
        assert await conn.fetchval("SHOW client_connection_check_interval") == "0"
    finally:
        await conn.close()


async def test_a_rebuild_drops_what_an_interrupted_rebuild_left(_pg_storage):
    """A REINDEX CONCURRENTLY cut off (a Postgres restart, the backend killed) leaves an invalid copy,
    <index>_ccnew. The next rebuild made another and left it there for good, and one cut off once it
    was ready went on being updated by every write. It's dropped, concurrently, before rebuilding, and
    only an invalid one of that name."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        SpanRecord(trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name="svc", operation_name="op",
                   start_time=now, end_time=now, duration_ms=5.0, span_kind="SERVER")
        for _ in range(2)
    ])
    leftover, valid = f"{SLI_ENTRY_INDEX}_ccnew", f"{SLI_ENTRY_INDEX}_ccnew1"
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(f"DROP INDEX IF EXISTS {SLI_ENTRY_INDEX}")
        # A build that fails leaves its index invalid, as a cut-off REINDEX leaves its copy: this one
        # divides by zero on the spans just written.
        with contextlib.suppress(Exception):
            await conn.execute(f"CREATE INDEX CONCURRENTLY {leftover} ON spans ((1 / (duration_ms - 5.0)))")
        assert await conn.fetchval(
            "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = $1", leftover,
        ) is False
        await conn.execute(f"CREATE INDEX {valid} ON spans (tenant_id) WHERE false")  # valid: not a leftover
    try:
        assert await store.ensure_sli_index() is True

        async with _pg_storage.pool.acquire() as conn:
            names = {row["relname"] for row in await conn.fetch(
                "SELECT relname FROM pg_class WHERE starts_with(relname, $1)", SLI_ENTRY_INDEX,
            )}
        assert names == {SLI_ENTRY_INDEX, valid}
        assert await _entry_index_valid(_pg_storage) is True
    finally:
        async with _pg_storage.pool.acquire() as conn:
            await conn.execute(f"DROP INDEX IF EXISTS {leftover}, {valid}")


async def test_a_rebuild_drops_the_old_index_an_interrupted_rebuild_left(_pg_storage):
    """A REINDEX CONCURRENTLY cut off after its swap, while it waits for readers of spans (pg_dump, say)
    before marking the old index dead, leaves that old index as <index>_ccold: invalid, and still ready,
    so every write to spans goes on updating it. The index itself reads valid, so nothing looked again.
    It's dropped, concurrently, at the next start, and only an invalid one of that name."""
    import asyncpg

    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    await store.write_spans(tenant, [
        SpanRecord(trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name="svc", operation_name="op",
                   start_time=now, end_time=now, duration_ms=5.0, span_kind="SERVER")
        for _ in range(2)
    ])
    assert await store.ensure_sli_index() is True
    leftover, valid = f"{SLI_ENTRY_INDEX}_ccold", f"{SLI_ENTRY_INDEX}_ccold1"
    url = _pg_storage._database_url
    reader = await asyncpg.connect(url)
    rebuilding = await asyncpg.connect(url)
    reindex = None
    try:
        async with reader.transaction():
            # Holds spans until it ends, with no snapshot for the rebuild to wait on before its swap
            await reader.execute("LOCK TABLE spans IN ACCESS SHARE MODE")
            pid = rebuilding.get_server_pid()
            reindex = asyncio.create_task(rebuilding.execute(f"REINDEX INDEX CONCURRENTLY {SLI_ENTRY_INDEX}"))
            async with _pg_storage.pool.acquire() as conn:
                phase = None
                for _ in range(200):
                    phase = await conn.fetchval("SELECT phase FROM pg_stat_progress_create_index WHERE pid = $1", pid)
                    if phase == "waiting for readers before marking dead":
                        break
                    await asyncio.sleep(0.05)
                assert phase == "waiting for readers before marking dead"
                await conn.execute("SELECT pg_cancel_backend($1)", pid)  # as a restart or the backend's end does
            with pytest.raises(asyncpg.exceptions.QueryCanceledError):
                await reindex
        async with _pg_storage.pool.acquire() as conn:
            left = await conn.fetchrow(
                "SELECT i.indisvalid, i.indisready FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                "WHERE c.relname = $1",
                leftover,
            )
            await conn.execute(f"CREATE INDEX {valid} ON spans (tenant_id) WHERE false")  # valid: not a leftover
        assert (left["indisvalid"], left["indisready"]) == (False, True)
        assert await _entry_index_valid(_pg_storage) is True

        assert await store.ensure_sli_index() is True

        async with _pg_storage.pool.acquire() as conn:
            names = {row["relname"] for row in await conn.fetch(
                "SELECT relname FROM pg_class WHERE starts_with(relname, $1)", SLI_ENTRY_INDEX,
            )}
        assert names == {SLI_ENTRY_INDEX, valid}
        assert await _entry_index_valid(_pg_storage) is True
    finally:
        await reader.close()
        if reindex is not None and not reindex.done():
            rebuilding.terminate()
            with contextlib.suppress(Exception):
                await reindex
        if not rebuilding.is_closed():
            await rebuilding.close()
        async with _pg_storage.pool.acquire() as conn:
            await conn.execute(f"DROP INDEX IF EXISTS {leftover}, {valid}")
