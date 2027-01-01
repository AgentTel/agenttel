"""ClickHouse-only checks: SQL matching Python, users and limits, migrations, startup, retention.

The shared behavior is in test_contract.py, which runs against this store too.
"""

from __future__ import annotations

import asyncio
import itertools
import math
import random
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY

from agenttel_server import config
from agenttel_server.data.storage import storage
from agenttel_server.models.service import (
    ENTRY_ROOT_SPAN_KIND,
    NON_ENTRY_SPAN_KINDS,
    is_deciding_span,
    is_entry_span,
)
from agenttel_server.models.telemetry_store import (
    LogRecord,
    MetricPoint,
    OperationKey,
    RetentionSettings,
    SpanOrder,
    SpanQuery,
    SpanRecord,
)
from agenttel_server.platform.retention import retention_policy
from agenttel_server.platform.slo.windows import Counts, budget_remaining
from agenttel_server.platform.telemetry_store import base as store_base
from agenttel_server.platform.telemetry_store import histogram, telemetry_store
from agenttel_server.platform.telemetry_store.base import (
    DERIVE_PREFIXES,
    DERIVE_RESOURCE_KEYS,
    DRILL_SPANS_SECONDS,
    SPAN_COUNT_SECONDS,
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.k8s import (
    CLUSTER_KEY,
    K8S_WORKLOAD_KEYS,
    NAMESPACE_KEY,
    assemble_workloads,
)
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to

clickhouse_connect = pytest.importorskip("clickhouse_connect")

from agenttel_server.platform.telemetry_store.clickhouse import migrate, queries  # noqa: E402
from agenttel_server.platform.telemetry_store.clickhouse import store as ch_store  # noqa: E402
from agenttel_server.platform.telemetry_store.clickhouse.migrate import (  # noqa: E402
    INGEST_USER,
    READER_USER,
    MigrationError,
    run_migrations,
)
from tests.telemetry_store.conftest import ADMIN_USER, TEST_DATABASE, make_clickhouse_store  # noqa: E402
from tests.telemetry_store.status_cases import STATUS_CASES  # noqa: E402


def _tenant() -> str:
    return f"test_{uuid.uuid4().hex[:8]}"


async def _admin(clickhouse, database: str | None = TEST_DATABASE):
    url, password = clickhouse
    host, port = url.removeprefix("http://").split(":")
    return await clickhouse_connect.get_async_client(
        host=host, port=int(port), username=ADMIN_USER, password=password, database=database,
    )


async def _as_user(clickhouse, pg, username: str):
    from agenttel_server.platform.secrets_bootstrap import ensure_platform_secret

    url, _ = clickhouse
    host, port = url.removeprefix("http://").split(":")
    secret = ch_store.READER_PASSWORD_SECRET if username == READER_USER else ch_store.INGEST_PASSWORD_SECRET
    password = await ensure_platform_secret(pg.db, secret)
    return await clickhouse_connect.get_async_client(
        host=host, port=int(port), username=username, password=password, database=TEST_DATABASE,
    )


def _span(service: str, operation: str, end: datetime, duration_ms: float = 10.0, **extra) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=service,
        operation_name=operation, start_time=end - timedelta(milliseconds=duration_ms), end_time=end,
        duration_ms=duration_ms, **extra,
    )


# --- the SQL matches the Python -------------------------------------------------------


def _durations() -> list[float]:
    """About 10,000 durations: the bucket edges, the zero bucket and SLO thresholds with the floats either side."""
    rng = random.Random(7)
    values = [rng.lognormvariate(3, 2.5) for _ in range(9_900)]
    values += [0.0, 0.0005, 0.001, 0.0010001, 1.0, 2.0, 4.0, 1024.0, 2 ** (1 / 32), 2 ** (5 / 32)]
    values += [2.0**k for k in range(-9, 31)] + [rng.uniform(0, 0.002) for _ in range(50)]
    # Thresholds people set, and the floats either side: weight_above finds their bucket in Python.
    for threshold in (10.0, 50.0, 100.0, 200.0, 250.0, 300.0, 400.0, 500.0, 750.0, 1000.0, 1500.0, 2000.0, 5000.0):
        values += [math.nextafter(threshold, 0.0), threshold, math.nextafter(threshold, math.inf)]
    return values


async def test_the_bucket_function_matches_the_python_helper_on_10000_values(_clickhouse, clickhouse_store):
    values = _durations()
    admin = await _admin(_clickhouse)
    indexes: list[int] = []
    try:
        for i in range(0, len(values), 1000):  # one HTTP form field holds about a thousand
            [[chunk]] = (await admin.query(
                "SELECT arrayMap(x -> agenttel_latency_bucket(x), {v:Array(Float64)})",
                parameters={"v": values[i:i + 1000]},
            )).result_rows
            indexes.extend(chunk)
    finally:
        await admin.close()
    mismatches = [(v, i, histogram.bucket_index(v)) for v, i in zip(values, indexes) if i != histogram.bucket_index(v)]
    assert not mismatches, mismatches[:5]


def test_every_template_filters_on_the_tenant_first():
    for name, sql in queries.all_templates().items():
        where = sql.split("WHERE", 1)
        assert len(where) == 2, f"{name} has no WHERE"
        assert where[1].strip().startswith("tenant_id = {tenant_id:String}"), name


_TENANT_FILTER = "WHERE tenant_id = {tenant_id:String}"


def _reads_without_the_tenant(sql: str) -> list[str]:
    """Each table a template reads, in CTEs and subqueries too, whose FROM isn't followed at once by the
    tenant filter. A CTE the template names is read from inside it, where its own FROM is checked."""
    ctes = set(re.findall(r"(?:\bWITH|,)\s*(\w+)\s+AS\s*\(", sql))
    return [
        match.group(1) for match in re.finditer(r"\bFROM\s+(\w+)", sql)
        if match.group(1) not in ctes and not sql[match.end():].lstrip().startswith(_TENANT_FILTER)
    ]


def test_every_table_a_template_reads_is_filtered_on_the_tenant():
    """Not only the first WHERE: a CTE or a subquery reading another tenant's rows can rank, fold or count
    them into this tenant's answer."""
    reads = 0
    for name, sql in queries.all_templates().items():
        assert _reads_without_the_tenant(sql) == [], name
        reads += len(re.findall(r"\bFROM\s+\w+", sql))
    assert reads > len(queries.all_templates())  # some read a table more than once


def test_the_tenant_check_finds_a_read_without_the_filter():
    assert _reads_without_the_tenant(
        "SELECT a FROM spans WHERE tenant_id = {tenant_id:String} AND b IN (SELECT b FROM logs WHERE c = 1)",
    ) == ["logs"]
    assert _reads_without_the_tenant(
        "WITH r AS (SELECT a FROM spans WHERE tenant_id = {tenant_id:String}) SELECT a FROM r",
    ) == []
    assert _reads_without_the_tenant("WITH r AS (SELECT a FROM spans WHERE a = 1) SELECT a FROM r") == ["spans"]


def test_the_static_checks_see_every_template():
    """Every query the module holds is in all_templates(), so the checks above read all of them."""
    listed = set(queries.all_templates().values())
    for name, value in vars(queries).items():
        if name.isupper() and not name.startswith("_"):
            for sql in value.values() if isinstance(value, dict) else [value]:
                if isinstance(sql, str) and re.search(r"\b(SELECT|DELETE)\b", sql):
                    assert sql in listed, name


def test_templates_bind_every_value():
    for name, sql in queries.all_templates().items():
        assert "%s" not in sql and "{}" not in sql and "'{" not in sql, name


def test_op_latest_keeps_exactly_the_derive_prefixes_and_resource_keys():
    # The newest migration that says what the view keeps.
    sql = (migrate.MIGRATIONS_DIR / "0003_op_latest_without_capacity.sql").read_text()
    [group] = set(re.findall(r"\^agenttel\\\\\.\(([a-z|]+)\)\\\\\.", sql))
    assert {f"agenttel.{name}." for name in group.split("|")} == set(DERIVE_PREFIXES)
    [resource] = set(re.findall(r"k IN \(([^)]*)\)", sql))
    assert {k.strip(" '") for k in resource.split(",")} == set(DERIVE_RESOURCE_KEYS)


async def test_the_view_no_longer_keeps_capacity_attributes(_clickhouse, clickhouse_store):
    """Checks the table itself: reads filter by prefix, so they'd pass with the old view too."""
    tenant = _tenant()
    await clickhouse_store.write_spans(tenant, [_span(
        "svc", "op", datetime.now(timezone.utc) - timedelta(minutes=1),
        attributes={"agenttel.capacity.utilization": 0.97, "agenttel.baseline.latency_p99_ms": 100.0},
    )])
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT DISTINCT key FROM op_latest WHERE tenant_id = {tenant:String}", parameters={"tenant": tenant},
        )).result_rows
        definer = (await admin.query("SHOW CREATE TABLE op_latest_mv")).result_rows[0][0]
    finally:
        await admin.close()
    assert rows == [("agenttel.baseline.latency_p99_ms",)]
    assert "capacity" not in definer and "SQL SECURITY DEFINER" in definer  # the swap kept who it runs as


# --- users and limits -------------------------------------------------------


async def test_the_reader_reads_and_nothing_else(_clickhouse, _pg_storage, clickhouse_store):
    reader = await _as_user(_clickhouse, _pg_storage, READER_USER)
    try:
        await reader.query("SELECT count() FROM spans")
        for statement in ("INSERT INTO spans (tenant_id) VALUES ('x')", "DROP TABLE spans",
                          "ALTER TABLE spans DELETE WHERE 1"):
            with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
                await reader.command(statement)
        with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):  # over the profile's cap
            await reader.query("SELECT 1", settings={"max_memory_usage": 2_000_000_000})
        with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
            await reader.query("SELECT 1", settings={"readonly": 0})
    finally:
        await reader.close()


