"""The ClickHouse telemetry store.

    write_* ──▶ agenttel_ingest: async insert, wait for the part, dedup token per batch
                  └─▶ views fill sli_minute, sli_hour, op_latest, metric_points_hour, service_workloads
    k8s_metric_points ─▶ k8s_service_metric_points_hour_mv ─▶ metric_points_hour
                  a service's k8s points (service_name != ''), under operation '': its metric series
                  reads them from the raw table in minutes and from the rollup in hours
    reads ────▶ agenttel_reader (readonly, limits it can't raise): rollups for SLIs,
                raw tables for traces, logs and points; percentiles from the shared histogram
                SLIs read sli_entry_ops first, for which keys count only their entry spans
    ops ──────▶ admin (worker only): migrations, the retention run, tenant deletes

Startup (decision 2A): ClickHouse unreachable → start anyway, every call raises
TelemetryStoreUnavailableError, and a background task reconnects (and migrates)
with backoff. A migration failing on a reachable ClickHouse raises MigrationError,
which stops startup.

Expiry: the retention run drops every partition of a PARTITION_EXPIRY table (migrate.py)
that ends before its setting's cutoff, whenever its data was written: those tables carry
no TTL, as a part keeps the TTL it was written under. A partition is a UTC day (a month for
the hourly rollups), so the one the cutoff falls in stays on disk until a run after it ends.
Reads filter by the exact horizon: data past retention is never returned, whichever
store answers. op_latest and service_workloads, not partitioned and one row per key, each keep a TTL.

Coverage: an install that switches to ClickHouse starts with no history,
so an ``sli_window`` never starts before the store's first migration ran: a 30-day
budget a day after the switch reports one day, not thirty.

Resolution: minute rollups (and raw metric points) answer only as far back as they
are kept; past min(7 days, that retention) reads use the hourly rollups. Both are
measured back from the caller's now (series.py), never this process's clock read a
moment later.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from agenttel_server.models.telemetry_store import (
    K8sBucket,
    K8sEvent,
    K8sEventQuery,
    K8sMetricPoint,
    K8sMetricQuery,
    K8sMetricSeries,
    K8sMetricValue,
    K8sMetricValues,
    K8sPodQuery,
    K8sPodWorkloads,
    K8sSeriesQuery,
    K8sWorkloadEvent,
    K8sWorkloadEventQuery,
    LogQuery,
    LogRecord,
    MetricBucket,
    MetricPoint,
    OperationActivity,
    OperationKey,
    RetentionSettings,
    ServiceCluster,
    ServiceClusterQuery,
    ServiceEdge,
    ServiceWorkload,
    SliBreakdown,
    SliBucket,
    SliRank,
    SliSeries,
    SpanCount,
    SpanGroupBy,
    SpanQuery,
    SpanRecord,
    StoreHealth,
    TraceQuery,
    TraceSummary,
    kept_from,
)
from agenttel_server.platform.telemetry_store.attributes import join_typed, read_back, split_typed
from agenttel_server.platform.telemetry_store.base import (
    DERIVE_PREFIXES,
    MAX_BREAKDOWN_OPERATIONS,
    MAX_LOGS,
    MAX_SPAN_COUNT,
    MAX_SPANS,
    MAX_TRACES,
    SPAN_COUNT_SECONDS,
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryRetentionError,
    TelemetryStore,
    TelemetryStoreUnavailableError,
    check_k8s_event_query,
    check_k8s_metric_query,
    check_k8s_pod_query,
    check_k8s_series_query,
    check_k8s_workload_event_query,
    check_keys,
    check_limit,
    check_service_cluster_query,
    lookup_since,
    lookup_window,
)
from agenttel_server.platform.telemetry_store.clickhouse import queries
from agenttel_server.platform.telemetry_store.clickhouse.migrate import (
    INGEST_USER,
    PARTITION_EXPIRY,
    READER_USER,
    MigrationError,
    identifier,
    run_migrations,
)
from agenttel_server.platform.telemetry_store.edges import (
    CHILD_SLACK,
    MAX_EDGES,
    EdgeCell,
    EdgeCells,
    assemble_edges,
    edge_window,
)
from agenttel_server.platform.telemetry_store.k8s import (
    SPAN_PLACE_KEYS,
    OwnerFact,
    Owners,
    PodSeen,
    SeriesSeen,
    WorkloadTies,
    assemble_clusters,
    assemble_k8s_series,
    assemble_pods,
    assemble_workload_events,
    attributes_text,
    choose_series,
    deployment_prefix,
    span_places,
)
from agenttel_server.platform.telemetry_store.series import (
    ALL_SPANS,
    DAY,
    HOUR,
    MINUTE,
    MINUTE_HORIZON,
    CellKey,
    EntryRule,
    SeriesPlan,
    SliCell,
    WindowPlan,
    assemble_breakdown,
    assemble_series,
    assemble_window,
    ceil_to,
    check_resolution,
    entry_cutoff,
    first_by_key,
    first_counted,
    floor_to,
    join_inside,
    last_by_key,
    plan_breakdown,
    plan_inside,
    plan_series,
    plan_window,
    present,
    resolution_for,
    split_keys,
    to_utc,
)
from agenttel_server.platform.telemetry_store.traces import span_count, summarize_trace

logger = logging.getLogger(__name__)

INGEST_PASSWORD_SECRET = "clickhouse_ingest_password"
READER_PASSWORD_SECRET = "clickhouse_reader_password"
RECONNECT_BACKOFF_SEC = (1, 2, 5, 10, 30)
# How long a read waits on the server: just over the 30 s its reader profile can run a query for
# (migrate.py), so a store that has hung reads as unavailable, not as a read taking 300 s. Only the
# reader's: a large insert or a migration can rightly take longer than any read.
READER_SEND_RECEIVE_TIMEOUT_SEC = 35
# Per-query settings, under the reader profile's caps. The SLI reads the built-in agents and the charts make
# go first: ClickHouse pauses a query of a higher number while one of a lower is running. A drill-down's
# raw-span read (count_spans, and find_spans on a budget) can scan days of spans on a click, so it runs behind
# them, on less memory than the profile allows and on its own time, and many at once can't hold the agents'
# reads up. A find_spans without a budget (the Traces pages') keeps the profile's settings, as it always has.
SLI_SETTINGS: dict[str, Any] = {"priority": 1}
RAW_SPAN_SETTINGS: dict[str, Any] = {"priority": 10, "max_memory_usage": 128 * 1024 * 1024}

# A key's first request closer than this to the end of the read is read to the minute.
_EXACT_FIRST_REQUEST = timedelta(hours=73)
# Server errors that mean "this query cost too much": 422, the caller narrows it.
_LIMIT_CODES = {
    158,  # TOO_MANY_ROWS
    159,  # TIMEOUT_EXCEEDED
    160,  # TOO_SLOW
    241,  # MEMORY_LIMIT_EXCEEDED
    307,  # TOO_MANY_BYTES
    396,  # TOO_MANY_ROWS_OR_BYTES
}
# Server errors that mean "ClickHouse can't answer right now": 503, retry.
_UNAVAILABLE_CODES = {
    3,  # UNEXPECTED_END_OF_FILE
    32,  # ATTEMPT_TO_READ_AFTER_EOF
    60,  # UNKNOWN_TABLE (not migrated yet)
    81,  # UNKNOWN_DATABASE (not migrated yet)
    202,  # TOO_MANY_SIMULTANEOUS_QUERIES
    209,  # SOCKET_TIMEOUT
    210,  # NETWORK_ERROR
    252,  # TOO_MANY_PARTS
    394,  # QUERY_WAS_CANCELLED
    497,  # ACCESS_DENIED (users not created yet)
    516,  # AUTHENTICATION_FAILED (users not created yet)
}
# TTLs by table: (expression template, which retention setting). Only tables the retention run
# can't drop by partition; a change is applied to their existing rows too, and a setting that keeps
# rows forever (0 or less, say) removes the TTL (_ttl_days).
_TTLS = {
    "op_latest": ("toDateTime(last_seen) + INTERVAL {days} DAY", "raw_days"),
    "service_workloads": ("toDateTime(last_seen) + INTERVAL {days} DAY", "raw_days"),
}
# The oldest time a read of a table kept forever starts from.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
# Where ClickHouse's DateTime ends. A TTL time past it wraps round to one long gone, so the row expires
# at once. A TTL is kept only while rows written for _TTL_HEADROOM after the run expire before it: the
# runs in between, every RETENTION_INTERVAL_HOURS, remove it once that stops being so.
_DATETIME_END = datetime(2106, 2, 7, 6, 28, 15, tzinfo=timezone.utc)
_TTL_HEADROOM = timedelta(days=366)


def _partition_end(partition_id: str) -> datetime | None:
    """When a day (YYYYMMDD) or month (YYYYMM) partition ends, None for any other id."""
    if not partition_id.isdigit() or len(partition_id) not in (6, 8):
        return None
    try:
        if len(partition_id) == 8:
            return datetime.strptime(partition_id, "%Y%m%d").replace(tzinfo=timezone.utc) + DAY
        month = datetime.strptime(partition_id, "%Y%m").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return (month + timedelta(days=32)).replace(day=1)


def _minute_horizon(days: int) -> timedelta:
    """How far back minutes are read from a table kept ``days``: MINUTE_HORIZON, or less where it keeps
    less (0 or less keeps it forever)."""
    return timedelta(days=days) if 0 < days < MINUTE_HORIZON.days else MINUTE_HORIZON


def _ttl_days(days: int, now: datetime) -> int | None:
    """The days of a TTL keeping rows ``days`` as of ``now``; None for no TTL, keeping them forever: where
    the setting keeps everything (kept_from), or where a row's expiry would pass _DATETIME_END."""
    if kept_from(days, now) is None:
        return None
    try:
        expires = now + _TTL_HEADROOM + timedelta(days=days)
    except OverflowError:
        return None
    return days if expires < _DATETIME_END else None


