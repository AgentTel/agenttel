"""ClickHouse-only checks: SQL matching Python, users and limits, migrations, startup, TTLs.

The shared behavior is in test_contract.py, which runs against this store too.
"""

from __future__ import annotations

import asyncio
import math
import random
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.service import (
    ENTRY_ROOT_SPAN_KIND,
    NON_ENTRY_SPAN_KINDS,
    is_deciding_span,
    is_entry_span,
)
from agenttel_server.models.telemetry_store import (
    MetricPoint,
    OperationKey,
    RetentionSettings,
    SpanOrder,
    SpanQuery,
    SpanRecord,
)
from agenttel_server.platform.slo.windows import Counts, budget_remaining
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import (
    DERIVE_PREFIXES,
    DERIVE_RESOURCE_KEYS,
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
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


async def test_the_bucket_function_matches_the_python_helper_on_10000_values(_clickhouse, clickhouse_store):
    rng = random.Random(7)
    values = [rng.lognormvariate(3, 2.5) for _ in range(9_900)]
    values += [0.0, 0.0005, 0.001, 0.0010001, 1.0, 2.0, 4.0, 1024.0, 2 ** (1 / 32), 2 ** (5 / 32)]
    values += [2.0**k for k in range(-9, 31)] + [rng.uniform(0, 0.002) for _ in range(50)]
    # Thresholds people set, and the floats either side: weight_above finds their bucket in Python.
    for threshold in (10.0, 50.0, 100.0, 200.0, 250.0, 300.0, 400.0, 500.0, 750.0, 1000.0, 1500.0, 2000.0, 5000.0):
        values += [math.nextafter(threshold, 0.0), threshold, math.nextafter(threshold, math.inf)]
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
            "0004_sli_entry_class.sql",
        ]
        assert await run_migrations(admin, _pg_storage.pool, **kwargs) == []
        rows = (await admin.query(f"SELECT version FROM {database}.schema_migrations ORDER BY version")).result_rows
        assert rows == [(1,), (2,), (3,), (4,)]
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
            "sli_entry_ops": 91,  # fixed: reads filter by the lookback, and by retention
        }
    finally:
        await clickhouse_store.apply_retention(RetentionSettings())
    assert await _ttl_days(_clickhouse) == {"op_latest": RetentionSettings().raw_days, "sli_entry_ops": 91}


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
        assert await _ttl_days(_clickhouse, database) == {"op_latest": 7, "sli_entry_ops": 91}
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


async def test_reads_hide_data_past_retention_that_its_day_still_keeps_on_disk(clickhouse_store):
    """The run drops whole days: a span older than the setting, in the day the cutoff falls in, stays
    on disk until that day is past it, and no read returns it meanwhile."""
    tenant = _tenant()
    cutoff = datetime.now(timezone.utc) - timedelta(days=3)
    day = floor_to(cutoff, timedelta(days=1))
    span = _span("svc", "op", day + (cutoff - day) / 2)
    await clickhouse_store.write_spans(tenant, [span])
    assert len(await clickhouse_store.get_trace(tenant, span.trace_id)) == 1
    try:
        await clickhouse_store.apply_retention(RetentionSettings(raw_days=3))
        assert await clickhouse_store.get_trace(tenant, span.trace_id) == []
    finally:
        await clickhouse_store.apply_retention(RetentionSettings())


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


    def entry_class(kind: str, parent: str) -> int:
        return 1 if is_deciding_span(kind) else 3 if is_entry_span(kind, parent) else 2

    spans = [("SERVER", ""), ("CONSUMER", "p"), ("", "p"), ("INTERNAL", ""), ("INTERNAL", "p"), ("CLIENT", ""), ("PRODUCER", "")]
    assert [entry_class(kind, parent) for kind, parent in spans] == [1, 1, 1, 3, 2, 2, 2]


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


async def _store_before_the_split(clickhouse, pg, monkeypatch):
    """A store on its own database with the migrations before 0004, started long enough ago that
    its windows reach what a test writes. ``upgrade()`` applies 0004 as a worker's next start does."""
    url, password = clickhouse
    database = f"agenttel_old_{uuid.uuid4().hex[:6]}"
    files = migrate.migration_files()
    assert [path.name for _, path in files[3:]] == ["0004_sli_entry_class.sql"]
    monkeypatch.setattr(migrate, "migration_files", lambda: files[:3])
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
    store, database, upgrade = await _store_before_the_split(_clickhouse, _pg_storage, monkeypatch)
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