async def test_the_ingest_user_inserts_and_never_reads(_clickhouse, _pg_storage, clickhouse_store):
    writer = await _as_user(_clickhouse, _pg_storage, INGEST_USER)
    try:
        with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
            await writer.query("SELECT count() FROM spans")
        with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
            await writer.command("INSERT INTO sli_minute (tenant_id) VALUES ('x')")
    finally:
        await writer.close()


@pytest.mark.parametrize(("table", "columns", "values"), [
    ("k8s_metric_points", ["metric_name", "value"], ["metric", 1.0]),
    ("k8s_events", ["uid", "count"], ["u1", 1]),
])
async def test_the_ingest_user_inserts_k8s_rows_and_the_reader_reads_them(
    _clickhouse, _pg_storage, clickhouse_store, table, columns, values,
):
    """The table is one of the raw tables: the store's writer inserts into it, and its reader reads it."""
    assert table in migrate.RAW_TABLES
    writer = await _as_user(_clickhouse, _pg_storage, INGEST_USER)
    reader = await _as_user(_clickhouse, _pg_storage, READER_USER)
    tenant = _tenant()
    try:
        await writer.insert(
            table, [[tenant, datetime.now(timezone.utc), "app", *values]],
            column_names=["tenant_id", "timestamp", "object_name", *columns],
        )
        rows = (await reader.query(
            f"SELECT object_name FROM {table} WHERE tenant_id = {{tenant:String}}", parameters={"tenant": tenant},
        )).result_rows
        assert rows == [("app",)]
        with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
            await writer.query(f"SELECT count() FROM {table}")
    finally:
        await writer.close()
        await reader.close()


async def test_a_query_over_its_limit_is_a_limit_error(clickhouse_store):
    with pytest.raises(TelemetryQueryLimitError):
        await clickhouse_store._query("SELECT number FROM numbers(200000)", {})


# --- migrations -------------------------------------------------------------


@pytest.mark.parametrize("order", list(SpanOrder))
async def test_find_spans_under_the_readers_row_cap_however_many_spans_match(clickhouse_store, order):
    """100 traces of over 1000 spans each is more than the reader may read back as a whole."""
    tenant, end = f"t-{uuid.uuid4().hex[:8]}", datetime.now(timezone.utc)
    spans = [
        SpanRecord(
            trace_id=f"trace-{n % 100}", span_id=f"{n:016x}", service_name="svc", operation_name="op",
            start_time=end - timedelta(seconds=2), end_time=end - timedelta(seconds=1), duration_ms=1000.0 + n,
            is_error=True, status_code=2,
        )
        for n in range(migrate_reader_rows() + 1)
    ]
    await clickhouse_store.write_spans(tenant, spans)
    found = await clickhouse_store.find_spans(
        tenant, SpanQuery(service_name="svc", errors_only=True, min_duration_ms=1, order=order, limit=100),
    )
    assert len(found) == 100


def migrate_reader_rows() -> int:
    [cap] = re.findall(r"max_result_rows = (\d+)", migrate.READER_PROFILE_SETTINGS)
    return int(cap)


async def test_an_operations_newest_spans_are_read_backwards_from_its_end(clickhouse_store):
    """One operation's spans are a run of the sorting key, (tenant, service, operation, time): its newest are
    read from the run's end backwards, and the read stops at its LIMIT however long the range. The plain
    equality on the key in its template is what lets ClickHouse see that."""
    tenant, end = _tenant(), datetime.now(timezone.utc)
    await clickhouse_store.write_spans(tenant, [
        _span("svc", operation, end - timedelta(minutes=m), is_error=True, span_kind="SERVER")
        for m in range(1, 30) for operation in ("pay", "refund")
    ])
    params = {
        "tenant_id": tenant, "service": "svc", "operation": "pay",
        "start": ch_store._ts(end - timedelta(days=7)), "end": ch_store._ts(end),
        "entry_only": True, "errors_only": True, "min_duration_ms": None, "over_bucket": None, "weighted_only": True,
        "limit": 40,
    }
    plan = "\n".join(row[0] for row in await clickhouse_store._query(
        "EXPLAIN actions = 1" + queries.FIND_SPAN_KEYS[("newest", "operation")], params,
    ))
    assert re.search(r"Read ?type: InReverseOrder", plan, re.IGNORECASE), plan


def test_a_span_lookup_picks_its_spans_from_narrow_columns():
    """Its first read sorts and limits keys, never attribute maps or events; only its second reads whole rows."""
    narrow = {"duration_ms", "service_name", "operation_name", "timestamp", "trace_id", "span_id"}
    for name, sql in queries.FIND_SPAN_KEYS.items():
        [selected] = re.findall(r"SELECT (.*?)\s+FROM", sql, re.DOTALL)
        assert {column.strip() for column in selected.split(",")} <= narrow, name


def _primary_key_granules(plan: str) -> tuple[int, int]:
    """The granules EXPLAIN indexes = 1 says the sorting key leaves of those it looked at."""
    after = plan[plan.index("PrimaryKey"):]
    selected, total = re.search(r"Granules: (\d+)/(\d+)", after).groups()
    return int(selected), int(total)


async def test_a_span_lookup_reads_its_rows_by_their_place_in_the_sorting_key(_clickhouse, _pg_storage, monkeypatch):
    """Slowest first finds spans spread over the range. Their rows are then looked up by (service, operation,
    time), a granule each, not over the range from the oldest of them by trace id, which read the trace id
    index of every granule in it and each granule its false positives let through.

    On a database of its own: another test's rows of the same hours, in a granule whose tenants sort either side
    of this one's, would be one the sorting key can't leave out, and counted here."""
    clickhouse_store, database = await _own_store(_clickhouse, _pg_storage, "plan")
    try:
        await _plan_reads_a_granule_a_span(clickhouse_store, monkeypatch)
    finally:
        await _drop_database(_clickhouse, clickhouse_store, database)


async def _plan_reads_a_granule_a_span(clickhouse_store, monkeypatch) -> None:
    tenant, base = _tenant(), floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    slow = {4_000, 36_000}  # in the first granule of 8,192 rows and the last of five
    spans = [
        _span("svc", "op", base + timedelta(milliseconds=45 * i), 5_000.0 if i in slow else 10.0, span_kind="SERVER")
        for i in range(40_000)
    ]
    await clickhouse_store.write_spans(tenant, spans)
    asked: list[tuple[str, dict]] = []
    real = clickhouse_store._query

    async def spying(sql, params, *, settings=None):
        asked.append((sql, params))
        return await real(sql, params, settings=settings)

    monkeypatch.setattr(clickhouse_store, "_query", spying)
    found = await clickhouse_store.find_spans(tenant, SpanQuery(
        service_name="svc", operation_name="op", order=SpanOrder.SLOWEST, limit=2, start=base, end=base + HOUR,
    ))
    monkeypatch.setattr(clickhouse_store, "_query", real)
    [_, (rows_sql, rows_params)] = asked
    plan = "\n".join(row[0] for row in await clickhouse_store._query("EXPLAIN indexes = 1" + rows_sql, rows_params))

    assert {span.span_id for span in found} == {spans[i].span_id for i in slow}
    selected, total = _primary_key_granules(plan)
    assert selected <= len(slow) < 4 <= total, plan


async def test_raw_span_reads_run_behind_the_sli_reads(clickhouse_store, monkeypatch):
    """A drill-down's raw-span read runs on its own time and memory, at a lower priority than the SLI reads the
    agents and the charts make, which ClickHouse runs first: many drill-downs at once can't hold the agents up.
    Its lookup's second read gets what the first left of the budget. A lookup without a budget, as the Traces
    pages make, keeps the reader profile's settings."""
    tenant, now = _tenant(), datetime.now(timezone.utc)
    await clickhouse_store.write_spans(tenant, [_span("svc", "op", now - timedelta(minutes=1), is_error=True)])
    asked: list[tuple[str, dict | None]] = []
    real = clickhouse_store._query

    async def spying(sql, params, *, settings=None):
        asked.append((sql, settings))
        return await real(sql, params, settings=settings)

    monkeypatch.setattr(clickhouse_store, "_query", spying)
    key, query = OperationKey("svc", "op"), SpanQuery(service_name="svc", errors_only=True)
    await clickhouse_store.sli_series(tenant, [key], now - timedelta(hours=1), now, MINUTE, now=now)
    await clickhouse_store.sli_window(tenant, [key], now - timedelta(hours=1), now, now=now)
    sli = [settings for sql, settings in asked]
    asked.clear()
    assert len(await clickhouse_store.find_spans(tenant, query, now=now)) == 1
    plain = [settings for sql, settings in asked]
    asked.clear()
    assert len(await clickhouse_store.find_spans(tenant, query, now=now, budget=DRILL_SPANS_SECONDS)) == 1
    budgeted = [settings for sql, settings in asked]
    asked.clear()
    assert (await clickhouse_store.count_spans(tenant, query, now=now)).spans == 1
    [counted] = [settings for sql, settings in asked]

    assert len(sli) == 4 and all(settings == ch_store.SLI_SETTINGS for settings in sli)
    assert plain == [None, None]
    first, second = budgeted
    for settings in (first, second, counted):
        assert {k: v for k, v in settings.items() if k in ch_store.RAW_SPAN_SETTINGS} == ch_store.RAW_SPAN_SETTINGS
        assert settings["timeout_overflow_mode"] == "throw"
    assert 0 < second["max_execution_time"] <= first["max_execution_time"] <= DRILL_SPANS_SECONDS
    assert counted["max_execution_time"] == SPAN_COUNT_SECONDS
    assert ch_store.SLI_SETTINGS["priority"] < ch_store.RAW_SPAN_SETTINGS["priority"]