# The text a list parameter sends in one query: the HTTP interface takes each parameter as a form field, and the
# server refuses a field over http_max_field_value_size (128 KiB by default). A longer list goes in runs (_runs).
_LIST_FIELD_TEXT = 32_000


def _runs(items: Sequence[Any], budget: int = _LIST_FIELD_TEXT) -> list[list[Any]]:
    """``items`` in order, in runs whose text stays under ``budget``; one empty run for none."""
    runs: list[list[Any]] = [[]]
    size = 0
    for item in items:
        text = len(str(item)) + 4  # its quotes and comma, and some escapes
        if runs[-1] and size + text > budget:
            runs.append([])
            size = 0
        runs[-1].append(item)
        size += text
    return runs


def _held(start: datetime, held_from: datetime | None, end: datetime) -> datetime:
    """Where a read of [start, end) starts counting: no earlier than ``held_from`` (None: all of it is held)."""
    return min(max(start, held_from), end) if held_from is not None else min(start, end)


def _ts(value: datetime) -> str:
    """A time as a DateTime64(6, 'UTC') parameter."""
    return to_utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def _map_error(exc: Exception, *, writing: bool = False) -> Exception:
    """The store error a client error means, or the error itself when it's a bug.

    Any server error on a read means the store can't answer: an unknown code (out of memory,
    out of disk, a replica gone) must not read as "no data". On a write an unknown code stays
    as it is: it can be about that batch, and retrying won't help it.
    """
    from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

    code = getattr(exc, "code", None)
    if code in _LIMIT_CODES:
        return TelemetryQueryLimitError(f"ClickHouse refused the query's cost (code {code})")
    if (
        isinstance(exc, (OperationalError, OSError, asyncio.TimeoutError))
        or code in _UNAVAILABLE_CODES
        or (isinstance(exc, DatabaseError) and (code is None or not writing))
    ):
        if code is not None and code not in _UNAVAILABLE_CODES:
            logger.warning("ClickHouse answered an unmapped error, code %s: %s", code, exc)
        return TelemetryStoreUnavailableError(f"ClickHouse unavailable: {type(exc).__name__} (code {code})")
    return exc


def _span_from_row(row: Sequence[Any]) -> SpanRecord:
    (end, start, trace_id, span_id, parent, service, operation, kind, status_code, is_error,
     status_message, duration_ms, weight, strings, numbers, bools, resource, events) = row
    return SpanRecord(
        trace_id=trace_id, span_id=span_id, parent_span_id=parent, service_name=service,
        operation_name=operation, span_kind=kind, start_time=to_utc(start), end_time=to_utc(end),
        duration_ms=duration_ms, status_code=status_code, status_message=status_message,
        is_error=bool(is_error), sample_weight=weight,
        attributes=join_typed(strings, numbers, bools), resource_attributes=dict(resource),
        events=json.loads(events) if events else [],
    )


def _log_from_row(row: Sequence[Any]) -> LogRecord:
    (when, service, severity_text, severity_number, trace_id, span_id, event_type, body,
     strings, numbers, bools, resource) = row
    return LogRecord(
        timestamp=to_utc(when), service_name=service, severity_text=severity_text,
        severity_number=severity_number, trace_id=trace_id, span_id=span_id, event_type=event_type,
        body=body, attributes=join_typed(strings, numbers, bools), resource_attributes=dict(resource),
    )


def _key_params(keys: Sequence[OperationKey]) -> dict[str, list[str]]:
    services, whole_services, operations = split_keys(keys)
    return {"services": services, "whole_services": whole_services, "operations": operations}


def _span_key(query: SpanQuery) -> tuple[str, dict[str, str]]:
    """Which raw-span template a lookup reads (the key it names: the tenant, a service or one operation),
    and that key's parameters."""
    if query.operation_name is not None:
        return "operation", {"service": query.service_name or "", "operation": query.operation_name}
    if query.service_name:
        return "service", {"service": query.service_name}
    return "tenant", {}


def _span_filters(query: SpanQuery) -> dict[str, Any]:
    """The parameters of the filters every raw-span lookup applies to each span (queries._SPAN_FILTERS)."""
    return {
        "entry_only": query.entry_only, "errors_only": query.errors_only, "min_duration_ms": query.min_duration_ms,
        "over_bucket": query.over_bucket, "weighted_only": query.weighted_only,
    }


def _times(
    rows: Sequence[Sequence[Any]], convert: Callable[[datetime], datetime] = lambda when: when,
) -> tuple[dict[tuple[str, str], datetime], dict[tuple[str, str], datetime]]:
    """(service, operation, entry spans' time or None, others' time or None) rows, as a time per
    operation for each of the two."""
    entries: dict[tuple[str, str], datetime] = {}
    others: dict[tuple[str, str], datetime] = {}
    for service, operation, entry, other in rows:
        if entry is not None:
            entries[(service, operation)] = convert(to_utc(entry))
        if other is not None:
            others[(service, operation)] = convert(to_utc(other))
    return entries, others


def _cell(counts: Sequence[float], latency: Sequence[dict] | None = None) -> SliCell:
    """A cell from a row's four counts (queries._COUNTS), and its two histograms when it read them."""
    entry, other = latency or ({}, {})
    return SliCell(
        total=float(counts[0]), errors=float(counts[1]),
        other_total=float(counts[2]), other_errors=float(counts[3]),
        latency={int(k): float(v) for k, v in entry.items()},
        other_latency={int(k): float(v) for k, v in other.items()},
    )