async def test_migrations_rerun_cleanly_and_concurrently(_clickhouse, _pg_storage, clickhouse_store):
    database = f"agenttel_mig_{uuid.uuid4().hex[:6]}"
    admin = await _admin(_clickhouse, None)
    other = await _admin(_clickhouse, None)
    try:
        kwargs = dict(database=database, admin_user=ADMIN_USER,
                      ingest_password="i" * 32, reader_password="r" * 32)
        first, second = await asyncio.gather(
            run_migrations(admin, _pg_storage.pool, **kwargs),
            run_migrations(other, _pg_storage.pool, **kwargs),
        )
        # One worker applied each file, the other found it done.
        assert sorted(first + second) == [
            "0001_init.sql", "0002_metric_points_dedup.sql", "0003_op_latest_without_capacity.sql",
            "0004_sli_entry_class.sql", "0005_span_drill_columns.sql", "0006_k8s_metric_points.sql",
            "0007_k8s_events.sql", "0008_service_workloads.sql", "0009_k8s_event_detail_codes.sql",
        ]
        assert await run_migrations(admin, _pg_storage.pool, **kwargs) == []
        rows = (await admin.query(f"SELECT version FROM {database}.schema_migrations ORDER BY version")).result_rows
        assert rows == [(1,), (2,), (3,), (4,), (5,), (6,), (7,), (8,), (9,)]
        materialized = (await admin.query(
            "SELECT name, type FROM system.columns WHERE database = {db:String} AND table = 'spans' "
            "AND default_kind = 'MATERIALIZED' ORDER BY position", parameters={"db": database},
        )).result_rows
        assert materialized == DRILL_COLUMNS
    finally:
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
        await admin.close()
        await other.close()
        # The users' passwords were changed for this test; put the session's back.
        await clickhouse_store._connect()


async def test_a_broken_migration_names_its_file(_clickhouse, _pg_storage, tmp_path, monkeypatch):
    (tmp_path / "0001_init.sql").write_text("CREATE TABLE ${DATABASE}.ok (x UInt8) ENGINE = Memory;\n")
    (tmp_path / "0002_broken.sql").write_text("CREATE TABLE ${DATABASE}.broken (x NoSuchType) ENGINE = Memory;\n")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    database = f"agenttel_bad_{uuid.uuid4().hex[:6]}"
    admin = await _admin(_clickhouse, None)
    try:
        with pytest.raises(MigrationError, match="0002_broken.sql") as caught:
            await run_migrations(admin, _pg_storage.pool, database=database, admin_user=ADMIN_USER,
                                 ingest_password="i" * 32, reader_password="r" * 32)
        assert "CREATE TABLE" in caught.value.statement
    finally:
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
        await admin.close()


async def test_a_broken_migration_stops_startup(_clickhouse, _pg_storage, tmp_path, monkeypatch):
    (tmp_path / "0001_broken.sql").write_text("CREATE TABLE ${DATABASE}.broken (x NoSuchType) ENGINE = Memory;\n")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    url, password = _clickhouse
    store = make_clickhouse_store(_pg_storage, url, password)
    store._database = f"agenttel_bad_{uuid.uuid4().hex[:6]}"
    try:
        with pytest.raises(MigrationError):
            await store.initialize()
    finally:
        admin = await _admin(_clickhouse, None)
        await admin.command(f"DROP DATABASE IF EXISTS {store._database}")
        await admin.close()
        await store.close()


# --- startup when ClickHouse is down (decision 2A) -------------------------------------


async def test_an_unreachable_clickhouse_starts_degraded_and_recovers(_clickhouse, _pg_storage, monkeypatch):
    monkeypatch.setattr(ch_store, "RECONNECT_BACKOFF_SEC", (0.05,))
    url, password = _clickhouse
    store = make_clickhouse_store(_pg_storage, "http://127.0.0.1:9", password)  # nothing listens on 9
    try:
        await store.initialize()  # doesn't raise
        assert not (await store.health()).ok
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.write_spans(_tenant(), [_span("svc", "op", datetime.now(timezone.utc))])
        with pytest.raises(TelemetryStoreUnavailableError):
            await store.get_trace(_tenant(), "x")

        # ClickHouse comes up: the background task connects without a restart.
        store._host, store._port = url.removeprefix("http://").split(":")[0], int(url.rsplit(":", 1)[1])
        for _ in range(100):
            if (await store.health()).ok:
                break
            await asyncio.sleep(0.05)
        assert (await store.health()).ok
    finally:
        await store.close()


async def test_ingest_and_api_roles_never_run_ddl(_clickhouse, _pg_storage, clickhouse_store, monkeypatch):
    called = []
    monkeypatch.setattr(ch_store, "run_migrations", lambda *a, **k: called.append(a))
    url, password = _clickhouse
    store = make_clickhouse_store(_pg_storage, url, password, migrate=False)
    try:
        await store.initialize()
        assert (await store.health()).ok and called == [] and store._admin is None
    finally:
        await store.close()


# --- retention ----------------------------------------------------------------


async def _ttl_days(clickhouse, database: str = TEST_DATABASE) -> dict[str, int]:
    admin = await _admin(clickhouse, None)  # the query names the database: it needn't be the session's
    try:
        rows = (await admin.query(
            "SELECT name, engine_full FROM system.tables WHERE database = {db:String}",
            parameters={"db": database},
        )).result_rows
    finally:
        await admin.close()
    found = {}
    for name, engine in rows:
        match = re.search(r"TTL .*?toIntervalDay\((\d+)\)", engine)
        if match:
            found[name] = int(match.group(1))
    return found


async def test_only_the_tables_the_retention_run_cannot_drop_by_day_keep_a_ttl(_clickhouse, clickhouse_store):
    """A part keeps the expiry a TTL gave it when it was written, so a TTL change never reached the
    parts already there. The partitioned tables carry none: the retention run drops their partitions."""
    try:
        await clickhouse_store.apply_retention(RetentionSettings(
            raw_days=3, log_days=14, minute_rollup_days=30, hourly_rollup_days=200,
        ))
        assert await _ttl_days(_clickhouse) == {
            "op_latest": 3,  # one row per key, not partitioned: its TTL follows raw_days
            "service_workloads": 3,  # likewise
            "sli_entry_ops": 91,  # fixed: reads filter by the lookback, and by retention
        }
    finally:
        await clickhouse_store.apply_retention(RetentionSettings())
    raw_days = RetentionSettings().raw_days
    assert await _ttl_days(_clickhouse) == {"op_latest": raw_days, "service_workloads": raw_days, "sli_entry_ops": 91}


async def test_every_table_holding_telemetry_is_expired_by_the_run_or_by_its_own_ttl(_clickhouse, clickhouse_store):
    """Every MergeTree table the migrations create but schema_migrations, 0005's included, is one the
    retention run drops a day or a month at a time, or keeps a TTL of its own: none keeps data forever
    by being left out. 0005 adds columns to spans, which go with its days."""
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT name, partition_key, engine_full FROM system.tables WHERE database = {db:String} "
            "AND engine LIKE '%MergeTree' AND name != 'schema_migrations'",
            parameters={"db": TEST_DATABASE},
        )).result_rows
    finally:
        await admin.close()
    keys = {name: key for name, key, _ in rows if name in migrate.PARTITION_EXPIRY}
    assert set(keys) == set(migrate.PARTITION_EXPIRY)
    assert set(keys.values()) <= {"toDate(timestamp)", "toDate(bucket)", "toYYYYMM(bucket)"}, keys
    own_ttl = {name for name, _, engine in rows if name not in keys and re.search(r"\sTTL\s", engine)}
    assert {name for name, _, _ in rows} == set(keys) | own_ttl == set(keys) | {
        "op_latest", "service_workloads", "sli_entry_ops",
    }
    assert set(ch_store._TTLS) == own_ttl - {"sli_entry_ops"}


async def _own_store(clickhouse, pg, name: str):
    """A store on a database of its own, so system.parts shows only what the test wrote."""
    url, password = clickhouse
    database = f"agenttel_{name}_{uuid.uuid4().hex[:6]}"
    store = make_clickhouse_store(pg, url, password, database=database)
    await store.initialize()
    return store, database


async def _drop_database(clickhouse, store, database: str) -> None:
    await store.close()
    admin = await _admin(clickhouse, None)
    try:
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
    finally:
        await admin.close()


def _point(when: datetime, value: float) -> MetricPoint:
    return MetricPoint(service_name="svc", operation_name="op", metric_name="m", timestamp=when, value=value)


async def _days_on_disk(clickhouse, database: str, tables: tuple[str, ...]) -> dict[str, set[str]]:
    """The partitions (UTC days, YYYYMMDD) holding rows in each table's active parts."""
    admin = await _admin(clickhouse, database)
    try:
        rows = (await admin.query(
            "SELECT table, partition_id FROM system.parts WHERE database = {db:String} AND active "
            "AND rows > 0 AND table IN {tables:Array(String)} GROUP BY table, partition_id",
            parameters={"db": database, "tables": list(tables)},
        )).result_rows
    finally:
        await admin.close()
    days: dict[str, set[str]] = {table: set() for table in tables}
    for table, partition_id in rows:
        days[table].add(partition_id)
    return days


async def test_the_retention_run_leaves_no_part_past_the_setting(_clickhouse, _pg_storage):
    """What the setting says is what stays on disk, whenever the data was written: parts written while
    the retention was longer, and parts written after it was lowered, are gone after the next run, and
    every read inside the retention answers as it did."""
    store, database = await _own_store(_clickhouse, _pg_storage, "ret")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    kept = [now - timedelta(days=6), now - timedelta(days=2), now - timedelta(hours=1)]
    try:
        await store.apply_retention(RetentionSettings(raw_days=30))
        written = {}
        for when in [now - timedelta(days=20), now - timedelta(days=12), *kept]:
            span = _span("svc", "op", when)
            await store.write_spans(tenant, [span])
            await store.write_metric_points(tenant, [_point(when, 1.0)])
            written[when] = span
        await store.apply_retention(RetentionSettings(raw_days=7))
        late = _span("svc", "op", now - timedelta(days=9))  # written after the change, already past it
        await store.write_spans(tenant, [late])
        await store.write_metric_points(tenant, [_point(late.end_time, 1.0)])

        async def reads():
            return (
                [await store.get_trace(tenant, written[when].trace_id) for when in kept],
                await store.find_spans(tenant, SpanQuery(start=now - timedelta(days=7), end=now)),
                await store.metric_series(tenant, "svc", "op", "m", now - timedelta(days=7), now, HOUR, now=now),
            )

        before = await reads()
        assert [len(trace) for trace in before[0]] == [1, 1, 1] and len(before[1]) == 3
        await store.apply_retention(RetentionSettings(raw_days=7))  # the next run

        first_day = (now - timedelta(days=7)).strftime("%Y%m%d")  # the day the setting's cutoff falls in
        on_disk = await _days_on_disk(_clickhouse, database, ("spans", "metric_points"))
        for table, days in on_disk.items():
            assert days and min(days) >= first_day, (table, sorted(days))
        assert await reads() == before
    finally:
        await _drop_database(_clickhouse, store, database)


async def test_raising_the_retention_keeps_what_was_written_before_it(_clickhouse, _pg_storage):
    """Data written under a shorter retention follows the longer one too: nothing drops it at the old
    expiry once the setting says to keep it."""
    store, database = await _own_store(_clickhouse, _pg_storage, "raise")
    tenant = _tenant()
    try:
        await store.apply_retention(RetentionSettings(raw_days=7))
        when = datetime.now(timezone.utc) - timedelta(days=7) + timedelta(seconds=1)
        span = _span("svc", "op", when)
        await store.write_spans(tenant, [span])
        await store.apply_retention(RetentionSettings(raw_days=30))
        await asyncio.sleep(1.5)  # past 7 days now, well inside 30
        await store.write_spans(tenant, [_span("svc", "op", when)])  # a new part in that day starts merges
        for _ in range(6):
            assert len(await store.get_trace(tenant, span.trace_id)) == 1
            await asyncio.sleep(0.5)
    finally:
        await _drop_database(_clickhouse, store, database)


async def test_a_store_with_data_loses_its_ttls_at_the_workers_start_and_nothing_else(_clickhouse, _pg_storage):
    """The upgrade: a store whose tables carry the TTLs 0001 gave them, with data in them. The worker's
    next start removes each TTL as a change to metadata only: the same parts, rows and reads after."""
    store, database = await _own_store(_clickhouse, _pg_storage, "upgrade")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    admin = await _admin(_clickhouse, database)
    try:
        for table, column in (("spans", "toDateTime(timestamp)"), ("metric_points", "toDateTime(timestamp)"),
                              ("logs", "toDateTime(timestamp)"), ("sli_minute", "bucket")):
            await admin.command(  # as the store's TTLs were set before
                f"ALTER TABLE {table} MODIFY TTL {column} + INTERVAL 7 DAY SETTINGS materialize_ttl_after_modify = 0",
            )
        spans = [_span("svc", "op", now - timedelta(days=days)) for days in (5, 1)]
        await store.write_spans(tenant, spans)
        await store.write_metric_points(tenant, [_point(now - timedelta(days=5), 1.0)])
        assert set(await _ttl_days(_clickhouse, database)) >= {"spans", "metric_points", "logs", "sli_minute"}

        async def state():
            parts = (await admin.query(
                "SELECT table, name, rows FROM system.parts WHERE database = {db:String} AND active ORDER BY table, name",
                parameters={"db": database},
            )).result_rows
            mutations = (await admin.query(
                "SELECT count() FROM system.mutations WHERE database = {db:String}", parameters={"db": database},
            )).result_rows
            return parts, mutations, [len(await store.get_trace(tenant, span.trace_id)) for span in spans]

        before = await state()
        assert before[2] == [1, 1]
        await store._connect()  # the worker starts again on the new release
        assert await _ttl_days(_clickhouse, database) == {"op_latest": 7, "service_workloads": 30, "sli_entry_ops": 91}
        assert await state() == before  # no part rewritten, no mutation, the same reads
        await store._connect()  # and again: nothing left to remove
    finally:
        await admin.close()
        await _drop_database(_clickhouse, store, database)


async def test_a_part_written_under_the_old_ttl_outlives_its_stored_expiry_after_the_workers_start(
    _clickhouse, _pg_storage,
):
    """The upgrade every install takes, 7 days to 30: a part written while its table still carried the
    old TTL keeps the expiry it was written with. Once the worker's start has removed the TTL, that
    expiry no longer counts: the part stays past it, through a merge of its day."""
    store, database = await _own_store(_clickhouse, _pg_storage, "stale")
    tenant = _tenant()
    admin = await _admin(_clickhouse, database)
    try:
        await admin.command(  # the TTL the old release's retention pass set
            "ALTER TABLE spans MODIFY TTL toDateTime(timestamp) + INTERVAL 7 DAY "
            "SETTINGS materialize_ttl_after_modify = 0",
        )
        # Held until the worker has started, so no drop can come first however slow the host is.
        await admin.command(f"SYSTEM STOP TTL MERGES {database}.spans")
        when = datetime.now(timezone.utc) - timedelta(days=7) + timedelta(seconds=2)
        span = _span("svc", "op", when)
        await store.write_spans(tenant, [span])

        async def on_disk() -> tuple[int, int]:
            """The spans rows in active parts, and the latest expiry those parts were written with."""
            [(rows, expiry)] = (await admin.query(
                "SELECT sum(rows), toUnixTimestamp(max(delete_ttl_info_max)) FROM system.parts "
                "WHERE database = {db:String} AND table = 'spans' AND active",
                parameters={"db": database},
            )).result_rows
            return int(rows), int(expiry)

        rows, expiry = await on_disk()
        assert rows == 1 and abs(expiry - (when + timedelta(days=7)).timestamp()) <= 1  # the old expiry, stored
        await asyncio.sleep(max(0.0, expiry - datetime.now(timezone.utc).timestamp()) + 1.5)
        assert (await on_disk())[0] == 1  # past it now

        await store._connect()  # the worker starts on the new release
        assert "spans" not in await _ttl_days(_clickhouse, database)
        await store.apply_retention(RetentionSettings(raw_days=30))  # and its first run, at the new default
        await admin.command(f"SYSTEM START TTL MERGES {database}.spans")
        await store.write_spans(tenant, [_span("svc", "op", when)])  # a new part in that day starts merges
        for _ in range(6):
            assert (await on_disk())[0] == 2
            assert len(await store.get_trace(tenant, span.trace_id)) == 1
            await asyncio.sleep(0.5)
        await admin.command("OPTIMIZE TABLE spans FINAL")
        assert (await on_disk())[0] == 2
        assert len(await store.get_trace(tenant, span.trace_id)) == 1
    finally:
        await admin.command(f"SYSTEM START TTL MERGES {database}.spans")
        await admin.close()
        await _drop_database(_clickhouse, store, database)


async def test_a_day_over_the_servers_drop_limit_is_still_dropped(_clickhouse, _pg_storage):
    """ClickHouse refuses to drop a partition over max_partition_size_to_drop (50 GB by default), which
    a big install's day of spans can be: the retention run lifts it for its own drops."""
    store, database = await _own_store(_clickhouse, _pg_storage, "limit")
    tenant, old = _tenant(), datetime.now(timezone.utc) - timedelta(days=20)
    try:
        await store.apply_retention(RetentionSettings(raw_days=30))
        await store.write_spans(tenant, [_span("svc", "op", old) for _ in range(50)])
        url, password = _clickhouse
        host, port = url.removeprefix("http://").split(":")
        limited = await clickhouse_connect.get_async_client(
            host=host, port=int(port), username=ADMIN_USER, password=password, database=database,
            settings={"max_partition_size_to_drop": 1},
        )
        store._admin, admin = limited, store._admin
        await admin.close()
        await store.apply_retention(RetentionSettings(raw_days=7))
        assert await _days_on_disk(_clickhouse, database, ("spans",)) == {"spans": set()}
    finally:
        await _drop_database(_clickhouse, store, database)


async def test_after_a_switch_windows_start_when_the_store_did(_clickhouse, _pg_storage):
    """A new store holds no history, so a 30-day budget covers only since it started."""
    url, password = _clickhouse
    database = f"agenttel_new_{uuid.uuid4().hex[:6]}"
    store = make_clickhouse_store(_pg_storage, url, password, database=database)
    admin = await _admin(_clickhouse, None)
    try:
        await store.initialize()
        started = store.started_at
        assert started is not None and datetime.now(timezone.utc) - started < timedelta(minutes=5)
        tenant, key = _tenant(), OperationKey("svc", "op")
        await store.write_spans(tenant, [_span("svc", "op", datetime.now(timezone.utc))])
        now = datetime.now(timezone.utc) + timedelta(seconds=1)

        month = (await store.sli_window(tenant, [key], now - timedelta(days=30), now))[key]
        assert month.start == floor_to(started, HOUR)  # its whole first hour: nothing is older
        assert month.total == 1.0
        hour = (await store.sli_window(tenant, [key], now - timedelta(hours=1), now))[key]
        assert hour.start == max(floor_to(now - timedelta(hours=1), MINUTE), floor_to(started, MINUTE))
        assert hour.total == 1.0
        # The history starts no earlier than the store does, even with older spans in it.
        backdated = _tenant()
        await store.write_spans(backdated, [_span("svc", "op", started - timedelta(days=3))])
        assert await store.history_start(backdated) == floor_to(started, MINUTE)
    finally:
        await store.close()
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
        await admin.close()