class ClickHouseTelemetryStore(TelemetryStore):
    """Telemetry in ClickHouse; Postgres (``storage_backend``) only for secrets and the migration lock."""

    name = "clickhouse"

    def __init__(
        self,
        storage_backend: Any,
        *,
        url: str,
        database: str,
        admin_user: str,
        admin_password: str,
        migrate: bool,
        retention: RetentionSettings,
        async_insert_busy_timeout_ms: int = 200,
        connector_limit: int | None = None,
    ) -> None:
        parts = urlsplit(url)
        self._host = parts.hostname or "localhost"
        self._port = parts.port or (8443 if parts.scheme == "https" else 8123)
        self._secure = parts.scheme == "https"
        self._database = identifier(database)
        self._admin_user = identifier(admin_user)
        self._admin_password = admin_password
        self._storage = storage_backend
        self._migrate = migrate
        self._retention = retention
        self._connector_limit = connector_limit
        self._insert_settings = {
            "async_insert": 1,
            "wait_for_async_insert": 1,
            "async_insert_busy_timeout_ms": async_insert_busy_timeout_ms,
            "async_insert_busy_timeout_max_ms": async_insert_busy_timeout_ms,
            "async_insert_use_adaptive_busy_timeout": 0,
        }
        self._writer: Any = None
        self._reader: Any = None
        self._admin: Any = None
        self._reconnect_task: asyncio.Task | None = None
        self._applied_ttls: dict[str, int] | None = None
        self._started_at: datetime | None = None  # when the first migration ran (read at connect)

    # -- lifecycle -------------------------------------------------------------------

    async def initialize(self) -> None:
        try:
            await self._connect()
        except MigrationError:
            raise
        except Exception as exc:
            logger.warning(
                "ClickHouse at %s:%s unreachable (%s); starting without it and retrying in the background",
                self._host, self._port, type(exc).__name__,
            )
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _client(
        self, username: str, password: str, database: str | None, *, connector_limit: int | None = None,
        send_receive_timeout: int | None = None,
    ) -> Any:
        import clickhouse_connect

        return await clickhouse_connect.get_async_client(
            host=self._host, port=self._port, secure=self._secure, username=username,
            password=password, database=database, connector_limit=connector_limit,
            **({"send_receive_timeout": send_receive_timeout} if send_receive_timeout is not None else {}),
        )

    async def _connect(self) -> None:
        from agenttel_server.platform.secrets_bootstrap import ensure_platform_secret

        ingest_password = await ensure_platform_secret(self._storage.db, INGEST_PASSWORD_SECRET)
        reader_password = await ensure_platform_secret(self._storage.db, READER_PASSWORD_SECRET)
        if self._migrate:
            bootstrap = await self._client(self._admin_user, self._admin_password, None)
            try:
                applied = await run_migrations(
                    bootstrap, self._storage.pool, database=self._database, admin_user=self._admin_user,
                    ingest_password=ingest_password, reader_password=reader_password,
                )
            finally:
                await bootstrap.close()
            if applied:
                logger.info("ClickHouse migrations applied: %s", ", ".join(applied))
        # Every client this attempt opens is closed if a later step fails: a reconnect
        # loop retrying every few seconds would otherwise leak a set of sessions each time.
        opened: list[Any] = []
        try:
            admin = None
            if self._migrate:
                admin = await self._client(self._admin_user, self._admin_password, self._database)
                opened.append(admin)
            # Only the writer is capped: the in-flight limit is about ingest, not reads.
            writer = await self._client(
                INGEST_USER, ingest_password, self._database, connector_limit=self._connector_limit,
            )
            opened.append(writer)
            reader = await self._client(
                READER_USER, reader_password, self._database, send_receive_timeout=READER_SEND_RECEIVE_TIMEOUT_SEC,
            )
            opened.append(reader)
            started = (await reader.query("SELECT minOrNull(applied_at) FROM schema_migrations")).result_rows
        except BaseException:
            await self._close_clients(opened)
            raise
        self._started_at = to_utc(started[0][0]) if started and started[0][0] is not None else None
        previous = (self._writer, self._reader, self._admin)
        self._writer, self._reader, self._admin = writer, reader, admin
        await self._close_clients(previous)
        logger.info("ClickHouse telemetry store connected (%s:%s/%s)", self._host, self._port, self._database)

    async def _reconnect_loop(self) -> None:
        attempt = 0
        while self._reader is None:
            await asyncio.sleep(RECONNECT_BACKOFF_SEC[min(attempt, len(RECONNECT_BACKOFF_SEC) - 1)])
            attempt += 1
            try:
                await self._connect()
            except MigrationError:
                logger.exception("ClickHouse migration failed; the store stays unavailable")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("ClickHouse still unreachable (%s)", type(exc).__name__)

    async def close(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        clients = (self._writer, self._reader, self._admin)
        self._writer = self._reader = self._admin = None
        await self._close_clients(clients)

    @staticmethod
    async def _close_clients(clients: Sequence[Any]) -> None:
        for client in clients:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    logger.debug("closing a ClickHouse client failed", exc_info=True)

    async def health(self) -> StoreHealth:
        try:
            await self._query("SELECT 1", {})
            return StoreHealth(ok=True, backend=self.name)
        except TelemetryStoreUnavailableError as exc:
            return StoreHealth(ok=False, backend=self.name, detail=str(exc))

    # -- plumbing ----------------------------------------------------------------------

    def _require(self, client: Any, what: str) -> Any:
        if client is None:
            raise TelemetryStoreUnavailableError(f"ClickHouse {what} not connected")
        return client

    async def _query(self, sql: str, params: dict[str, Any], *, settings: dict[str, Any] | None = None) -> list[tuple]:
        reader = self._require(self._reader, "reader")
        try:
            return list((await reader.query(sql, parameters=params, settings=settings)).result_rows)
        except Exception as exc:
            raise _map_error(exc) from exc

    async def _insert(
        self, table: str, rows: list[list[Any]], columns: Sequence[str], token: str | None = None,
    ) -> None:
        if not rows:
            return
        writer = self._require(self._writer, "writer")
        settings = dict(self._insert_settings)
        if token is not None:
            settings.update(insert_deduplication_token=token, async_insert_deduplicate=1)
        try:
            await writer.insert(table, rows, column_names=list(columns), settings=settings)
        except Exception as exc:
            raise _map_error(exc, writing=True) from exc

    async def _admin_command(self, sql: str, params: dict[str, Any] | None = None) -> None:
        admin = self._require(self._admin, "admin (worker role only)")
        try:
            await admin.command(sql, parameters=params or None)
        except Exception as exc:
            raise _map_error(exc, writing=True) from exc

    @property
    def started_at(self) -> datetime | None:
        """When this store began holding telemetry: its first migration (None until connected)."""
        return self._started_at

    @staticmethod
    def _horizon(days: int, now: datetime) -> datetime | None:
        """The oldest time a table kept ``days`` holds as of ``now``; None while it keeps everything."""
        return kept_from(days, now)

    def _sli_minute_horizon(self) -> timedelta:
        return _minute_horizon(self._retention.minute_rollup_days)

    def _sli_horizon(self, resolution: timedelta, now: datetime) -> datetime | None:
        """The oldest time the rollup a resolution reads still keeps, as of the read's ``now``."""
        return self._horizon(
            self._retention.minute_rollup_days if resolution == MINUTE else self._retention.hourly_rollup_days, now,
        )

    def _sli_held_from(self, resolution: timedelta, now: datetime) -> datetime | None:
        """Where a series read from that rollup starts counting as of ``now`` (``series.first_counted``): the first
        whole bucket it still keeps, and no earlier than the bucket the store began in. ``sli_inside`` reads from
        ``_sli_kept_from`` instead, by retention alone."""
        return first_counted(resolution, horizon=self._sli_horizon(resolution, now), store_start=self._started_at)

    def _sli_kept_from(self, resolution: timedelta, now: datetime) -> datetime | None:
        """The first whole bucket that rollup still keeps as of ``now``, by retention alone."""
        return first_counted(resolution, horizon=self._sli_horizon(resolution, now))

    def _span_horizon(self, now: datetime) -> datetime | None:
        """The oldest span time raw retention keeps as of ``now``: the retention run drops the days before
        it, and reads never return what's left of the day it falls in."""
        return self._horizon(self._retention.raw_days, now)

    # -- writes ------------------------------------------------------------------------

    async def write_spans(
        self, tenant_id: str, spans: Sequence[SpanRecord], *, dedup_token: str | None = None,
    ) -> None:
        rows = []
        for span in spans:
            strings, numbers, bools = split_typed(span.attributes)
            rows.append([
                tenant_id, to_utc(span.end_time), to_utc(span.start_time), span.trace_id, span.span_id,
                span.parent_span_id, span.service_name, span.operation_name, span.span_kind,
                span.status_code, int(span.is_error), span.status_message, float(span.duration_ms),
                float(span.sample_weight), strings, numbers, bools,
                {str(k): str(v) for k, v in span.resource_attributes.items()},
                json.dumps(span.events, default=str),
            ])
        token = f"{tenant_id}/spans/{dedup_token}" if dedup_token else None
        await self._insert("spans", rows, queries.SPAN_COLUMNS, token)

    async def write_logs(
        self, tenant_id: str, logs: Sequence[LogRecord], *, dedup_token: str | None = None,
    ) -> None:
        rows = []
        for record in logs:
            strings, numbers, bools = split_typed(record.attributes)
            rows.append([
                tenant_id, to_utc(record.timestamp), record.service_name, record.severity_text,
                record.severity_number, record.trace_id, record.span_id, record.event_type, record.body,
                strings, numbers, bools, {str(k): str(v) for k, v in record.resource_attributes.items()},
            ])
        token = f"{tenant_id}/logs/{dedup_token}" if dedup_token else None
        await self._insert("logs", rows, queries.LOG_COLUMNS, token)

    async def write_metric_points(
        self, tenant_id: str, points: Sequence[MetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        rows = [
            [tenant_id, p.service_name, p.operation_name, p.metric_name, to_utc(p.timestamp), float(p.value)]
            for p in points
        ]
        token = f"{tenant_id}/metric_points/{dedup_token}" if dedup_token else None
        await self._insert("metric_points", rows, queries.METRIC_POINT_COLUMNS, token)

    async def write_k8s_metric_points(
        self, tenant_id: str, points: Sequence[K8sMetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        rows = [
            [
                tenant_id, to_utc(p.timestamp), p.cluster, p.namespace, p.object_kind, p.object_name, p.pod, p.node,
                p.workload_kind, p.workload_name, p.metric_name, attributes_text(p.attributes),
                {str(k): str(v) for k, v in p.resource_attributes.items()}, float(p.value), p.service_name,
            ]
            for p in points
        ]
        token = f"{tenant_id}/k8s_metric_points/{dedup_token}" if dedup_token else None
        await self._insert("k8s_metric_points", rows, queries.K8S_METRIC_POINT_COLUMNS, token)

    async def write_k8s_events(
        self, tenant_id: str, events: Sequence[K8sEvent], *, dedup_token: str | None = None,
    ) -> None:
        rows = [
            [
                tenant_id, to_utc(e.seen_at), e.cluster, e.namespace, e.uid, e.object_kind, e.object_name, e.reason,
                e.type, int(e.count), to_utc(e.first_seen), [code.value for code in e.detail_codes],
            ]
            for e in events
        ]
        token = f"{tenant_id}/k8s_events/{dedup_token}" if dedup_token else None
        await self._insert("k8s_events", rows, queries.K8S_EVENT_COLUMNS, token)

    # -- SLIs ----------------------------------------------------------------------------

    async def sli_series(
        self,
        tenant_id: str,
        keys: Sequence[OperationKey],
        start: datetime,
        end: datetime,
        step: timedelta,
        *,
        with_p50: bool = False,
        with_latency: bool = False,
        with_p99: bool = True,
        all_spans: bool = False,
        resolution: timedelta | None = None,
        from_range_start: bool = False,
        lookup: bool = False,  # the reader profile's time limit holds every read already, sli_breakdown's too
        now: datetime | None = None,
    ) -> dict[OperationKey, SliSeries]:
        check_keys(keys)
        now = present(now)
        plan = plan_series(
            start, end, step, now=now, minute_horizon=self._sli_minute_horizon(), resolution=resolution,
            from_range_start=from_range_start,
        )
        if not keys:
            return {}
        return await self._series(
            tenant_id, keys, plan, now, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            all_spans=all_spans,
        )

    async def _entry_rule(self, tenant_id: str, keys: Sequence[OperationKey], now: datetime) -> EntryRule:
        """The keys that count only their entry spans (series.py)."""
        cutoff = entry_cutoff(now, self._sli_horizon(HOUR, now))
        rows = await self._query(queries.SLI_ENTRY_OPS, {
            "tenant_id": tenant_id,
            **_key_params(keys),
            "since": _ts(cutoff),
        }, settings=SLI_SETTINGS)
        return EntryRule.decided(keys, ((service, operation) for service, operation in rows), now, cutoff)

    async def _series(
        self, tenant_id: str, keys: Sequence[OperationKey], plan: SeriesPlan, now: datetime, *,
        with_p50: bool = False, with_latency: bool = False, with_p99: bool = True, all_spans: bool = False,
        by_retention: bool = False,
    ) -> dict[OperationKey, SliSeries]:
        # Buckets past retention read as empty, even while their partition is still on disk: the
        # retention run drops sli_minute a whole day and sli_hour a whole month at a time. So do
        # those before the store began, as in sli_window, unless ``by_retention``.
        held_from = (self._sli_kept_from if by_retention else self._sli_held_from)(plan.resolution, now)
        held = _held(plan.counts_from, held_from, plan.end)
        counts_only = not (with_p50 or with_latency or with_p99)
        rows = await self._query((queries.SLI_SERIES_COUNTS if counts_only else queries.SLI_SERIES)[plan.resolution], {
            "tenant_id": tenant_id,
            **_key_params(keys),
            "start": _ts(held),
            "end": _ts(plan.end),
            "step": int(plan.step.total_seconds()),
        }, settings=SLI_SETTINGS)
        cells = {
            (row[0], row[1], to_utc(row[2])): _cell(row[3:7], None if counts_only else row[7:9])
            for row in rows
        }
        return assemble_series(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            rule=ALL_SPANS if all_spans else await self._entry_rule(tenant_id, keys, now),
        )

    async def sli_breakdown(
        self,
        tenant_id: str,
        key: OperationKey,
        start: datetime,
        end: datetime,
        step: timedelta,
        *,
        resolution: timedelta,
        rank: SliRank,
        max_operations: int = MAX_BREAKDOWN_OPERATIONS,
        all_spans: bool = False,
        from_range_start: bool = False,
        now: datetime,
    ) -> SliBreakdown:
        now = present(now)
        plan = plan_breakdown(
            start, end, step, now=now, resolution=resolution, max_operations=max_operations,
            from_range_start=from_range_start,
        )
        # The rule first: the query ranks and counts by it. Held as _series holds a series.
        rule = ALL_SPANS if all_spans else await self._entry_rule(tenant_id, [key], now)
        held = _held(plan.counts_from, self._sli_held_from(plan.resolution, now), plan.end)
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "service": key.service_name,
            "start": _ts(held),
            "end": _ts(plan.end),
            "step": int(plan.step.total_seconds()),
            "only_entries": key in rule.keys,
            "max_operations": max_operations,
        }
        if key.operation_name is not None:
            params["operation"] = key.operation_name
        if rank.over_bucket is not None:
            params["over_bucket"] = rank.over_bucket
        shape = "service" if key.operation_name is None else "operation"
        rows = await self._query(queries.SLI_BREAKDOWN[(plan.resolution, shape, rank.by)], params, settings=SLI_SETTINGS)
        named: dict[CellKey, SliCell] = {}
        others: dict[datetime, SliCell] = {}
        operations = 0
        for row in rows:
            cell, bucket = _cell(row[3:7], row[7:9]), to_utc(row[2])
            if row[0]:
                named[(key.service_name, row[1], bucket)] = cell
            else:
                others[bucket] = cell
            operations = int(row[9])
        left_over = max(0, operations - len({operation for _, operation, _ in named}))
        return assemble_breakdown(
            plan, key, named, rule=rule, rank=rank, max_operations=max_operations, folded=(others, left_over),
        )

    async def sli_window(
        self,
        tenant_id: str,
        keys: Sequence[OperationKey],
        start: datetime,
        end: datetime,
        *,
        with_p50: bool = False,
        with_latency: bool = False,
        with_p99: bool = True,
        all_spans: bool = False,
        now: datetime | None = None,
    ) -> dict[OperationKey, SliBucket]:
        check_keys(keys)
        now = present(now)
        plan = self._window_plan(start, end, now)
        if not keys:
            return {}
        counts_only = not (with_p50 or with_latency or with_p99)
        rows = await self._query((queries.SLI_WINDOW_COUNTS if counts_only else queries.SLI_WINDOW)[plan.resolution], {
            "tenant_id": tenant_id,
            **_key_params(keys),
            "start": _ts(plan.start),
            "end": _ts(plan.end),
        }, settings=SLI_SETTINGS)
        cells = {
            (row[0], row[1]): _cell(row[2:6], None if counts_only else row[6:8])
            for row in rows
        }
        return assemble_window(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            rule=ALL_SPANS if all_spans else await self._entry_rule(tenant_id, keys, now),
        )

    def _window_plan(self, start: datetime, end: datetime, now: datetime) -> WindowPlan:
        minute_horizon = self._sli_minute_horizon()
        return plan_window(
            start, end, now=now, minute_horizon=minute_horizon, store_start=self._started_at,
            horizon=self._sli_horizon(resolution_for(start, now, minute_horizon), now),
        )

    async def sli_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        return self._sli_horizon(HOUR, present(now))

    async def sli_held_from(self, resolution: timedelta, *, now: datetime | None = None) -> datetime | None:
        check_resolution(resolution)
        return self._sli_held_from(resolution, present(now))

    async def span_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        return self._span_horizon(present(now))

    async def sli_window_start(self, start: datetime, end: datetime, *, now: datetime | None = None) -> datetime:
        return self._window_plan(start, end, present(now)).start

    async def sli_inside(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, with_latency: bool = False, now: datetime | None = None,
    ) -> dict[OperationKey, list[SliBucket]]:
        check_keys(keys)
        if not keys:
            return {}
        now = present(now)
        # Minute rollups are kept far longer than the 7 days default reads use them for.
        plans = plan_inside(start, end, minutes_from=self._sli_horizon(MINUTE, now))
        return join_inside(keys, [
            await self._series(tenant_id, keys, plan, now, with_latency=with_latency, by_retention=True)
            for plan in plans
        ])

    async def sli_last_bucket(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        check_keys(keys)
        now = present(now)
        plan = plan_series(start, end, step, now=now, minute_horizon=self._sli_minute_horizon())
        if not keys:
            return {}
        held = _held(plan.start, self._sli_held_from(plan.resolution, now), plan.end)
        rows = await self._query(queries.SLI_LAST[plan.resolution], {
            "tenant_id": tenant_id, **_key_params(keys), "start": _ts(held), "end": _ts(plan.end),
        }, settings=SLI_SETTINGS)
        lasts, others = _times(rows, lambda when: floor_to(when, plan.step))
        return last_by_key(keys, lasts, others, (await self._entry_rule(tenant_id, keys, now)).keys)

    async def sli_first_request(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        """The hourly rollup says when a long-lived key began; a key that began in the last
        3 days, where coverage turns on minutes, is read again from the minute rollup."""
        check_keys(keys)
        if not keys:
            return {}
        start, end, now = to_utc(start), to_utc(end), present(now)
        params = {"tenant_id": tenant_id, **_key_params(keys), "end": _ts(end)}
        # Retention alone: when the store began can be inside an hour, whose minutes are still read below.
        hours_held = self._sli_kept_from(HOUR, now)
        rows = await self._query(queries.SLI_FIRST[HOUR], {
            **params, "start": _ts(max(floor_to(start, HOUR), hours_held) if hours_held else floor_to(start, HOUR)),
        }, settings=SLI_SETTINGS)
        firsts, others = _times(rows)
        recent = [
            {pair: first for pair, first in part.items() if first >= end - _EXACT_FIRST_REQUEST}
            for part in (firsts, others)
        ]
        soonest = min((first for part in recent for first in part.values()), default=None)
        minutes_held = self._sli_kept_from(MINUTE, now)
        if soonest is not None and (minutes_held is None or soonest >= minutes_held):
            rows = await self._query(
                queries.SLI_FIRST[MINUTE], {**params, "start": _ts(max(start, soonest))}, settings=SLI_SETTINGS,
            )
            for part, part_recent, exact in zip((firsts, others), recent, _times(rows)):
                for pair in part_recent:
                    # An hourly bucket can hold requests only from before `start` or after `end`.
                    if pair in exact:
                        part[pair] = exact[pair]
                    else:
                        del part[pair]
        return first_by_key(keys, firsts, others, (await self._entry_rule(tenant_id, keys, now)).keys)

    async def history_start(self, tenant_id: str, *, now: datetime | None = None) -> datetime | None:
        rows = await self._query(queries.HISTORY_START, {
            "tenant_id": tenant_id,
            "horizon": _ts(self._sli_horizon(HOUR, present(now)) or _EPOCH),
        }, settings=SLI_SETTINGS)
        oldest = rows[0][0] if rows else None
        if oldest is None:
            return None
        oldest = to_utc(oldest)
        # Nothing is complete before the store began holding telemetry.
        return max(oldest, floor_to(self._started_at, MINUTE)) if self._started_at else oldest

    # -- traces and logs -------------------------------------------------------------

    async def get_trace(self, tenant_id: str, trace_id: str) -> list[SpanRecord]:
        rows = await self._query(queries.GET_TRACE, {
            "tenant_id": tenant_id, "trace_id": trace_id,
            "horizon": _ts(self._span_horizon(present(None)) or _EPOCH),
        })
        return [_span_from_row(row) for row in rows]

    async def find_traces(self, tenant_id: str, query: TraceQuery) -> list[TraceSummary]:
        check_limit(query.limit, MAX_TRACES)
        now = present(None)
        start, end = lookup_window(query.start, query.end, now=now)
        start = _held(start, self._span_horizon(now), end)
        if start >= end:
            return []
        window = {"tenant_id": tenant_id, "start": _ts(start), "end": _ts(end)}
        trace_ids = [row[0] for row in await self._query(queries.FIND_TRACE_IDS, {
            **window,
            "service": query.service_name,
            "errors_only": query.errors_only,
            "min_duration_ms": query.min_duration_ms,
            "limit": query.limit,
        })]
        if not trace_ids:
            return []
        rows = await self._query(queries.TRACE_SPANS, {**window, "trace_ids": trace_ids})
        traces: dict[str, list[SpanRecord]] = {}
        for row in rows:
            span = _span_from_row(row)
            traces.setdefault(span.trace_id, []).append(span)
        summaries = [summarize_trace(t, spans) for t, spans in traces.items()]
        summaries.sort(key=lambda t: (t.start_time, t.trace_id), reverse=True)
        return summaries[: query.limit]

    def _span_window(self, query: SpanQuery, now: datetime | None) -> tuple[datetime, datetime] | None:
        """A raw-span lookup's [start, end) as of the caller's now, from the raw retention's horizon on; None
        when nothing of it is held."""
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = _held(start, self._span_horizon(now), end)
        return (start, end) if start < end else None

    async def find_spans(
        self, tenant_id: str, query: SpanQuery, *, now: datetime | None = None, budget: float | None = None,
    ) -> list[SpanRecord]:
        check_limit(query.limit, MAX_SPANS)
        window = self._span_window(query, now)
        if window is None:
            return []
        shape, key = _span_key(query)
        clock = asyncio.get_running_loop()
        deadline = clock.time() + budget if budget is not None else None

        def settings() -> dict[str, Any] | None:
            """The next read's: the profile's without a budget; on one, behind the SLI reads, with what's left
            of it, so both reads together keep to it."""
            if deadline is None:
                return None
            left = deadline - clock.time()
            if left < 0.001:
                raise TelemetryQueryLimitError("the span lookup ran out of its time between its two reads")
            return {**RAW_SPAN_SETTINGS, "max_execution_time": round(left, 3), "timeout_overflow_mode": "throw"}

        # The keys first, newest or slowest, from narrow columns; twice the limit, for a retried batch's
        # duplicates, dropped here. Each row ends with the span's service, operation, time, trace id and span id.
        rows = await self._query(queries.FIND_SPAN_KEYS[(query.order.value, shape)], {
            "tenant_id": tenant_id, **key, "start": _ts(window[0]), "end": _ts(window[1]), **_span_filters(query),
            "limit": query.limit * 2,
        }, settings=settings())
        places: dict[tuple[str, str], tuple[str, str, datetime]] = {}
        for *_, service, operation, when, trace_id, span_id in rows:
            places.setdefault((trace_id, span_id), (service, operation, to_utc(when)))
        chosen = list(places)[: query.limit]
        if not chosen:
            return []
        times = [places[pair][2] for pair in chosen]
        # Then their rows, by their places in the sorting key.
        found = await self._query(queries.FIND_SPAN_ROWS[shape], {
            "tenant_id": tenant_id, **key, "oldest": _ts(min(times)), "newest": _ts(max(times)),
            "places": sorted({(service, operation, _ts(when)) for service, operation, when in (places[p] for p in chosen)}),
            "spans": chosen,
        }, settings=settings())
        spans = {(span.trace_id, span.span_id): span for span in map(_span_from_row, found)}
        return [spans[pair] for pair in chosen if pair in spans]

    async def count_spans(
        self, tenant_id: str, query: SpanQuery, *, by: SpanGroupBy | None = None, cap: int = MAX_SPAN_COUNT,
        now: datetime | None = None,
    ) -> SpanCount:
        check_limit(cap, MAX_SPAN_COUNT)
        window = self._span_window(query, now)
        if window is None:
            return span_count([], cap=cap, by=by)
        shape, key = _span_key(query)
        params = {
            "tenant_id": tenant_id, **key, "start": _ts(window[0]), "end": _ts(window[1]), **_span_filters(query),
            "cap": cap,
        }
        # On its own time, and past it the error, not 'break': a count cut short would look whole.
        settings = {**RAW_SPAN_SETTINGS, "max_execution_time": SPAN_COUNT_SECONDS, "timeout_overflow_mode": "throw"}
        if by == SpanGroupBy.STATUS:
            rows = await self._query(queries.COUNT_SPANS_BY_STATUS[shape], params, settings=settings)
            return span_count(
                ((http or None, grpc if grpc >= 0 else None, spans, weight, heaviest)
                 for http, grpc, spans, weight, heaviest in rows),
                cap=cap, by=by,
            )
        rows = await self._query(queries.COUNT_SPANS[shape], params, settings=settings)
        return span_count(((None, None, *row) for row in rows), cap=cap, by=by)

    async def search_logs(self, tenant_id: str, query: LogQuery) -> list[LogRecord]:
        check_limit(query.limit, MAX_LOGS)
        now = present(None)
        start, end = lookup_window(query.start, query.end, now=now)
        start = _held(start, self._horizon(self._retention.log_days, now), end)
        if start >= end:
            return []
        rows = await self._query(queries.SEARCH_LOGS, {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end),
            "service": query.service_name, "trace_id": query.trace_id,
            "min_severity": query.min_severity_number, "text": query.text, "limit": query.limit,
        })
        return [_log_from_row(row) for row in rows]

    # -- metric points -------------------------------------------------------------------

    async def metric_series(
        self,
        tenant_id: str,
        service_name: str,
        operation_name: str | None,
        metric_name: str,
        start: datetime,
        end: datetime,
        step: timedelta,
        *,
        now: datetime | None = None,
    ) -> list[MetricBucket]:
        # Minute buckets read raw points, kept for raw_days; hourly ones the hourly rollup.
        now = present(now)
        plan = plan_series(start, end, step, now=now, minute_horizon=_minute_horizon(self._retention.raw_days))
        days = self._retention.raw_days if plan.resolution == MINUTE else self._retention.hourly_rollup_days
        horizon = self._horizon(days, now)
        held = _held(plan.start, ceil_to(horizon, plan.resolution) if horizon else None, plan.end)
        rows = await self._query(queries.METRIC_SERIES[plan.resolution], {
            "tenant_id": tenant_id, "service": service_name, "metric": metric_name,
            "operation": operation_name, "start": _ts(held), "end": _ts(plan.end),
            "step": int(plan.step.total_seconds()),
        })
        return [
            MetricBucket(start=to_utc(b), count=int(count), sum=float(total), min=float(low), max=float(high))
            for b, count, total, low, high in rows
        ]

    async def k8s_metric_values(
        self, tenant_id: str, query: K8sMetricQuery, *, now: datetime | None = None,
    ) -> K8sMetricValues:
        check_k8s_metric_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = _held(start, self._horizon(self._retention.raw_days, now), end)
        if start >= end:
            return K8sMetricValues(values=[], capped=False)
        rows = await self._query(queries.K8S_METRIC_VALUES, {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end), "namespace": query.namespace,
            "object_kind": query.object_kind, "workload_kind": query.workload_kind,
            "workload_name": query.workload_name, "metrics": list(query.metric_names or ()),
            "limit": query.limit + 1,
        })
        values = [
            K8sMetricValue(
                cluster=cluster, namespace=namespace, object_kind=object_kind, object_name=object_name, pod=pod,
                metric_name=metric_name, attributes=json.loads(attributes) if attributes else {}, node=node,
                workload_kind=workload_kind, workload_name=workload_name, resource_attributes=dict(resource),
                count=int(count), first_value=float(first), last_value=float(last), min=float(low),
                max=float(high), sum=float(total), first_at=to_utc(first_at), last_at=to_utc(last_at),
            )
            for (cluster, namespace, object_kind, object_name, pod, metric_name, attributes, count, first, last,
                 low, high, total, first_at, last_at, node, workload_kind, workload_name, resource)
            in rows[: query.limit]
        ]
        return K8sMetricValues(values=values, capped=len(rows) > query.limit)

    async def k8s_events(
        self, tenant_id: str, query: K8sEventQuery, *, now: datetime | None = None,
    ) -> list[K8sEvent]:
        check_k8s_event_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = _held(start, self._horizon(self._retention.log_days, now), end)
        if start >= end:
            return []
        rows = await self._query(queries.K8S_EVENTS, {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end), "namespace": query.namespace,
            "object_kind": query.object_kind, "object_name": query.object_name,
            "reasons": list(query.reasons or ()), "warnings_only": query.warnings_only, "limit": query.limit,
        })
        return [
            K8sEvent(
                uid=uid, cluster=cluster, namespace=namespace, object_kind=object_kind, object_name=object_name,
                reason=reason, type=kind, count=int(count), seen_at=to_utc(seen), first_seen=to_utc(first),
                detail_codes=codes,
            )
            for cluster, uid, (namespace, object_kind, object_name, reason, kind, count, codes), seen, first in rows
        ]

    async def service_workloads(
        self, tenant_id: str, since: datetime, *, now: datetime | None = None,
    ) -> list[ServiceWorkload]:
        now = present(now)
        since = lookup_since(since, now=now)
        horizon = self._horizon(self._retention.raw_days, now)
        if horizon is not None:
            since = max(since, horizon)
        rows = await self._query(queries.SERVICE_WORKLOADS, {"tenant_id": tenant_id, "since": _ts(since)})
        return [
            ServiceWorkload(
                service_name=service, cluster=cluster, namespace=namespace, workload_kind=kind, workload_name=name,
                last_seen=to_utc(seen),
            )
            for service, cluster, namespace, kind, name, seen in rows
        ]

    def _raw_start(self, start: datetime, now: datetime, end: datetime) -> datetime:
        return _held(start, self._horizon(self._retention.raw_days, now), end)

    async def _owners(
        self, tenant_id: str, start: datetime, end: datetime, cluster: str | None, namespace: str | None,
    ) -> Owners:
        """The owners the k8s points in [start, end) say, in a cluster and namespace (None: any), and the clusters
        whose pods' points name a Deployment anywhere in the range (k8s.Owners)."""
        window = {"tenant_id": tenant_id, "start": _ts(start), "end": _ts(end)}
        facts = await self._query(queries.K8S_OWNER_FACTS, {**window, "cluster": cluster, "namespace": namespace})
        clusters = await self._query(queries.K8S_DEPLOYMENT_CLUSTERS, window)
        return Owners(
            (
                OwnerFact(str(c), str(ns), rs, str(kind), str(name), bool(in_pod), deployment)
                for c, ns, rs, kind, name, in_pod, deployment in facts
            ),
            (str(cluster) for (cluster,) in clusters),
        )

    async def _pods_seen(
        self, tenant_id: str, start: datetime, end: datetime, cluster: str | None, namespace: str | None,
        pods: Sequence[str] = (),
    ) -> list[PodSeen]:
        rows = [
            row for run in _runs(pods) for row in await self._query(queries.K8S_PODS, {
                "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end), "cluster": cluster,
                "namespace": namespace, "pods": run,
            })
        ]
        return [
            PodSeen(
                cluster=c, namespace=ns, pod=pod, uid=uid, node=node, replicaset=rs, workload_kind=kind,
                workload_name=name, first_at=to_utc(first), last_at=to_utc(last),
            )
            for c, ns, pod, (kind, name, rs, uid, node), first, last in rows
        ]

    async def k8s_pod_workloads(
        self, tenant_id: str, query: K8sPodQuery, *, now: datetime | None = None,
    ) -> K8sPodWorkloads:
        check_k8s_pod_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = self._raw_start(start, now, end)
        if start >= end:
            return K8sPodWorkloads(pods=[], capped=False)
        pods = await self._pods_seen(tenant_id, start, end, query.cluster, query.namespace, query.pods or ())
        owners = await self._owners(tenant_id, start, end, query.cluster, query.namespace)
        return assemble_pods(pods, owners, query)

    async def k8s_workload_events(
        self, tenant_id: str, query: K8sWorkloadEventQuery, *, now: datetime | None = None,
    ) -> list[K8sWorkloadEvent]:
        check_k8s_workload_event_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        raw_start = self._raw_start(start, now, end)
        start = _held(start, self._horizon(self._retention.log_days, now), end)
        if start >= end:
            return []
        if raw_start < end:
            pods = await self._pods_seen(tenant_id, raw_start, end, query.cluster, query.namespace)
            owners = await self._owners(tenant_id, raw_start, end, query.cluster, query.namespace)
        else:
            pods, owners = [], Owners((), ())
        place = {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end), "cluster": query.cluster,
            "namespace": query.namespace,
        }
        replicasets = []
        if query.workload_kind == "deployment":
            # The ReplicaSets the namespace's events name, whatever the reasons asked for.
            rows = await self._query(
                queries.K8S_REPLICASET_EVENT_NAMES, {**place, "prefix": deployment_prefix(query.workload_name)},
            )
            replicasets = [name for (name,) in rows]
        ties = WorkloadTies(query, pods, owners, replicasets)
        found: dict[tuple[str, str], tuple] = {}
        for run in _runs(ties.names):
            for row in await self._query(queries.K8S_WORKLOAD_EVENTS, {
                **place, "kinds": sorted({"pod", "replicaset", query.workload_kind}), "names": run,
                "prefix": ties.prefix or "", "pod_bases": ties.pod_bases, "reasons": list(query.reasons or ()),
                "warnings_only": query.warnings_only,
            }):
                found[(row[0], row[1])] = row  # each (cluster, uid) once: every run reads it whole
        rows = list(found.values())
        events = (
            K8sEvent(
                uid=uid, cluster=cluster, namespace=namespace, object_kind=object_kind, object_name=object_name,
                reason=reason, type=kind, count=int(count), seen_at=to_utc(seen), first_seen=to_utc(first),
                detail_codes=codes,
            )
            for cluster, uid, (namespace, object_kind, object_name, reason, kind, count, codes), seen, first in rows
        )
        return assemble_workload_events(events, ties, query.limit)

    async def k8s_metric_series(
        self, tenant_id: str, query: K8sSeriesQuery, *, now: datetime | None = None,
    ) -> K8sMetricSeries:
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        check_k8s_series_query(query, start, end)
        held_from = first_counted(
            query.step, horizon=self._horizon(self._retention.raw_days, now), store_start=self._started_at,
        )
        start = _held(start, held_from, end)
        if start >= end:
            return K8sMetricSeries(series=[], capped=False, held_from=held_from)
        params = {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end), "cluster": query.cluster,
            "namespace": query.namespace, "object_kind": query.object_kind, "object_name": query.object_name,
            "metrics": list(query.metric_names or ()),
        }
        rows = await self._query(queries.K8S_SERIES_KEYS, params)
        owners = await self._owners(tenant_id, start, end, query.cluster, query.namespace)
        chosen, capped = choose_series((SeriesSeen(*key, *workload) for *key, workload in rows), owners, query)
        buckets: dict[tuple[str, ...], list[K8sBucket]] = {}
        minutes = int(query.step.total_seconds() // 60)
        for run in _runs([c.seen.key for c in chosen]) if chosen else ():  # each series' buckets in one run
            rows = await self._query(queries.K8S_SERIES_BUCKETS, {**params, "minutes": minutes, "keys": run})
            for *key, at, count, total, low, high, last in rows:
                buckets.setdefault(tuple(key), []).append(K8sBucket(
                    at=to_utc(at), count=int(count), sum=float(total), min=float(low), max=float(high),
                    last=float(last),
                ))
        return assemble_k8s_series(chosen, buckets, capped=capped, held_from=held_from)

    async def service_clusters(
        self, tenant_id: str, query: ServiceClusterQuery, *, now: datetime | None = None,
    ) -> list[ServiceCluster]:
        check_service_cluster_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = self._raw_start(start, now, end)
        if start >= end:
            return []
        window = {"tenant_id": tenant_id, "start": _ts(start), "end": _ts(end)}
        rows = await self._query(queries.SPAN_PLACES, {
            **window, "services": list(query.services), "keys": list(SPAN_PLACE_KEYS),
        })
        places = span_places(
            (service, dict(zip(SPAN_PLACE_KEYS, place, strict=True)), to_utc(seen)) for service, place, seen in rows
        )
        if not places:
            return []
        namespaces = sorted({p.namespace for p in places})
        cluster_uids, pod_uids = sorted({p.cluster_uid for p in places} - {""}), sorted({p.pod_uid for p in places} - {""})
        found = [
            row
            for uids in (
                *({"cluster_uids": run, "pod_uids": []} for run in _runs(cluster_uids)),
                *({"cluster_uids": [], "pod_uids": run} for run in _runs(pod_uids)),
            )
            for row in await self._query(queries.UID_CLUSTERS, {**window, "namespaces": namespaces, **uids})
        ]
        by_uid: dict[str, dict[str, str]] = {"cluster": {}, "pod": {}}
        for key, uid, cluster in found:
            by_uid[key][uid] = str(cluster)
        return assemble_clusters(places, by_uid["cluster"], by_uid["pod"])

    async def latest_metric_values(
        self, tenant_id: str, since: datetime,
    ) -> dict[OperationKey, dict[str, float]]:
        rows = await self._query(queries.LATEST_METRIC_VALUES, {"tenant_id": tenant_id, "since": _ts(since)})
        result: dict[OperationKey, dict[str, float]] = {}
        for service, operation, metric, value in rows:
            result.setdefault(OperationKey(service, operation), {})[metric] = float(value)
        return result

    # -- the derive pass ---------------------------------------------------------------

    async def service_edges(self, tenant_id: str, start: datetime, end: datetime) -> list[ServiceEdge]:
        start, end = edge_window(start, end)
        rows = await self._query(queries.SERVICE_EDGES, {
            "tenant_id": tenant_id, "start": _ts(start), "end": _ts(end),
            "child_start": _ts(start - CHILD_SLACK), "limit": 2 * MAX_EDGES,
        })
        cells: EdgeCells = {}
        for source, target, kind, calls, errors, latency in rows:
            cell = cells.setdefault((source, target), EdgeCell(kind=kind))
            if kind == "service":
                cell.kind = "service"  # as edges.add_call: a target seen as a service is one
            cell.calls += float(calls)
            cell.errors += float(errors)
            for index, weight in latency.items():
                cell.latency[int(index)] = cell.latency.get(int(index), 0.0) + float(weight)
        return assemble_edges(cells)

    async def operation_activity(
        self, tenant_id: str, since: datetime, prefixes: Sequence[str] = DERIVE_PREFIXES,
    ) -> dict[OperationKey, OperationActivity]:
        unknown = set(prefixes) - set(DERIVE_PREFIXES)
        if unknown:
            # op_latest keeps only the derive prefixes; a new prefix is a new migration.
            raise TelemetryRequestError(f"ClickHouse keeps latest values only for {DERIVE_PREFIXES}")
        since = floor_to(to_utc(since), MINUTE)
        params = {"tenant_id": tenant_id, "since": _ts(since)}
        result = {
            OperationKey(service, operation): OperationActivity(
                last_seen=to_utc(last_seen), span_count=float(total),
            )
            for service, operation, total, last_seen in await self._query(queries.OPERATION_TOTALS, params)
        }
        newest: dict[tuple[OperationKey, str], tuple[datetime, Any]] = {}
        for service, operation, attr, value_type, value, seen in await self._query(queries.OPERATION_LATEST, params):
            key = OperationKey(service, operation)
            if key not in result or (value_type != "r" and not attr.startswith(tuple(prefixes))):
                continue
            if value_type == "n":
                parsed: Any = read_back(float(value))
            elif value_type == "b":
                parsed = value == "true"
            else:
                parsed = value
            seen = to_utc(seen)
            if (key, attr) not in newest or newest[(key, attr)][0] <= seen:
                newest[(key, attr)] = (seen, parsed)
        for (key, attr), (_, value) in newest.items():
            result[key].latest[attr] = value
        return result

    # -- ops -----------------------------------------------------------------------------

    async def apply_retention(self, retention: RetentionSettings) -> None:
        """Reads follow the new retention at once. On the worker, the run drops every partition
        that ends before its table's cutoff, and op_latest's and service_workloads' TTLs follow raw_days; a
        setting of 0 or less keeps its tables forever (kept_from). Every drop and each TTL are tried whatever
        another did; each failure is logged with its table and partition, and one TelemetryRetentionError
        names them all at the end."""
        self._retention = retention
        if not self._migrate:
            return  # only the worker removes data; other roles just read with the new horizon
        # A worker whose ClickHouse hasn't answered since it started (or since a reconnect began) removes
        # nothing: the run fails as unavailable, and the pass is tried again.
        self._require(self._admin, "admin (worker role only)")
        now = datetime.now(timezone.utc)
        failures = await self._drop_expired_partitions(retention, now)
        failures += await self._apply_ttls(retention, now)
        if failures:
            raise TelemetryRetentionError([step for step, _ in failures], [exc for _, exc in failures])

    async def _apply_ttls(self, retention: RetentionSettings, now: datetime) -> list[tuple[str, Exception]]:
        """Each _TTLS table's TTL set from its setting, or removed where that keeps it forever; each step
        that failed, with its error."""
        if self._applied_ttls is None:
            try:
                self._applied_ttls = await self._current_ttls()
            except Exception as exc:
                logger.error("ClickHouse retention couldn't read the tables' TTLs: %s", exc)
                return [(f"{table} TTL", exc) for table in _TTLS]
        failed = []
        for table, (expression, setting) in _TTLS.items():
            kept = _ttl_days(int(getattr(retention, setting)), now)  # None: no TTL, kept forever
            if self._applied_ttls.get(table) == kept:
                continue
            if kept is None:
                change = "REMOVE TTL"
            else:
                # Applied to the rows already there too (a rewrite of a table of one row per key).
                change = f"MODIFY TTL {expression.format(days=kept)} SETTINGS materialize_ttl_after_modify = 1"
            try:
                await self._admin_command(f"ALTER TABLE {self._database}.{table} {change}")
            except Exception as exc:
                logger.error("ClickHouse retention couldn't change the %s TTL: %s", table, exc)
                failed.append((f"{table} TTL", exc))
                continue
            if kept is None:
                self._applied_ttls.pop(table, None)
                logger.info("ClickHouse %s TTL removed: kept forever", table)
            else:
                self._applied_ttls[table] = kept
                logger.info("ClickHouse %s TTL set to %d days", table, kept)
        return failed

    async def _drop_expired_partitions(
        self, retention: RetentionSettings, now: datetime,
    ) -> list[tuple[str, Exception]]:
        """Drop each partition that ends before now less its table's setting: every row in it is
        older than the setting, whenever it was written. A drop rewrites nothing, whatever the
        partition's size; max_partition_size_to_drop = 0 lifts the server's 50 GB refusal. Each
        drop is tried whatever another did; returns the ones that failed, each logged, with its error."""
        try:
            rows = await self._admin_rows(
                "SELECT DISTINCT table, partition_id FROM system.parts "
                "WHERE database = {db:String} AND active AND table IN {tables:Array(String)}",
                {"db": self._database, "tables": list(PARTITION_EXPIRY)},
            )
        except Exception as exc:
            logger.error("ClickHouse retention couldn't list the partitions: %s", exc)
            return [("partition list", exc)]
        dropped: dict[str, list[str]] = {}
        failed: list[tuple[str, Exception]] = []
        for table, partition_id in sorted(rows):
            end = _partition_end(partition_id)
            if end is None:
                logger.warning("ClickHouse %s has a partition %r that isn't a day or a month; kept", table, partition_id)
                continue
            cutoff = kept_from(int(getattr(retention, PARTITION_EXPIRY[table])), now)
            if cutoff is None or end > cutoff:
                continue
            try:
                await self._admin_command(
                    f"ALTER TABLE {self._database}.{identifier(table)} DROP PARTITION ID '{partition_id}' "
                    "SETTINGS max_partition_size_to_drop = 0",
                )
            except Exception as exc:
                logger.error("ClickHouse retention couldn't drop %s partition %s: %s", table, partition_id, exc)
                failed.append((f"{table} partition {partition_id}", exc))
                continue
            dropped.setdefault(table, []).append(partition_id)
        for table, ids in dropped.items():
            logger.info("ClickHouse retention dropped %s partitions %s", table, ", ".join(ids))
        return failed

    async def _admin_rows(self, sql: str, params: dict[str, Any]) -> list[tuple]:
        admin = self._require(self._admin, "admin (worker role only)")
        try:
            return list((await admin.query(sql, parameters=params)).result_rows)
        except Exception as exc:
            raise _map_error(exc) from exc

    async def _current_ttls(self) -> dict[str, int]:
        import re

        rows = await self._admin_rows(
            "SELECT name, engine_full FROM system.tables WHERE database = {db:String}", {"db": self._database},
        )
        ttls = {}
        for name, engine in rows:
            match = re.search(r"TTL .*?toIntervalDay\((\d+)\)", engine)
            if match:
                ttls[name] = int(match.group(1))
        return ttls

    def ttl_days(self) -> dict[str, int]:
        """The TTLs this process last applied (tests and health detail)."""
        return dict(self._applied_ttls or {})

    async def delete_tenant(self, tenant_id: str) -> None:
        for sql in queries.DELETE_TENANT.values():
            await self._admin_command(sql, {"tenant_id": tenant_id})