async def test_reads_hide_data_past_retention_that_its_day_still_keeps_on_disk(_clickhouse, clickhouse_store):
    """The run drops whole days: a span older than the setting, in the day the cutoff falls in, stays
    on disk until that day is past it, and no read returns it meanwhile."""
    tenant = _tenant()
    cutoff = datetime.now(timezone.utc) - timedelta(days=3)
    day = floor_to(cutoff, timedelta(days=1))
    span = _span("svc", "op", day + (cutoff - day) / 2)
    await clickhouse_store.write_spans(tenant, [span])
    assert len(await clickhouse_store.get_trace(tenant, span.trace_id)) == 1
    admin = await _admin(_clickhouse)
    try:
        await clickhouse_store.apply_retention(RetentionSettings(raw_days=3))
        assert await clickhouse_store.get_trace(tenant, span.trace_id) == []
        [(rows, partition)] = (await admin.query(
            "SELECT count(), any(_partition_id) FROM spans WHERE tenant_id = {t:String} AND trace_id = {id:String}",
            parameters={"t": tenant, "id": span.trace_id},
        )).result_rows
        assert (rows, partition) == (1, day.strftime("%Y%m%d"))  # still on disk, in its day's partition
    finally:
        await admin.close()
        await clickhouse_store.apply_retention(RetentionSettings())


@pytest.mark.parametrize("days", [0, 1])
async def test_zero_days_keeps_every_day_on_disk_and_one_keeps_a_day(_clickhouse, _pg_storage, days):
    """A setting of 0 keeps its tables forever, as it does the control-plane tables the same settings
    cover: the run drops none of their days, and op_latest and service_workloads lose their TTLs. 1 drops
    every day that ended more than a day ago."""
    store, database = await _own_store(_clickhouse, _pg_storage, f"days{days}")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    old, fresh = now - timedelta(days=20), now - timedelta(minutes=5)
    tables = ("spans", "metric_points", "logs", "sli_minute")
    try:
        for when in (old, fresh):
            await store.write_spans(tenant, [_span("svc", "op", when)])
            await store.write_metric_points(tenant, [_point(when, 1.0)])
            await store.write_logs(tenant, [LogRecord(timestamp=when, service_name="svc", body="log")])
        await store.apply_retention(RetentionSettings(raw_days=days, log_days=days, minute_rollup_days=days))

        on_disk = await _days_on_disk(_clickhouse, database, tables)
        old_day, fresh_day = old.strftime("%Y%m%d"), fresh.strftime("%Y%m%d")
        assert {table: old_day in held for table, held in on_disk.items()} == dict.fromkeys(tables, days == 0)
        assert all(fresh_day in held for held in on_disk.values()), on_disk
        ttls = await _ttl_days(_clickhouse, database)
        for table in ("op_latest", "service_workloads"):
            assert ttls.get(table) == (None if days == 0 else days), table
    finally:
        await _drop_database(_clickhouse, store, database)


def _retention_pass_success() -> float:
    return REGISTRY.get_sample_value(
        "agenttel_background_pass_last_success_timestamp_seconds", {"name": "retention"},
    ) or 0.0


def _store_errors(kind: str) -> float:
    return REGISTRY.get_sample_value("agenttel_telemetry_store_errors_total", {"kind": kind}) or 0.0


async def test_a_failed_drop_stops_no_other_step_and_the_pass_is_not_recorded(_clickhouse, _pg_storage, monkeypatch):
    """One DROP PARTITION failing, the first table's first day here, leaves every other expired day
    dropped and op_latest's TTL applied, and raises at the end naming it; the retention pass isn't then
    recorded as run, and the store's unavailability is counted as for any other call. The next pass
    drops that day too, and is."""
    store, database = await _own_store(_clickhouse, _pg_storage, "fail")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    olds = [now - timedelta(days=20), now - timedelta(days=12)]
    tables = ("logs", "metric_points", "spans")  # the run's order
    failing = olds[0].strftime("%Y%m%d")
    try:
        for when in olds:
            await store.write_spans(tenant, [_span("svc", "op", when)])
            await store.write_metric_points(tenant, [_point(when, 1.0)])
            await store.write_logs(tenant, [LogRecord(timestamp=when, service_name="svc", body="log")])
        assert (await _ttl_days(_clickhouse, database))["op_latest"] == 7  # as 0003 made it
        command = store._admin_command

        async def refusing_one(sql: str, params=None) -> None:
            if f"logs DROP PARTITION ID '{failing}'" in sql:
                raise TelemetryStoreUnavailableError("ClickHouse unavailable: injected")
            await command(sql, params)

        monkeypatch.setattr(store, "_admin_command", refusing_one)
        with pytest.raises(Exception) as raised:  # which one is checked below
            await store.apply_retention(RetentionSettings(raw_days=10, log_days=10))
        assert await _days_on_disk(_clickhouse, database, tables) == {
            "logs": {failing}, "metric_points": set(), "spans": set(),
        }
        assert (await _ttl_days(_clickhouse, database))["op_latest"] == 10
        assert isinstance(raised.value, store_base.TelemetryRetentionError)
        assert raised.value.failed == [f"logs partition {failing}"]

        # The worker's pass, with the same settings: not recorded while that day can't be dropped.
        monkeypatch.setattr(retention_policy, "_tenant_retention", None)
        for setting in ("retention_raw_days", "retention_event_days"):
            monkeypatch.setattr(config.settings, setting, 10)
        original = telemetry_store.backend
        telemetry_store.set_backend(store)
        try:
            last, unavailable = _retention_pass_success(), _store_errors("unavailable")
            await retention_policy.run_pass(storage.db)
            assert _retention_pass_success() == last
            assert _store_errors("unavailable") == unavailable + 1
            assert (await _days_on_disk(_clickhouse, database, ("logs",)))["logs"] == {failing}

            monkeypatch.setattr(store, "_admin_command", command)
            started = time.time()
            await retention_policy.run_pass(storage.db)
            assert _retention_pass_success() >= started
            assert _store_errors("unavailable") == unavailable + 1
            assert (await _days_on_disk(_clickhouse, database, ("logs",)))["logs"] == set()
        finally:
            telemetry_store.set_backend(original)
    finally:
        await _drop_database(_clickhouse, store, database)


async def test_a_run_that_cant_read_the_ttls_or_list_the_partitions_does_the_rest_and_raises(
    _clickhouse, _pg_storage, monkeypatch,
):
    """The two reads a run makes fail on their own too. With the TTLs unreadable, every expired day is
    still dropped, and the run raises naming each TTL; with the partitions unlistable, op_latest's TTL
    still follows the setting, and the run raises naming the list. A run that raises isn't recorded."""
    store, database = await _own_store(_clickhouse, _pg_storage, "reads")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    tables = ("logs", "metric_points", "spans")

    async def write_day(when: datetime) -> None:
        await store.write_spans(tenant, [_span("svc", "op", when)])
        await store.write_metric_points(tenant, [_point(when, 1.0)])
        await store.write_logs(tenant, [LogRecord(timestamp=when, service_name="svc", body="log")])

    async def unreadable() -> dict[str, int]:
        raise TelemetryStoreUnavailableError("ClickHouse unavailable: injected")

    try:
        await write_day(now - timedelta(days=20))
        monkeypatch.setattr(store, "_current_ttls", unreadable)  # a fresh store reads them at its first run
        with pytest.raises(store_base.TelemetryRetentionError) as raised:
            await store.apply_retention(RetentionSettings(raw_days=10, log_days=10))
        assert raised.value.failed == ["op_latest TTL", "service_workloads TTL"]
        assert await _days_on_disk(_clickhouse, database, tables) == dict.fromkeys(tables, set())
        assert (await _ttl_days(_clickhouse, database))["op_latest"] == 7  # as 0003 made it

        monkeypatch.undo()
        await write_day(now - timedelta(days=15))
        rows = store._admin_rows

        async def no_parts(sql: str, params: dict) -> list[tuple]:
            if "system.parts" in sql:
                raise TelemetryStoreUnavailableError("ClickHouse unavailable: injected")
            return await rows(sql, params)

        monkeypatch.setattr(store, "_admin_rows", no_parts)
        with pytest.raises(store_base.TelemetryRetentionError) as raised:
            await store.apply_retention(RetentionSettings(raw_days=10, log_days=10))
        assert raised.value.failed == ["partition list"]
        held = (now - timedelta(days=15)).strftime("%Y%m%d")
        assert await _days_on_disk(_clickhouse, database, tables) == dict.fromkeys(tables, {held})
        assert (await _ttl_days(_clickhouse, database))["op_latest"] == 10
    finally:
        await _drop_database(_clickhouse, store, database)


async def test_a_worker_not_yet_connected_fails_its_run_and_other_roles_only_read(_pg_storage, monkeypatch):
    """Only the worker removes data, so an API or ingest store's run just reads with the new settings.
    A worker whose ClickHouse hasn't answered since it started (or whose reconnect hasn't yet) removes
    nothing: its run raises that the store is unavailable, counted as for any other call, and the
    retention pass isn't recorded as run."""
    now = datetime.now(timezone.utc)
    nowhere = "http://127.0.0.1:9"  # never initialized here, so never asked
    api = make_clickhouse_store(_pg_storage, nowhere, "unused", migrate=False)
    await api.apply_retention(RetentionSettings(raw_days=3))
    assert await api.span_retention_horizon(now=now) == now - timedelta(days=3)

    worker = make_clickhouse_store(_pg_storage, nowhere, "unused", migrate=True)
    monkeypatch.setattr(retention_policy, "_tenant_retention", None)
    original = telemetry_store.backend
    telemetry_store.set_backend(worker)
    try:
        unavailable = _store_errors("unavailable")
        with pytest.raises(TelemetryStoreUnavailableError):
            await telemetry_store.apply_retention(RetentionSettings(raw_days=3))
        assert _store_errors("unavailable") == unavailable + 1
        assert await worker.span_retention_horizon(now=now) == now - timedelta(days=3)  # reads follow it anyway

        last = _retention_pass_success()
        await retention_policy.run_pass(storage.db)
        assert _retention_pass_success() == last
    finally:
        telemetry_store.set_backend(original)
        await api.close()
        await worker.close()


async def _op_latest_rows(clickhouse, database: str, tenant: str) -> int:
    """op_latest's rows for a tenant once every TTL change has been applied to them and merged."""
    admin = await _admin(clickhouse, database)
    try:
        for _ in range(100):
            [(running,)] = (await admin.query(
                "SELECT count() FROM system.mutations WHERE database = {db:String} AND table = 'op_latest' "
                "AND NOT is_done", parameters={"db": database},
            )).result_rows
            if not running:
                break
            await asyncio.sleep(0.1)
        await admin.command("OPTIMIZE TABLE op_latest FINAL")
        [(rows,)] = (await admin.query(
            "SELECT count() FROM op_latest WHERE tenant_id = {t:String}", parameters={"t": tenant},
        )).result_rows
    finally:
        await admin.close()
    return rows


@pytest.mark.parametrize("days", [36500, 700_000])
async def test_a_setting_reaching_back_before_1970_keeps_everything(_clickhouse, _pg_storage, days):
    """100 years is a common way to say forever. It reaches back before 1970, where telemetry's times
    start, so it keeps everything, as 0 does. With a TTL, op_latest's last_seen + 36500 days would pass
    the end of ClickHouse's DateTime in 2106, which wraps round to 1990, so every row of it would expire
    at once; it gets none. At 700,000 days a read's horizon would be the year 110, which ClickHouse
    refuses; there is none."""
    store, database = await _own_store(_clickhouse, _pg_storage, "huge")
    tenant, now = _tenant(), datetime.now(timezone.utc)
    span = _span("svc", "op", now - timedelta(minutes=5), attributes={"agenttel.slo.target": "0.99"})
    try:
        await store.write_spans(tenant, [span])
        await store.apply_retention(RetentionSettings(raw_days=days, log_days=days, minute_rollup_days=days))

        assert len(await store.get_trace(tenant, span.trace_id)) == 1
        assert len(await store.find_spans(tenant, SpanQuery(service_name="svc"), now=now)) == 1
        assert await _op_latest_rows(_clickhouse, database, tenant) == 1
        assert "op_latest" not in await _ttl_days(_clickhouse, database)
        assert await store.span_retention_horizon(now=now) is None
    finally:
        await _drop_database(_clickhouse, store, database)


def test_op_latest_gets_no_ttl_that_would_pass_the_end_of_datetime():
    """A TTL is kept only while rows written for a year after the run would expire before 2106, where
    ClickHouse's DateTime ends: past it the expiry wraps round to a time long gone."""
    early, late = datetime(2026, 12, 5, tzinfo=timezone.utc), datetime(2090, 1, 1, tzinfo=timezone.utc)
    assert ch_store._ttl_days(30, early) == 30
    assert ch_store._ttl_days(10_000, early) == 10_000  # 2054
    assert ch_store._ttl_days(10_000, late) is None  # 2117
    assert ch_store._ttl_days(5_000, late) == 5_000  # 2103, a year on 2104
    assert ch_store._ttl_days(0, early) is None


# --- isolation: the mutation probe ------------------------------------------------


async def test_the_mutation_probe_dropping_a_tenant_predicate_breaks_isolation(clickhouse_store, monkeypatch):
    """Proves the two-tenant contract test can catch a template that forgets the tenant."""
    tenant_a, tenant_b = _tenant(), _tenant()
    shared = _span("svc", "op", datetime.now(timezone.utc) - timedelta(minutes=1))
    await clickhouse_store.write_spans(tenant_a, [shared])
    await clickhouse_store.write_spans(tenant_b, [shared])
    assert len(await clickhouse_store.get_trace(tenant_a, shared.trace_id)) == 1

    mutated = queries.GET_TRACE.replace("tenant_id = {tenant_id:String} AND ", "{tenant_id:String} != '' AND ")
    monkeypatch.setattr(queries, "GET_TRACE", mutated)
    leaked = await clickhouse_store.get_trace(tenant_a, shared.trace_id)
    # LIMIT 1 BY span_id hides the duplicate, so count rows without it.
    monkeypatch.setattr(queries, "GET_TRACE", mutated.replace("LIMIT 1 BY span_id", ""))
    assert len(await clickhouse_store.get_trace(tenant_a, shared.trace_id)) == 2 >= len(leaked)


async def test_operation_activity_rejects_prefixes_it_does_not_keep(clickhouse_store):
    from agenttel_server.platform.telemetry_store.base import TelemetryRequestError

    with pytest.raises(TelemetryRequestError):
        await clickhouse_store.operation_activity(_tenant(), datetime.now(timezone.utc), prefixes=("http.",))
    activity = await clickhouse_store.operation_activity(
        _tenant(), datetime.now(timezone.utc), prefixes=DERIVE_PREFIXES[:1],
    )
    assert activity == {}


async def test_op_latest_agrees_with_raw_spans(clickhouse_store):
    tenant, now = _tenant(), datetime.now(timezone.utc).replace(second=0, microsecond=0)
    spans = [
        _span("svc", "op", now - timedelta(minutes=3) + timedelta(seconds=i),
              attributes={"agenttel.baseline.latency_p99_ms": float(i), "agenttel.topology.team": f"t{i % 3}"},
              resource_attributes={"service.version": f"1.{i}"})
        for i in range(40)
    ]
    random.Random(3).shuffle(spans)
    for chunk in (spans[:13], spans[13:29], spans[29:]):  # several parts, merged at read
        await clickhouse_store.write_spans(tenant, chunk)
    activity = await clickhouse_store.operation_activity(tenant, now - timedelta(minutes=10))
    entry = activity[OperationKey("svc", "op")]
    assert entry.span_count == 40.0
    assert entry.latest == {
        "agenttel.baseline.latency_p99_ms": 39, "agenttel.topology.team": "t0", "service.version": "1.39",
    }


# --- service_workloads: the k8s workload rule in SQL ----------------------------------


def _workloads_sql() -> str:
    [path] = migrate.MIGRATIONS_DIR.glob("*_service_workloads.sql")
    return path.read_text()


def test_the_workload_view_reads_the_keys_k8s_reads_in_its_order():
    """The view can't import k8s.py: this keeps the SQL and the Python one rule (k8s.span_workload)."""
    sql = _workloads_sql()
    key = r"resource_attributes\['(k8s\.[a-z]+\.name)'\] != ''"
    kinds = re.findall(rf"{key}, '([a-z]+)'", sql)
    names = re.findall(rf"{key}, resource_attributes\['(k8s\.[a-z]+\.name)'\]", sql)
    assert kinds == list(K8S_WORKLOAD_KEYS)
    assert names == [(name, name) for name, _ in K8S_WORKLOAD_KEYS]
    assert f"resource_attributes['{CLUSTER_KEY}'] AS cluster" in sql
    assert f"resource_attributes['{NAMESPACE_KEY}'] AS namespace" in sql
    assert f"WHERE resource_attributes['{NAMESPACE_KEY}'] != '' OR workload_kind != ''" in sql


async def test_the_workload_view_agrees_with_the_python_rule_on_every_shape(clickhouse_store):
    """Each workload key and the namespace absent, empty or set, in every combination: what the view
    keeps is what k8s.assemble_workloads makes of the same spans."""
    tenant, base = _tenant(), floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    keys = [NAMESPACE_KEY, *(key for key, _ in K8S_WORKLOAD_KEYS)]
    spans = []
    for i, values in enumerate(itertools.product((None, "", "x"), repeat=len(keys))):
        resource = {CLUSTER_KEY: "prod"}
        resource.update({key: value for key, value in zip(keys, values) if value is not None})
        spans.append(_span(f"svc-{i}", "op", base + timedelta(seconds=i), resource_attributes=resource))
    await clickhouse_store.write_spans(tenant, spans)

    found = await clickhouse_store.service_workloads(tenant, base)
    expected = assemble_workloads((s.service_name, s.resource_attributes, s.end_time) for s in spans)
    assert len(expected) > 1000
    assert found == expected


async def test_a_resent_span_batch_adds_no_second_workload_row(_clickhouse, clickhouse_store):
    tenant, when = _tenant(), datetime.now(timezone.utc) - timedelta(minutes=5)
    batch = [_span("checkout", "op", when, resource_attributes={NAMESPACE_KEY: "shop", "k8s.deployment.name": "c"})]
    await clickhouse_store.write_spans(tenant, batch, dedup_token="workloads-1")
    await clickhouse_store.write_spans(tenant, batch, dedup_token="workloads-1")
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT service_name, namespace, workload_kind, workload_name FROM service_workloads "
            "WHERE tenant_id = {t:String}", parameters={"t": tenant},
        )).result_rows
        definer = (await admin.query("SHOW CREATE TABLE service_workloads_mv")).result_rows[0][0]
    finally:
        await admin.close()
    assert rows == [("checkout", "shop", "deployment", "c")]
    assert "SQL SECURITY DEFINER" in definer  # the ingest user inserts spans only; the view writes as its definer


async def test_large_group_bys_spill_to_disk_instead_of_failing(clickhouse_store):
    [(group_by, sort)] = await clickhouse_store._query(
        "SELECT getSetting('max_bytes_before_external_group_by'), getSetting('max_bytes_before_external_sort')", {},
    )
    assert group_by == sort == 268435456  # half the reader's 512 MiB cap


async def test_a_failed_connect_closes_what_it_opened(_clickhouse, _pg_storage, monkeypatch):
    """The reconnect loop retries every few seconds; each failed attempt must not leak sessions."""
    url, password = _clickhouse
    store = make_clickhouse_store(_pg_storage, url, password, migrate=False)
    opened, closed = [], []
    real_client = store._client

    async def denied(*args, **kwargs):
        raise clickhouse_connect.driver.exceptions.DatabaseError("auth", code=516)

    async def tracked(username, *args, **kwargs):
        client = await real_client(username, *args, **kwargs)
        opened.append(client)
        real_close = client.close

        async def close():
            closed.append(client)
            await real_close()

        client.close = close
        if username == READER_USER:
            client.query = denied  # the users don't exist yet, say
        return client

    monkeypatch.setattr(store, "_client", tracked)
    with pytest.raises(clickhouse_connect.driver.exceptions.DatabaseError):
        await store._connect()
    assert len(opened) == 2 and closed == opened  # the writer and the reader, both closed
    assert store._writer is None and store._reader is None
    await store.close()


# --- the rollups' entry class, and rows from before it -----------------------------


def test_the_migration_says_what_models_service_says():
    """The views can't import it: this is what keeps the SQL and the Python one rule. Only a deciding
    span (is_deciding_span) goes into sli_entry_ops; the rollups' class is 1 for one, 3 for an INTERNAL
    root (is_entry_span's other half) and 2 for the rest. The contract suite's SPAN_KINDS runs it on
    every store."""
    sql = (migrate.MIGRATIONS_DIR / "0004_sli_entry_class.sql").read_text()
    kinds = ", ".join(f"'{kind}'" for kind in sorted(NON_ENTRY_SPAN_KINDS))
    deciding = f"span_kind NOT IN ({kinds})"
    entry_ops = f"WHERE {deciding}\nGROUP BY"
    entry_class = f"toUInt8(multiIf({deciding}, 1, span_kind = '{ENTRY_ROOT_SPAN_KIND}' AND parent_span_id = '', 3, 2)) AS entry_class"
    assert sql.count(entry_ops) == 1  # sli_entry_ops: deciding spans and nothing else
    assert sql.count(entry_class) == 2  # sli_minute, sli_hour
    assert len(re.findall(r"span_kind NOT IN", sql)) == 3  # and no other

    spans = [("SERVER", ""), ("CONSUMER", "p"), ("", "p"), ("INTERNAL", ""), ("INTERNAL", "p"), ("CLIENT", ""), ("PRODUCER", "")]
    assert [_entry_class(kind, parent) for kind, parent in spans] == [1, 1, 1, 3, 2, 2, 2]


def _entry_class(kind: str, parent: str) -> int:
    """The rollups' class in Python: 1 deciding, 3 an INTERNAL root, 2 any other span."""
    return 1 if is_deciding_span(kind) else 3 if is_entry_span(kind, parent) else 2


async def test_only_a_deciding_span_says_an_operation_has_entry_spans(_clickhouse, clickhouse_store):
    """sli_entry_ops: what every SLI read asks first. A scheduled job's runs, calls out and inner work
    never put an operation there, whatever their parents."""
    tenant, base = _tenant(), floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await clickhouse_store.write_spans(tenant, [
        _span("svc", "served", base, span_kind="SERVER", parent_span_id="p"),
        _span("svc", "consumed", base, span_kind="CONSUMER"),
        _span("svc", "nightly", base, span_kind="INTERNAL"),
        _span("svc", "calls", base, span_kind="CLIENT"),
        _span("svc", "sends", base, span_kind="PRODUCER"),
        _span("svc", "inner", base, span_kind="INTERNAL", parent_span_id="p"),
    ])
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT operation_name FROM sli_entry_ops WHERE tenant_id = {t:String} ORDER BY operation_name",
            parameters={"t": tenant},
        )).result_rows
    finally:
        await admin.close()
    assert rows == [("consumed",), ("served",)]


@pytest.mark.parametrize("table", ["sli_minute", "sli_hour"])
async def test_a_rollup_keeps_the_classes_apart_after_a_merge(_clickhouse, clickhouse_store, table):
    tenant, base = _tenant(), floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    await clickhouse_store.write_spans(tenant, [
        _span("svc", "op", base + timedelta(seconds=5), sample_weight=100.0, span_kind="SERVER", parent_span_id="p"),
        _span("svc", "op", base + timedelta(seconds=5), sample_weight=1.0, span_kind="CONSUMER"),  # a root: still deciding
        _span("svc", "op", base + timedelta(seconds=6), sample_weight=4.0, span_kind="INTERNAL"),  # a root: a job's run
        _span("svc", "op", base + timedelta(seconds=6), sample_weight=7.0, span_kind="CLIENT"),  # a root: a call out
        _span("svc", "op", base + timedelta(seconds=7), sample_weight=20.0, span_kind="CLIENT", parent_span_id="p"),
        _span("svc", "op", base + timedelta(seconds=8), sample_weight=3.0, span_kind="INTERNAL", parent_span_id="p"),
    ])
    admin = await _admin(_clickhouse)
    try:
        await admin.command(f"OPTIMIZE TABLE {table} FINAL")
        rows = (await admin.query(
            f"SELECT entry_class, total FROM {table} WHERE tenant_id = {{t:String}} ORDER BY entry_class",
            parameters={"t": tenant},
        )).result_rows
    finally:
        await admin.close()
    assert rows == [(1, 101.0), (2, 30.0), (3, 4.0)]


async def _store_through(clickhouse, pg, monkeypatch, last: str):
    """A store on its own database with the migrations up to ``last``, started long enough ago that
    its windows reach what a test writes. ``upgrade()`` applies the rest as a worker's next start does."""
    url, password = clickhouse
    database = f"agenttel_old_{uuid.uuid4().hex[:6]}"
    files = migrate.migration_files()
    names = [path.name for _, path in files]
    monkeypatch.setattr(migrate, "migration_files", lambda: files[:names.index(last) + 1])
    store = make_clickhouse_store(pg, url, password, database=database)
    await store.initialize()
    admin = await _admin(clickhouse, database)
    try:
        await admin.command(
            "ALTER TABLE schema_migrations UPDATE applied_at = applied_at - INTERVAL 400 DAY "
            "WHERE 1 SETTINGS mutations_sync = 2",
        )
    finally:
        await admin.close()
    await store._connect()

    async def upgrade() -> None:
        monkeypatch.setattr(migrate, "migration_files", lambda: files)
        await store._connect()

    return store, database, upgrade


async def test_rows_from_before_the_split_read_as_they_did_and_decide_nothing(_clickhouse, _pg_storage, clickhouse_store, monkeypatch):
    """Their spans' kinds were never kept, so they count as an unknown kind does. Never as no data
    or a full budget: 100 good and 20 failed of one name read 120 and 20, 0% left at 95%, as before."""
    store, database, upgrade = await _store_through(
        _clickhouse, _pg_storage, monkeypatch, "0003_op_latest_without_capacity.sql",
    )
    tenant, now = _tenant(), datetime.now(timezone.utc)
    before = floor_to(now - timedelta(minutes=30), MINUTE)
    mixed, quiet, calls = (OperationKey("svc", name) for name in ("POST /pay", "GET /quiet", "GET inventory"))
    try:
        await store.write_spans(tenant, [
            _span("svc", "POST /pay", before, sample_weight=100.0, span_kind="SERVER", parent_span_id="p"),
            _span("svc", "POST /pay", before, sample_weight=20.0, is_error=True, span_kind="CLIENT", parent_span_id="p"),
            _span("svc", "GET /quiet", before, sample_weight=50.0, span_kind="SERVER", parent_span_id="p"),
            _span("svc", "GET inventory", before, sample_weight=40.0, span_kind="CLIENT", parent_span_id="p"),
        ])
        await upgrade()
        whole = OperationKey("svc", None)
        keys = [mixed, quiet, calls, whole]

        read = await store.sli_window(tenant, keys, now - timedelta(days=30), now)
        assert (read[mixed].total, read[mixed].errors) == (120.0, 20.0)
        assert budget_remaining(Counts(read[mixed].total, read[mixed].errors), 0.95) == 0.0
        assert (read[quiet].total, read[quiet].errors) == (50.0, 0.0)
        assert (read[calls].total, read[calls].errors) == (40.0, 0.0)
        assert (read[whole].total, read[whole].errors) == (210.0, 20.0)

        # New spans in the very same minute are split, and the old rows stay as they were. The new
        # failed calls out don't count, since the operation now has an entry span. A key with only old
        # rows has none, so its new calls out do: old rows must not make them read as nothing.
        await store.write_spans(tenant, [
            _span("svc", "POST /pay", before, sample_weight=100.0, span_kind="SERVER", parent_span_id="p"),
            _span("svc", "POST /pay", before, sample_weight=30.0, is_error=True, span_kind="CLIENT", parent_span_id="p"),
            _span("svc", "GET inventory", before, sample_weight=10.0, is_error=True, span_kind="CLIENT", parent_span_id="p"),
        ])
        for hours_ago in (1, 24 * 30):  # minute rollups, then hourly ones
            read = await store.sli_window(tenant, keys, now - timedelta(hours=hours_ago), now)
            assert (read[mixed].total, read[mixed].errors) == (220.0, 20.0)  # 120 and 20 old, 100 and 0 new
            assert (read[quiet].total, read[quiet].errors) == (50.0, 0.0)
            assert (read[calls].total, read[calls].errors) == (50.0, 10.0)  # 40 old, 10 new and failed
            assert (read[whole].total, read[whole].errors) == (310.0, 20.0)  # entry spans and old rows: 220 + 50 + 40
        series = await store.sli_series(tenant, [mixed], before, before + MINUTE, MINUTE)
        assert (series[mixed].buckets[0].total, series[mixed].buckets[0].errors) == (220.0, 20.0)
        assert budget_remaining(Counts(220.0, 20.0), 0.95) == 0.0
    finally:
        admin = await _admin(_clickhouse, None)
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
        await admin.close()
        await store.close()


async def test_the_migration_reruns_on_a_database_it_already_changed(_clickhouse, clickhouse_store):
    """ClickHouse has no DDL transactions: a half-applied file runs again from its first statement."""
    tenant, base = _tenant(), floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    key = OperationKey("svc", "op")
    await clickhouse_store.write_spans(tenant, [_span("svc", "op", base, sample_weight=5.0, span_kind="SERVER")])
    admin = await _admin(_clickhouse)
    try:
        path = migrate.MIGRATIONS_DIR / "0004_sli_entry_class.sql"
        for statement in migrate.statements(path.read_text(), database=TEST_DATABASE, admin_user=ADMIN_USER):
            await admin.command(statement)
    finally:
        await admin.close()
    await clickhouse_store.write_spans(tenant, [_span("svc", "op", base, sample_weight=2.0, span_kind="SERVER")])
    assert (await clickhouse_store.sli_window(tenant, [key], base, base + HOUR))[key].total == 7.0


# --- the drill-down columns on spans (0005) ------------------------------------------------

DRILL_COLUMNS = [
    ("entry_class", "UInt8"), ("latency_bucket", "Int16"), ("http_status", "UInt16"), ("grpc_status", "Int16"),
    ("service_version", "LowCardinality(String)"),
]

_KINDS = [
    (kind, parent) for parent in ("p", "")
    for kind in ("SERVER", "CONSUMER", "UNSPECIFIED", "", "SOMETHING", "CLIENT", "PRODUCER", "INTERNAL")
]
# The zero bucket (an instant span, and one whose clocks disagree) and its edge, a bucket edge, and a
# 300 ms threshold's bucket with the floats either side.
_DRILL_DURATIONS = [0.0, -1.0, 0.001, 0.0010001, 1.0, 12.5, math.nextafter(300.0, 0.0), 300.0,
                    math.nextafter(300.0, math.inf), 304.0, 305.0, 2.0**20]


def _drill_spans(end: datetime) -> tuple[list[SpanRecord], dict[str, tuple]]:
    """Every kind, with a parent and without, at each duration, each under its own operation, with the
    status cases and versions spread among them; and by operation, the columns 0005 should give it."""
    spans, expected = [], {}
    for i, ((kind, parent), duration) in enumerate(itertools.product(_KINDS, _DRILL_DURATIONS)):
        attributes, (http, grpc) = STATUS_CASES[i % len(STATUS_CASES)]
        version = f"1.{i}" if i % 3 else ""
        operation = f"op-{i:03d}"
        spans.append(_span(
            "svc", operation, end, duration, span_kind=kind, parent_span_id=parent, attributes=attributes,
            resource_attributes={"service.version": version} if version else {},
        ))
        expected[operation] = (_entry_class(kind, parent), histogram.bucket_index(duration), http, grpc, version)
    return spans, expected


async def _drill_columns(admin, tenant: str) -> dict[str, tuple]:
    rows = (await admin.query(
        "SELECT operation_name, entry_class, latency_bucket, http_status, grpc_status, service_version "
        "FROM spans WHERE tenant_id = {t:String}",
        parameters={"t": tenant},
    )).result_rows
    return {operation: tuple(columns) for operation, *columns in rows}


def test_the_drill_columns_are_the_rollups_rules_written_out():
    """A column can't call models.service or histogram, and doesn't call the function: its class is 0004's
    views' expression, character for character, and its bucket the function's formula, converted to Int16
    once, outside the if. The tests below check both against the rollups and Python."""
    sql = (migrate.MIGRATIONS_DIR / "0005_span_drill_columns.sql").read_text()
    [alter] = migrate.statements(sql, database="db", admin_user="admin")
    added = re.findall(
        r"ADD COLUMN IF NOT EXISTS (\w+) (\S+) MATERIALIZED\s+(.*?)(?=,\s*ADD COLUMN|\Z)", alter, re.DOTALL,
    )
    assert [(name, type_) for name, type_, _ in added] == DRILL_COLUMNS
    written = {name: " ".join(expression.split()) for name, _, expression in added}

    views = (migrate.MIGRATIONS_DIR / "0004_sli_entry_class.sql").read_text()
    [view_class] = set(re.findall(r"(toUInt8\(multiIf\(.*\)\)) AS entry_class", views))
    assert written["entry_class"] == view_class
    init = (migrate.MIGRATIONS_DIR / "0001_init.sql").read_text()
    [body] = re.findall(r"agenttel_latency_bucket AS \(d\) ->\s*(.*?);", init, re.DOTALL)
    branches = re.fullmatch(
        r"if\(([^,]*), toInt16\(([^,]*)\), toInt16\((.*)\)\)", re.sub(r"\bd\b", "duration_ms", " ".join(body.split())),
    )
    assert branches is not None, body
    assert written["latency_bucket"] == "toInt16(if({}, {}, {}))".format(*branches.groups())
    assert "agenttel_latency_bucket" not in alter


async def test_a_spans_class_and_bucket_are_what_its_rollup_rows_counted(_clickhouse, clickhouse_store):
    """Each span alone under its operation: the one class and bucket its minute and its hour rows hold
    are its columns', and both are what models.service and histogram say."""
    tenant = _tenant()
    spans, expected = _drill_spans(datetime.now(timezone.utc) - timedelta(minutes=1))
    await clickhouse_store.write_spans(tenant, spans)
    admin = await _admin(_clickhouse)
    try:
        columns = await _drill_columns(admin, tenant)
        rollups = [
            (await admin.query(
                "SELECT operation_name, entry_class, mapKeys(sumMap(latency_buckets)) FROM " + table
                + " WHERE tenant_id = {t:String} GROUP BY operation_name, entry_class",
                parameters={"t": tenant},
            )).result_rows
            for table in ("sli_minute", "sli_hour")
        ]
    finally:
        await admin.close()
    assert columns == expected
    for rows in rollups:
        assert len(rows) == len(spans)
        assert {op: (entry_class, keys) for op, entry_class, keys in rows} == {
            op: (entry_class, [bucket]) for op, (entry_class, bucket, *_) in columns.items()
        }


async def test_latency_bucket_matches_the_function_and_the_python_helper_on_10000_values(_clickhouse, clickhouse_store):
    tenant, end, values = _tenant(), datetime.now(timezone.utc) - timedelta(minutes=1), _durations()
    await clickhouse_store.write_spans(tenant, [_span("svc", "op", end, value) for value in values])
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT duration_ms, latency_bucket, agenttel_latency_bucket(duration_ms) FROM spans "
            "WHERE tenant_id = {t:String}",
            parameters={"t": tenant},
        )).result_rows
    finally:
        await admin.close()
    assert sorted(row[0] for row in rows) == sorted(values)
    mismatches = [row for row in rows if not row[1] == row[2] == histogram.bucket_index(row[0])]
    assert not mismatches, mismatches[:5]


async def test_the_status_columns_read_the_first_key_that_holds_a_code(_clickhouse, clickhouse_store):
    tenant, end = _tenant(), datetime.now(timezone.utc) - timedelta(minutes=1)
    await clickhouse_store.write_spans(tenant, [
        _span("svc", f"case-{i:02d}", end, attributes=attributes) for i, (attributes, _) in enumerate(STATUS_CASES)
    ])
    admin = await _admin(_clickhouse)
    try:
        rows = (await admin.query(
            "SELECT operation_name, http_status, grpc_status FROM spans WHERE tenant_id = {t:String}",
            parameters={"t": tenant},
        )).result_rows
    finally:
        await admin.close()
    assert {op: (http, grpc) for op, http, grpc in rows} == {
        f"case-{i:02d}": codes for i, (_, codes) in enumerate(STATUS_CASES)
    }


async def test_spans_stored_before_0005_read_the_columns_new_spans_get(_clickhouse, _pg_storage, clickhouse_store, monkeypatch):
    """0005 rewrites nothing. Spans stored before it compute the columns when read, and their part gets
    them written at its next merge, with the values a span written after it gets on insert. The file
    reruns on a database that has them."""
    store, database, upgrade = await _store_through(_clickhouse, _pg_storage, monkeypatch, "0004_sli_entry_class.sql")
    old, new, end = _tenant(), _tenant(), datetime.now(timezone.utc) - timedelta(minutes=1)
    spans, expected = _drill_spans(end)
    admin = await _admin(_clickhouse, database)

    async def parts_with_the_columns() -> set[int]:
        rows = (await admin.query(
            "SELECT name, has(groupArray(column), 'latency_bucket') FROM system.parts_columns "
            "WHERE database = {db:String} AND table = 'spans' AND active GROUP BY name",
            parameters={"db": database},
        )).result_rows
        return {int(has) for _, has in rows}

    try:
        await admin.command("SYSTEM STOP MERGES spans")  # the parts from before 0005 stay as they were
        await store.write_spans(old, spans)
        await upgrade()
        await store.write_spans(new, _drill_spans(end)[0])
        mutations = (await admin.query(
            "SELECT count() FROM system.mutations WHERE database = {db:String} AND table = 'spans'",
            parameters={"db": database},
        )).result_rows
        assert mutations == [(0,)]
        assert await parts_with_the_columns() == {0, 1}  # the old part computes them on read
        assert await _drill_columns(admin, old) == expected == await _drill_columns(admin, new)

        await admin.command("SYSTEM START MERGES spans")
        await admin.command("OPTIMIZE TABLE spans FINAL")
        assert await parts_with_the_columns() == {1}
        assert await _drill_columns(admin, old) == expected == await _drill_columns(admin, new)

        path = migrate.MIGRATIONS_DIR / "0005_span_drill_columns.sql"
        for statement in migrate.statements(path.read_text(), database=database, admin_user=ADMIN_USER):
            await admin.command(statement)
        assert await _drill_columns(admin, old) == expected
    finally:
        await admin.close()
        admin = await _admin(_clickhouse, None)
        await admin.command(f"DROP DATABASE IF EXISTS {database}")
        await admin.close()
        await store.close()
