"""Postgres telemetry store over today's tables: ``spans``, ``telemetry_events``, ``metrics_timeseries``,
``k8s_metric_points`` and ``k8s_events``.

The interface lands with this implementation first, so the agents can code
against ``TelemetryStore`` before ClickHouse exists; it is also the no-go
fallback and a second check on the contract.

SLI buckets are computed at read time from raw spans: SQL sums the
sampling weights per (operation, time bucket, latency-histogram bucket), a
hash aggregate with no sort, and the shared helpers turn that into dense
series and percentiles, the same math as the other stores.

    spans ──WHERE tenant, services, time──▶ GROUP BY op, bucket, histogram index
          ──▶ SliCell per (service, operation, bucket) ──▶ assemble_series()

Times live in TEXT columns (ISO-8601). Range filters compare that text with a
one-minute margin, so the indexes still apply, then filter exactly on the
parsed time.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from itertools import count
from typing import Any

from ulid import ULID

from agenttel_server.models.service import ENTRY_ROOT_SPAN_KIND, NON_ENTRY_SPAN_KINDS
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
    SpanOrder,
    SpanQuery,
    SpanRecord,
    StoreHealth,
    TraceQuery,
    TraceSummary,
    kept_from,
)
from agenttel_server.platform.telemetry_store.attributes import read_back, read_back_all
from agenttel_server.platform.telemetry_store.base import (
    DERIVE_PREFIXES,
    DERIVE_RESOURCE_KEYS,
    MAX_BREAKDOWN_OPERATIONS,
    MAX_LOGS,
    MAX_SPAN_COUNT,
    MAX_SPANS,
    MAX_TRACES,
    SPAN_COUNT_SECONDS,
    TelemetryQueryLimitError,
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
from agenttel_server.platform.telemetry_store.edges import (
    CHILD_SLACK,
    CLIENT_KINDS,
    SERVER_KINDS,
    EdgeCells,
    add_call,
    assemble_edges,
    edge_window,
)
from agenttel_server.platform.telemetry_store.histogram import (
    BUCKETS_PER_DOUBLING,
    ZERO_BUCKET,
    ZERO_THRESHOLD_MS,
    bucket_upper,
)
from agenttel_server.platform.telemetry_store.k8s import (
    CLUSTER_KEY,
    CLUSTER_UID_KEY,
    K8S_WORKLOAD_KEYS,
    NAMESPACE_KEY,
    POD_UID_KEY,
    REPLICASET_KEY,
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
    assemble_workloads,
    attributes_text,
    choose_series,
    deployment_prefix,
    detail_codes_text,
    span_places,
)
from agenttel_server.platform.telemetry_store.series import (
    ALL_SPANS,
    DAY,
    MINUTE,
    CellKey,
    EntryRule,
    SeriesPlan,
    SliCell,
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
    parse_time,
    plan_breakdown,
    plan_inside,
    plan_series,
    plan_window,
    present,
    split_keys,
    to_utc,
)
from agenttel_server.platform.telemetry_store.traces import (
    GRPC_STATUS_CODES,
    GRPC_STATUS_KEYS,
    HTTP_STATUS_CODES,
    HTTP_STATUS_KEYS,
    STATUS_TEXT,
    span_count,
    summarize_trace,
)

logger = logging.getLogger(__name__)

SLI_INDEX = "idx_spans_sli"
SLI_ENTRY_INDEX = "idx_spans_sli_entry"
SPAN_ERRORS_INDEX = "idx_spans_errors"
# Held while one process builds the SLI indexes, so others skip it.
SLI_INDEX_LOCK_KEY = 7264803
# Waits between tries at the SLI indexes, the last repeating until they're built: a build that
# failed, or another process's that stopped, is tried again without a restart.
SLI_INDEX_RETRY_SECONDS = (30.0, 60.0, 120.0, 300.0, 900.0)
# As the ClickHouse reader's default, and under the browser's 15 s give-up.
LOOKUP_TIMEOUT_MS = 10_000
# How often Postgres checks that an index build's client is still there. A build outlives a backend
# killed while it waits, holding its lock on spans: the next start's schema step queues behind it,
# and ingest's inserts behind that. Postgres 14 or later, on Linux; elsewhere builds go without it.
BUILD_CLIENT_CHECK = "2s"
_TEXT_MARGIN = timedelta(minutes=1)
RETENTION_BATCH_ROWS = 10_000
# SQLSTATE classes that mean the server can't answer right now, not that the query is wrong:
# insufficient resources, operator intervention (a shutdown, a crash), system error.
_UNAVAILABLE_SQLSTATE_CLASSES = {"53", "57", "58"}

# OTel severity numbers for rows that only stored the text.
_SEVERITY_SQL = """COALESCE(severity_number, CASE upper(severity)
    WHEN 'TRACE' THEN 1 WHEN 'DEBUG' THEN 5 WHEN 'INFO' THEN 9
    WHEN 'WARN' THEN 13 WHEN 'WARNING' THEN 13 WHEN 'ERROR' THEN 17
    WHEN 'FATAL' THEN 21 ELSE 9 END)"""

# The histogram index in SQL, matching histogram.bucket_index(); numeric log
# keeps exact powers of two exact.
_BUCKET_SQL = (
    f"CASE WHEN duration_ms <= {ZERO_THRESHOLD_MS} THEN {ZERO_BUCKET} "
    f"ELSE (ceil(log(2.0, duration_ms::numeric) * {BUCKETS_PER_DOUBLING}))::int - 1 END"
)

# models.service in SQL. A deciding span (is_deciding_span) is a SERVER, CONSUMER or unknown kind, with
# a parent or without: only these say that a key has entry spans. An entry span (is_entry_span) is one
# of those or an INTERNAL root, as a scheduled job's run: what a key with deciding spans counts. A
# CLIENT or PRODUCER span never is, parentless or not, and neither is an INTERNAL child.
_NON_ENTRY_KINDS_SQL = ", ".join(f"'{kind}'" for kind in sorted(NON_ENTRY_SPAN_KINDS))
_IS_DECIDING_SQL = f"COALESCE(span_kind, '') NOT IN ({_NON_ENTRY_KINDS_SQL})"
_IS_ENTRY_SQL = (
    f"({_IS_DECIDING_SQL} OR (span_kind = '{ENTRY_ROOT_SPAN_KIND}' AND COALESCE(parent_span_id, '') = ''))"
)

_IS_ERROR_SQL = "COALESCE(is_error, status_code = 2)"

# What makes a k8s series, in k8s_metric_values' order.
_K8S_SERIES = ("cluster", "namespace", "object_kind", "object_name", "pod", "metric_name", "attributes")

_SLI_INDEX_COLUMNS = "ON spans (tenant_id, service_name, operation_name, recorded_at)"
# The second holds only deciding spans, so asking whether a key has one is a single probe, on every
# SLI read, even for a key with a million calls out, or inner work, and none. Its condition must stay
# _IS_DECIDING_SQL word for word, as the lookup has it, or the planner can't use it. The third holds
# only failed spans, so an operation's newest failures are a walk back through failures alone, where the
# first walked every request back from the end of the range; its condition is _IS_ERROR_SQL, as
# find_spans has it. Alembic 017 builds the same one on a database that runs Alembic.
_SLI_INDEXES = {
    SLI_INDEX: _SLI_INDEX_COLUMNS,
    SLI_ENTRY_INDEX: f"{_SLI_INDEX_COLUMNS} WHERE {_IS_DECIDING_SQL}",
    SPAN_ERRORS_INDEX: f"{_SLI_INDEX_COLUMNS} WHERE {_IS_ERROR_SQL}",
}

# Spans of some services in a time range, with the time floored to the
# resolution ($5, seconds), the weight, the error flag and whether it's an entry
# span. $1 tenant, $2 services, $3/$4 the text range (with margin).
_SLI_SPANS_CTE = f"""WITH s AS (
    SELECT service_name, operation_name, duration_ms,
           floor(extract(epoch FROM recorded_at::timestamptz)::float8 / $5::float8) * $5::float8 AS t,
           COALESCE(sample_weight, 1)::float8 AS w,
           COALESCE(is_error, status_code = 2) AS err,
           {_IS_ENTRY_SQL} AS entry
    FROM spans
    WHERE tenant_id = $1 AND service_name = ANY($2::text[])
      AND recorded_at >= $3 AND recorded_at < $4
)"""

# Which keys have a deciding span: one row per key, named operations then whole services. Each asks
# for the first in the entry index's own order, not EXISTS. The planner can't estimate _IS_DECIDING_SQL
# and takes most rows to match, so under EXISTS it can choose a scan of the table that it expects to
# stop at once, and that reads all of it for a key with none.
_ENTRY_KEYS_SQL = f"""
    SELECT k.service AS service_name, k.operation AS operation_name
    FROM unnest($2::text[], $3::text[]) AS k(service, operation)
    CROSS JOIN LATERAL (
        SELECT 1 FROM spans
        WHERE tenant_id = $1 AND service_name = k.service AND operation_name = k.operation
          AND recorded_at >= $5 AND {_IS_DECIDING_SQL}
        ORDER BY recorded_at LIMIT 1
    ) AS found
    UNION ALL
    SELECT k.service, NULL
    FROM unnest($4::text[]) AS k(service)
    CROSS JOIN LATERAL (
        SELECT 1 FROM spans
        WHERE tenant_id = $1 AND service_name = k.service AND recorded_at >= $5 AND {_IS_DECIDING_SQL}
        ORDER BY operation_name, recorded_at LIMIT 1
    ) AS found"""

_SPAN_COLUMNS = f"""id, trace_id, parent_span_id, service_name, operation_name, span_kind,
    status_code, start_time, end_time, duration_ms, attributes, events, recorded_at,
    {_IS_ERROR_SQL} AS is_error, COALESCE(sample_weight, 1) AS sample_weight,
    COALESCE(status_message, '') AS status_message, resource_attributes"""

# A raw-span lookup's order, as the other stores': when a span ended, then its trace and span ids. By the
# indexed text, not the parsed time, so an operation's newest are a walk back through an index: _iso writes
# every row's text, and that text sorts as the times do. The ids in byte order, whatever the collation.
_NEWEST_SQL = 'recorded_at DESC, trace_id COLLATE "C" DESC, id COLLATE "C" DESC'
_SPAN_ORDERS = {SpanOrder.NEWEST: _NEWEST_SQL, SpanOrder.SLOWEST: f"duration_ms DESC, {_NEWEST_SQL}"}


def _newest_events_sql(conditions: Sequence[str], limit: str | None = None) -> str:
    """Each k8s event (cluster, uid) among the observations meeting ``conditions`` as k8s_events reads it: its newest
    observation, the earliest first time; newest first, then uid and cluster descending; at most ``limit`` (a
    placeholder), or all."""
    return f"""WITH e AS (
                   SELECT DISTINCT ON (cluster, uid) cluster, uid, namespace, object_kind, object_name,
                          reason, type, count, detail_codes, recorded_at::timestamptz AS t,
                          min(first_seen_at::timestamptz) OVER (PARTITION BY cluster, uid) AS first
                   FROM k8s_events
                   WHERE {' AND '.join(conditions)}
                   ORDER BY cluster, uid, t DESC, count DESC, type COLLATE "C" DESC, reason COLLATE "C" DESC,
                            namespace COLLATE "C" DESC, object_kind COLLATE "C" DESC,
                            object_name COLLATE "C" DESC, detail_codes COLLATE "C" DESC
               )
               SELECT * FROM e
               ORDER BY t DESC, uid COLLATE "C" DESC, cluster COLLATE "C" DESC
               {f'LIMIT {limit}' if limit else ''}"""  # noqa: S608 - fixed column names and placeholders only


def _k8s_event(row: Any) -> K8sEvent:
    return K8sEvent(
        uid=row["uid"], cluster=row["cluster"], namespace=row["namespace"], object_kind=row["object_kind"],
        object_name=row["object_name"], reason=row["reason"], type=row["type"],
        count=int(row["count"]), seen_at=to_utc(row["t"]), first_seen=to_utc(row["first"]),
        detail_codes=row["detail_codes"].split(","),  # "" splits to [""], which is no code
    )


class _Params:
    """A query's parameters: calling it with a value adds it and gives its placeholder."""

    def __init__(self, *values: Any) -> None:
        self.values = list(values)

    def __call__(self, value: Any) -> str:
        self.values.append(value)
        return f"${len(self.values)}"


def _in_range(p: _Params, start: datetime, end: datetime, prefix: str = "") -> list[str]:
    """Conditions on a text time column for [start, end): the text range uses the index, the time range is exact."""
    column = f"{prefix}recorded_at"
    return [
        f"{column} >= {p(_iso(start - _TEXT_MARGIN))}", f"{column} < {p(_iso(end + _TEXT_MARGIN))}",
        f"{column}::timestamptz >= {p(start)}", f"{column}::timestamptz < {p(end)}",
    ]


def _iso(value: datetime) -> str:
    return to_utc(value).isoformat()


def _json_default(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


def _dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default)


def _batch_id(tenant_id: str, dedup_token: str | None, index: int) -> str:
    """A written row's id: with a token, a resent batch gets the same ids and is stored once."""
    if dedup_token is None:
        return str(ULID())
    return hashlib.sha1(  # noqa: S324 - an id, not security
        f"{tenant_id}|{dedup_token}|{index}".encode(),
    ).hexdigest()


def _loads(text: str | None, empty: Any) -> Any:
    if not text:
        return empty
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return empty


def _span_from_row(row: Any) -> SpanRecord:
    recorded = parse_time(row["recorded_at"])
    start = parse_time(row["start_time"]) if row["start_time"] else recorded
    end = parse_time(row["end_time"]) if row["end_time"] else recorded
    resource = _loads(row["resource_attributes"], {})
    return SpanRecord(
        trace_id=row["trace_id"],
        span_id=row["id"],
        parent_span_id=row["parent_span_id"] or "",
        service_name=row["service_name"],
        operation_name=row["operation_name"],
        span_kind=row["span_kind"],
        start_time=start,
        end_time=end,
        duration_ms=float(row["duration_ms"]),
        status_code=int(row["status_code"]),
        status_message=row["status_message"],
        is_error=bool(row["is_error"]),
        sample_weight=float(row["sample_weight"]),
        attributes=read_back_all(_loads(row["attributes"], {})),
        resource_attributes={k: str(v) for k, v in resource.items()},
        events=_loads(row["events"], []),
    )


def _slow_floor(over_bucket: int) -> float:
    """A duration every span in a bucket above ``over_bucket`` is over: a little under that bucket's top,
    since a float and a numeric logarithm can each put a duration a last digit either side of an edge."""
    try:
        return bucket_upper(over_bucket) * (1 - 1e-12)
    except OverflowError:  # the top bucket's top is past any float: no duration is over it
        return math.inf


def _span_filter(tenant_id: str, query: SpanQuery, start: datetime, end: datetime) -> tuple[list[str], list[Any]]:
    """A raw-span lookup's conditions and their parameters: the text range for the indexes, the epoch range
    for the exact window, then each span on itself, by the rules the SLI series count by."""
    conditions = [
        "tenant_id = $1", "recorded_at >= $2", "recorded_at < $3",
        "extract(epoch FROM recorded_at::timestamptz)::float8 >= $4::float8",
        "extract(epoch FROM recorded_at::timestamptz)::float8 < $5::float8",
    ]
    params: list[Any] = [
        tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN), start.timestamp(), end.timestamp(),
    ]

    def param(value: Any) -> str:
        params.append(value)
        return f"${len(params)}"

    if query.service_name:
        conditions.append(f"service_name = {param(query.service_name)}")
    if query.operation_name is not None:
        conditions.append(f"operation_name = {param(query.operation_name)}")
    if query.entry_only:
        conditions.append(_IS_ENTRY_SQL)
    if query.errors_only:
        conditions.append(_IS_ERROR_SQL)  # as idx_spans_errors has it, so the planner can use it
    if query.min_duration_ms is not None:
        conditions.append(f"duration_ms >= {param(query.min_duration_ms)}::float8")
    if query.over_bucket is not None:
        # The bucket as the series count it, behind a plain comparison that leaves the logarithm to the few.
        conditions.append(f"duration_ms > {param(_slow_floor(query.over_bucket))}::float8")
        conditions.append(f"{_BUCKET_SQL} > {param(query.over_bucket)}")
    if query.weighted_only:
        conditions.append("COALESCE(sample_weight, 1) > 0")
    return conditions, params


def _find_spans_sql(tenant_id: str, query: SpanQuery, start: datetime, end: datetime) -> tuple[str, list[Any]]:
    """find_spans' query over [start, end), and its parameters."""
    conditions, params = _span_filter(tenant_id, query, start, end)
    params.append(query.limit)
    sql = f"""SELECT {_SPAN_COLUMNS} FROM spans WHERE {" AND ".join(conditions)}
              ORDER BY {_SPAN_ORDERS[query.order]} LIMIT ${len(params)}"""
    return sql, params


def _number_sql(key: str) -> str:
    """Attribute ``key`` of ``a``, a span's attributes as jsonb, as a number: a JSON number, or text written
    as a whole one (traces.STATUS_TEXT). NULL for anything else, never a cast that fails on it."""
    value = f"a -> '{key}'"
    return (
        f"CASE jsonb_typeof({value}) WHEN 'number' THEN ({value})::numeric "
        f"WHEN 'string' THEN CASE WHEN a ->> '{key}' ~ '^{STATUS_TEXT}$' THEN (a ->> '{key}')::numeric END END"
    )


def _status_sql(keys: Sequence[str], codes: tuple[int, int]) -> str:
    """The first of ``keys`` holding a whole number in ``codes``, as an int, else NULL: traces.status_codes."""
    values = ", ".join(f"({i}, {_number_sql(key)})" for i, key in enumerate(keys))
    return (
        f"(SELECT n::int FROM (VALUES {values}) AS k(i, n) "
        f"WHERE n = trunc(n) AND n BETWEEN {codes[0]} AND {codes[1]} ORDER BY i LIMIT 1)"
    )


# count_spans: at most {cap} of the spans find_spans chooses from ({where}), then counted, or counted by their
# HTTP and gRPC status codes. Rows as traces.span_count takes them.
_COUNT_SPANS_SQL = """SELECT NULL::int AS http, NULL::int AS grpc, count(*) AS spans,
           COALESCE(sum(w), 0) AS weight, COALESCE(max(w), 0) AS heaviest
    FROM (SELECT COALESCE(sample_weight, 1)::float8 AS w FROM spans WHERE {where} LIMIT {cap}) AS m"""
_COUNT_SPANS_BY_STATUS_SQL = f"""SELECT http, grpc, count(*) AS spans, sum(w) AS weight, max(w) AS heaviest
    FROM (
        SELECT {_status_sql(HTTP_STATUS_KEYS, HTTP_STATUS_CODES)} AS http,
               {_status_sql(GRPC_STATUS_KEYS, GRPC_STATUS_CODES)} AS grpc, w
        FROM (SELECT NULLIF(attributes, '')::jsonb AS a, COALESCE(sample_weight, 1)::float8 AS w
              FROM spans WHERE {{where}} LIMIT {{cap}}) AS m
    ) AS s
    GROUP BY http, grpc"""


async def _check_the_client(conn: Any) -> bool:
    """Have Postgres check, while this connection's statements run, that its client is still there,
    and stop them when it isn't (``BUILD_CLIENT_CHECK``). False where it can't: before Postgres 14,
    or on a platform without the check."""
    import asyncpg

    try:
        await conn.execute(f"SET client_connection_check_interval = '{BUILD_CLIENT_CHECK}'")
    except asyncpg.exceptions.PostgresError as exc:
        logger.info("Postgres can't stop an index build whose client is gone (%s): it builds without that", exc)
        return False
    return True


async def _drop_leftovers(conn: Any, index: str) -> None:
    """Drop the invalid copies an interrupted ``REINDEX INDEX CONCURRENTLY`` left of ``index``: the new
    one cut off before its swap (``<index>_ccnew``, ``_ccnew1``, ...), and the old one cut off after it,
    while it waited for readers of spans before marking it dead (``<index>_ccold``, ``_ccold1``, ...),
    with ``index`` itself valid by then. The next rebuild makes a new copy and leaves them, and a copy
    still ready goes on being updated by every write to spans. Each with ``DROP INDEX CONCURRENTLY``,
    outside any transaction, as it must be: it doesn't block writes either."""
    leftovers = await conn.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
        "WHERE i.indrelid = 'spans'::regclass AND NOT i.indisvalid AND c.relname ~ ('^' || $1 || '_cc(new|old)[0-9]*$')",
        index,
    )
    for row in leftovers:
        logger.info("Dropping %s, left invalid by an interrupted rebuild of %s", row["relname"], index)
        await conn.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{row["relname"]}"')


class PostgresTelemetryStore(TelemetryStore):
    """Telemetry in the platform's Postgres, through its asyncpg pool."""

    name = "postgres"

    def __init__(
        self, storage_backend: Any, *, build_index: bool = True, retention_days: int | None = None,
    ) -> None:
        # The PostgresStorage whose pool this store uses (set up and closed by it).
        self._storage = storage_backend
        self._build_index = build_index
        # Raw spans older than this are deleted by retention; None, 0 or less while nothing deletes them.
        self._retention_days = retention_days
        self._index_task: asyncio.Task | None = None

    def _horizon(self, now: datetime) -> datetime | None:
        """The oldest time retention still keeps as of ``now``, the read's; None while nothing deletes spans.
        A read's own now, not the clock: with RETENTION_RAW_DAYS=7 a 7-day window starts at it, and a horizon
        a moment later than the window's start would cut its first minute, or read it in hours. A pass
        that runs between the caller reading its now and the read deletes up to that gap past this, so
        the first whole minute after it can have lost its oldest requests, and is still read; the memory
        store, which keeps where its pass cut, starts at the next minute (memory.py's ``_held_from``)."""
        if self._retention_days is None:
            return None
        return kept_from(self._retention_days, now)

    def _held_from(self, resolution: timedelta, now: datetime) -> datetime | None:
        """The first whole bucket of ``resolution`` after the horizon as of ``now``, the read's: one the horizon
        cuts through reads as empty, whatever it still holds. None while nothing deletes spans."""
        horizon = self._horizon(now)
        return ceil_to(horizon, resolution) if horizon is not None else None

    async def initialize(self) -> None:
        if self._build_index:
            self._index_task = asyncio.create_task(self._ensure_sli_index_logged())

    async def close(self) -> None:
        if self._index_task is not None and not self._index_task.done():
            self._index_task.cancel()

    @asynccontextmanager
    async def _lookup_conn(self, timeout_ms: int | None = None) -> AsyncIterator[Any]:
        """A connection for a lookup someone may have stopped waiting for.

        A browser that gives up doesn't stop the query, so without a limit a heavy range
        polled by one tab piles up until the pool that every route shares is full. A lookup
        with a budget of its own passes ``timeout_ms``; the others get LOOKUP_TIMEOUT_MS.
        """
        async with self._conn() as conn, conn.transaction():
            await conn.execute(f"SET LOCAL statement_timeout = {int(timeout_ms or LOOKUP_TIMEOUT_MS)}")
            yield conn

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[Any]:
        import asyncpg

        pool = getattr(self._storage, "pool", None)
        if pool is None:
            raise TelemetryStoreUnavailableError("Postgres pool is not initialized")
        try:
            async with pool.acquire() as conn:
                yield conn
        except asyncpg.exceptions.QueryCanceledError as exc:
            raise TelemetryQueryLimitError(str(exc)) from exc
        except (
            asyncpg.exceptions.PostgresConnectionError,
            asyncpg.exceptions.InterfaceError,
            asyncpg.exceptions.CannotConnectNowError,
            ConnectionError,
            OSError,
            asyncio.TimeoutError,
        ) as exc:
            raise TelemetryStoreUnavailableError(f"Postgres unavailable: {exc}") from exc
        except asyncpg.exceptions.PostgresError as exc:
            if (exc.sqlstate or "")[:2] in _UNAVAILABLE_SQLSTATE_CLASSES:
                raise TelemetryStoreUnavailableError(f"Postgres unavailable: {exc}") from exc
            raise

    async def health(self) -> StoreHealth:
        try:
            async with self._conn() as conn:
                await conn.fetchval("SELECT 1")
            return StoreHealth(ok=True, backend=self.name)
        except TelemetryStoreUnavailableError as exc:
            return StoreHealth(ok=False, backend=self.name, detail=str(exc))

    # -- the SLI index ---------------------------------------------------------------

    async def _ensure_sli_index_logged(self) -> None:
        """Until the SLI indexes are built and valid: a failed build, or one another process holds,
        is looked at again after a wait (SLI_INDEX_RETRY_SECONDS), never left for the next start."""
        for attempt in count():
            try:
                if await self.ensure_sli_index():
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Building the spans SLI indexes failed; trying again shortly", exc_info=True)
            await asyncio.sleep(SLI_INDEX_RETRY_SECONDS[min(attempt, len(SLI_INDEX_RETRY_SECONDS) - 1)])

    async def ensure_sli_index(self) -> bool:
        """Create the SLI indexes without blocking writes; rebuild one if a past build failed.
        True once all are valid, False when another process holds the build.

        Runs outside the schema lock and any transaction (CONCURRENTLY needs
        that). One process builds them at a time; others skip. Until the entry index is
        built, reads give the same answers, more slowly: a key with many calls out and no
        deciding span can take its lookup past LOOKUP_TIMEOUT_MS, and that read fails as too costly.

        A build stops if this process dies (``BUILD_CLIENT_CHECK``), leaving an invalid index that
        the next try rebuilds, rather than hold spans' lock behind the next start. What an
        interrupted rebuild left beside an index is dropped first (``_drop_leftovers``).
        """
        async with self._conn() as conn:
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", SLI_INDEX_LOCK_KEY):
                return False
            checking = False
            try:
                checking = await _check_the_client(conn)
                for index, definition in _SLI_INDEXES.items():
                    await _drop_leftovers(conn, index)
                    valid = await conn.fetchval(
                        "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                        "WHERE c.relname = $1",
                        index,
                    )
                    if valid is None:
                        logger.info("Building %s on spans in the background", index)
                        await conn.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index} {definition}")
                    elif not valid:
                        logger.info("Rebuilding %s, left invalid by an earlier build", index)
                        await conn.execute(f"REINDEX INDEX CONCURRENTLY {index}")
                return True
            finally:
                if checking:
                    await conn.execute("RESET client_connection_check_interval")
                await conn.execute("SELECT pg_advisory_unlock($1)", SLI_INDEX_LOCK_KEY)

    # -- writes --------------------------------------------------------------------

    async def write_spans(
        self, tenant_id: str, spans: Sequence[SpanRecord], *, dedup_token: str | None = None,
    ) -> None:
        # A resent batch carries the same span ids, so the primary key stores it once.
        if not spans:
            return
        rows = [
            (
                s.span_id, tenant_id, s.trace_id, s.parent_span_id or None, s.service_name,
                s.operation_name, s.span_kind, s.status_code, _iso(s.start_time), _iso(s.end_time),
                float(s.duration_ms), _dumps(s.attributes), _dumps(s.events), _iso(s.end_time),
                s.is_error, float(s.sample_weight), s.status_message, _dumps(s.resource_attributes),
            )
            for s in spans
        ]
        async with self._conn() as conn:
            await conn.executemany(
                """INSERT INTO spans (id, tenant_id, trace_id, parent_span_id, service_name,
                       operation_name, span_kind, status_code, start_time, end_time, duration_ms,
                       attributes, events, recorded_at, is_error, sample_weight, status_message,
                       resource_attributes)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
                           $17, $18)
                   ON CONFLICT (id) DO NOTHING""",
                rows,
            )

    async def write_logs(
        self, tenant_id: str, logs: Sequence[LogRecord], *, dedup_token: str | None = None,
    ) -> None:
        if not logs:
            return

        rows = [
            (
                _batch_id(tenant_id, dedup_token, i), tenant_id, r.trace_id or None, r.span_id or None, r.service_name,
                r.event_type, r.severity_text, r.body, _dumps(r.attributes), _iso(r.timestamp),
                r.severity_number, _dumps(r.resource_attributes),
            )
            for i, r in enumerate(logs)
        ]
        async with self._conn() as conn:
            await conn.executemany(
                """INSERT INTO telemetry_events (id, tenant_id, trace_id, span_id, service_name,
                       event_type, severity, body, attributes, recorded_at, severity_number,
                       resource_attributes)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                   ON CONFLICT (id) DO NOTHING""",
                rows,
            )

    async def write_metric_points(
        self, tenant_id: str, points: Sequence[MetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        # dedup_token is ignored: metrics_timeseries has no key to dedup on, and adding one
        # would mean deleting rows on existing installs. ClickHouse, the default, honors it.
        if not points:
            return
        rows = [
            (p.service_name, tenant_id, p.operation_name, p.metric_name, float(p.value),
             _iso(p.timestamp))
            for p in points
        ]
        async with self._conn() as conn:
            await conn.executemany(
                """INSERT INTO metrics_timeseries
                       (service_name, tenant_id, operation_name, metric_name, value, recorded_at)
                   VALUES ($1, $2, $3, $4, $5, $6)""",
                rows,
            )

    async def write_k8s_metric_points(
        self, tenant_id: str, points: Sequence[K8sMetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        if not points:
            return
        rows = [
            (
                _batch_id(tenant_id, dedup_token, i), tenant_id, p.cluster, p.namespace, p.object_kind,
                p.object_name, p.pod, p.node, p.workload_kind, p.workload_name, p.metric_name,
                attributes_text(p.attributes), _dumps(p.resource_attributes), float(p.value), _iso(p.timestamp),
                p.service_name,
            )
            for i, p in enumerate(points)
        ]
        async with self._conn() as conn:
            await conn.executemany(
                """INSERT INTO k8s_metric_points (id, tenant_id, cluster, namespace, object_kind, object_name,
                       pod, node, workload_kind, workload_name, metric_name, attributes, resource_attributes,
                       value, recorded_at, service_name)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
                   ON CONFLICT (id) DO NOTHING""",
                rows,
            )

    async def write_k8s_events(
        self, tenant_id: str, events: Sequence[K8sEvent], *, dedup_token: str | None = None,
    ) -> None:
        if not events:
            return
        rows = [
            (
                _batch_id(tenant_id, dedup_token, i), tenant_id, e.cluster, e.namespace, e.uid, e.object_kind,
                e.object_name, e.reason, e.type, int(e.count), _iso(e.seen_at), _iso(e.first_seen),
                detail_codes_text(e.detail_codes),
            )
            for i, e in enumerate(events)
        ]
        async with self._conn() as conn:
            await conn.executemany(
                """INSERT INTO k8s_events (id, tenant_id, cluster, namespace, uid, object_kind, object_name,
                       reason, type, count, recorded_at, first_seen_at, detail_codes)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                   ON CONFLICT (id) DO NOTHING""",
                rows,
            )

    # -- reads ---------------------------------------------------------------------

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
        lookup: bool = False,
        now: datetime | None = None,
    ) -> dict[OperationKey, SliSeries]:
        check_keys(keys)
        now = present(now)
        plan = plan_series(start, end, step, now=now, resolution=resolution, from_range_start=from_range_start)
        if not keys:
            return {}
        return await self._series(
            tenant_id, keys, plan, now, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            all_spans=all_spans, lookup=lookup,
        )

    async def _entry_rule(self, conn: Any, tenant_id: str, keys: Sequence[OperationKey], now: datetime) -> EntryRule:
        """The keys that count only their entry spans, those with a deciding span (series.py). Under the
        lookup limit: off its own index, while that's being built, a key with many calls out and no
        deciding span reads all of them."""
        named = [key for key in keys if key.operation_name is not None]
        cutoff = entry_cutoff(now, self._horizon(now))
        async with conn.transaction():
            await conn.execute(f"SET LOCAL statement_timeout = {LOOKUP_TIMEOUT_MS}")
            rows = await conn.fetch(
                _ENTRY_KEYS_SQL,
                tenant_id,
                [key.service_name for key in named],
                [key.operation_name for key in named],
                sorted({key.service_name for key in keys if key.operation_name is None}),
                _iso(cutoff),
            )
        # The lookup answers for exactly these keys: a service read whole comes back under its own row.
        found = {OperationKey(row["service_name"], row["operation_name"]) for row in rows}
        return EntryRule(frozenset(found), round((now - cutoff) / DAY))

    async def _cells(
        self, conn: Any, tenant_id: str, keys: Sequence[OperationKey], plan: SeriesPlan, now: datetime, *,
        with_histograms: bool,
    ) -> dict[CellKey, SliCell]:
        """The series' cells of the operations ``keys`` read, from where retention holds whole buckets on."""
        services, whole_services, operations = split_keys(keys)
        # A bucket the horizon, as of the read's now, cuts through reads as empty, whatever it still holds.
        # (One a pass cut after the caller read its now can still be read, short what it took: _horizon.)
        held_from = self._held_from(plan.resolution, now)
        held = min(max(plan.counts_from, held_from), plan.end) if held_from else plan.counts_from
        rows = await conn.fetch(
            f"""{_SLI_SPANS_CTE}
                SELECT service_name, operation_name,
                       floor(t / $6::float8) * $6::float8 AS bucket,
                       {_BUCKET_SQL} AS h,
                       entry,
                       sum(w) AS total,
                       COALESCE(sum(w) FILTER (WHERE err), 0) AS errors
                FROM s
                WHERE t >= $7::float8 AND t < $8::float8
                  AND (service_name = ANY($9::text[]) OR operation_name = ANY($10::text[]))
                GROUP BY 1, 2, 3, 4, 5""",
            tenant_id,
            services,
            _iso(plan.start - _TEXT_MARGIN),
            _iso(plan.end + plan.resolution + _TEXT_MARGIN),
            plan.resolution.total_seconds(),
            plan.step.total_seconds(),
            held.timestamp(),
            plan.end.timestamp(),
            whole_services,
            operations,
        )
        cells: dict[CellKey, SliCell] = {}
        for row in rows:
            bucket = datetime.fromtimestamp(float(row["bucket"]), tz=timezone.utc)
            cell = cells.setdefault(
                (row["service_name"], row["operation_name"], bucket), SliCell(),
            )
            cell.add(
                float(row["total"]), float(row["errors"]), int(row["h"]) if with_histograms else None, entry=row["entry"],
            )
        return cells

    async def _series(
        self, tenant_id: str, keys: Sequence[OperationKey], plan: SeriesPlan, now: datetime, *,
        with_p50: bool = False, with_latency: bool = False, with_p99: bool = True, all_spans: bool = False,
        lookup: bool = False,
    ) -> dict[OperationKey, SliSeries]:
        # A drill-down's read under the lookup limit, as sli_breakdown's: someone waiting on a panel can give
        # up, and a read they moved past would otherwise run on, holding a connection every route shares.
        async with self._lookup_conn() if lookup else self._conn() as conn:
            cells = await self._cells(
                conn, tenant_id, keys, plan, now, with_histograms=with_p50 or with_latency or with_p99,
            )
            rule = ALL_SPANS if all_spans else await self._entry_rule(conn, tenant_id, keys, now)
        return assemble_series(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99, rule=rule,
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
        # A drill-down's read, under the lookup limit (someone waiting on a panel can give up), ranked here
        # from every operation's cells.
        async with self._lookup_conn() as conn:
            cells = await self._cells(conn, tenant_id, [key], plan, now, with_histograms=True)
            rule = ALL_SPANS if all_spans else await self._entry_rule(conn, tenant_id, [key], now)
        return assemble_breakdown(plan, key, cells, rule=rule, rank=rank, max_operations=max_operations)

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
        plan = plan_window(start, end, now=now, horizon=self._horizon(now))
        if not keys:
            return {}
        services, whole_services, operations = split_keys(keys)
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"""{_SLI_SPANS_CTE}
                    SELECT service_name, operation_name, {_BUCKET_SQL} AS h, entry,
                           sum(w) AS total, COALESCE(sum(w) FILTER (WHERE err), 0) AS errors
                    FROM s
                    WHERE t >= $6::float8 AND t < $7::float8
                      AND (service_name = ANY($8::text[]) OR operation_name = ANY($9::text[]))
                    GROUP BY 1, 2, 3, 4""",
                tenant_id,
                services,
                _iso(plan.start - _TEXT_MARGIN),
                _iso(plan.end + plan.resolution + _TEXT_MARGIN),
                plan.resolution.total_seconds(),
                plan.start.timestamp(),
                plan.end.timestamp(),
                whole_services,
                operations,
            )
            rule = ALL_SPANS if all_spans else await self._entry_rule(conn, tenant_id, keys, now)
        cells: dict[tuple[str, str], SliCell] = {}
        for row in rows:
            cell = cells.setdefault((row["service_name"], row["operation_name"]), SliCell())
            cell.add(float(row["total"]), float(row["errors"]), int(row["h"]), entry=row["entry"])
        return assemble_window(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99, rule=rule,
        )

    async def sli_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        return self._horizon(present(now))

    async def sli_held_from(self, resolution: timedelta, *, now: datetime | None = None) -> datetime | None:
        check_resolution(resolution)
        return self._held_from(resolution, present(now))

    async def span_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        # The SLIs are read from the raw spans, so both start at the one horizon.
        return self._horizon(present(now))

    async def sli_window_start(self, start: datetime, end: datetime, *, now: datetime | None = None) -> datetime:
        now = present(now)
        return plan_window(start, end, now=now, horizon=self._horizon(now)).start

    async def sli_inside(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, with_latency: bool = False, now: datetime | None = None,
    ) -> dict[OperationKey, list[SliBucket]]:
        check_keys(keys)
        if not keys:
            return {}
        now = present(now)
        # Raw spans: minutes are held for as long as the spans are.
        return join_inside(keys, [
            await self._series(tenant_id, keys, plan, now, with_latency=with_latency)
            for plan in plan_inside(start, end)
        ])

    async def sli_first_request(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        check_keys(keys)
        if not keys:
            return {}
        start, end, now = to_utc(start), to_utc(end), present(now)
        horizon = self._horizon(now)
        if horizon is not None:
            start = max(start, horizon)
        services, whole_services, operations = split_keys(keys)
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"""SELECT service_name, operation_name, {_IS_ENTRY_SQL} AS entry, min(recorded_at) AS first_at
                   FROM spans
                   WHERE tenant_id = $1 AND service_name = ANY($2::text[])
                     AND recorded_at >= $3 AND recorded_at < $4
                     AND (service_name = ANY($5::text[]) OR operation_name = ANY($6::text[]))
                   GROUP BY 1, 2, 3""",
                tenant_id, services, _iso(start), _iso(end), whole_services, operations,
            )
            entry_keys = (await self._entry_rule(conn, tenant_id, keys, now)).keys
        firsts = {
            part: {
                (row["service_name"], row["operation_name"]): floor_to(parse_time(row["first_at"]), MINUTE)
                for row in rows if row["entry"] is part
            }
            for part in (True, False)
        }
        return first_by_key(keys, firsts[True], firsts[False], entry_keys)

    async def sli_last_bucket(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        check_keys(keys)
        now = present(now)
        plan = plan_series(start, end, step, now=now)
        if not keys:
            return {}
        services, whole_services, operations = split_keys(keys)
        held_from = self._held_from(plan.resolution, now)
        held = min(max(plan.start, held_from), plan.end) if held_from else plan.start
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"""{_SLI_SPANS_CTE}
                    SELECT service_name, operation_name, entry, max(t) AS last_t
                    FROM s
                    WHERE t >= $6::float8 AND t < $7::float8 AND w > 0
                      AND (service_name = ANY($8::text[]) OR operation_name = ANY($9::text[]))
                    GROUP BY 1, 2, 3""",
                tenant_id,
                services,
                _iso(plan.start - _TEXT_MARGIN),
                _iso(plan.end + plan.resolution + _TEXT_MARGIN),
                plan.resolution.total_seconds(),
                held.timestamp(),
                plan.end.timestamp(),
                whole_services,
                operations,
            )
            entry_keys = (await self._entry_rule(conn, tenant_id, keys, now)).keys
        lasts = {
            part: {
                (row["service_name"], row["operation_name"]): floor_to(
                    datetime.fromtimestamp(float(row["last_t"]), tz=timezone.utc), plan.step,
                )
                for row in rows if row["entry"] is part
            }
            for part in (True, False)
        }
        return last_by_key(keys, lasts[True], lasts[False], entry_keys)

    async def history_start(self, tenant_id: str, *, now: datetime | None = None) -> datetime | None:
        """The oldest span by ``recorded_at``: one row off idx_spans_time, whose columns depend on
        what built the schema ((tenant_id, recorded_at) here, recorded_at alone from Alembic 005)."""
        horizon = self._horizon(present(now))
        async with self._conn() as conn:
            oldest = await conn.fetchval(
                """SELECT recorded_at FROM spans
                   WHERE tenant_id = $1 AND recorded_at >= $2
                   ORDER BY recorded_at LIMIT 1""",
                tenant_id,
                _iso(horizon) if horizon is not None else "",
            )
        return parse_time(oldest) if oldest else None

    async def get_trace(self, tenant_id: str, trace_id: str) -> list[SpanRecord]:
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"SELECT {_SPAN_COLUMNS} FROM spans WHERE tenant_id = $1 AND trace_id = $2",
                tenant_id, trace_id,
            )
        spans = [_span_from_row(r) for r in rows]
        spans.sort(key=lambda s: to_utc(s.start_time))
        return spans

    async def find_traces(self, tenant_id: str, query: TraceQuery) -> list[TraceSummary]:
        check_limit(query.limit, MAX_TRACES)
        start, end = lookup_window(query.start, query.end)
        window = """tenant_id = $1 AND recorded_at >= $2 AND recorded_at < $3
            AND extract(epoch FROM recorded_at::timestamptz)::float8 >= $4::float8
            AND extract(epoch FROM recorded_at::timestamptz)::float8 < $5::float8"""
        params: list[Any] = [
            tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN),
            start.timestamp(), end.timestamp(),
        ]
        having = []
        if query.service_name:
            params.append(query.service_name)
            having.append(f"bool_or(service_name = ${len(params)})")
        if query.errors_only:
            having.append("bool_or(COALESCE(is_error, status_code = 2))")
        if query.min_duration_ms is not None:
            params.append(query.min_duration_ms)
            having.append(
                "extract(epoch FROM max(NULLIF(end_time, '')::timestamptz)"
                " - min(NULLIF(start_time, '')::timestamptz))::float8 * 1000"
                f" >= ${len(params)}::float8",
            )
        params.append(query.limit)
        async with self._lookup_conn() as conn:
            # Pick the traces in SQL, then load only their spans.
            trace_ids = [
                r["trace_id"] for r in await conn.fetch(
                    f"""SELECT trace_id FROM spans WHERE {window}
                        GROUP BY trace_id
                        {"HAVING " + " AND ".join(having) if having else ""}
                        ORDER BY min(NULLIF(start_time, '')::timestamptz) DESC NULLS LAST,
                                 trace_id DESC
                        LIMIT ${len(params)}""",
                    *params,
                )
            ]
            if not trace_ids:
                return []
            rows = await conn.fetch(
                f"SELECT {_SPAN_COLUMNS} FROM spans WHERE {window} AND trace_id = ANY($6::text[])",
                *params[:5], trace_ids,
            )
        traces: dict[str, list[SpanRecord]] = {}
        for row in rows:
            span = _span_from_row(row)
            traces.setdefault(span.trace_id, []).append(span)
        summaries = [summarize_trace(t, spans) for t, spans in traces.items()]
        summaries.sort(key=lambda t: (t.start_time, t.trace_id), reverse=True)
        return summaries[: query.limit]

    def _span_window(self, query: SpanQuery, now: datetime | None) -> tuple[datetime, datetime] | None:
        """A raw-span lookup's [start, end) as of the caller's now, from the horizon on; None when nothing
        of it is held."""
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        horizon = self._horizon(now)
        if horizon is not None:
            start = max(start, horizon)
        return (start, end) if start < end else None

    async def find_spans(
        self, tenant_id: str, query: SpanQuery, *, now: datetime | None = None, budget: float | None = None,
    ) -> list[SpanRecord]:
        check_limit(query.limit, MAX_SPANS)
        window = self._span_window(query, now)
        if window is None:
            return []
        sql, params = _find_spans_sql(tenant_id, query, *window)
        # One statement, on the caller's budget when it gives one: past it Postgres cancels it, a limit error.
        async with self._lookup_conn(round(budget * 1000) if budget is not None else None) as conn:
            rows = await conn.fetch(sql, *params)
        return [_span_from_row(row) for row in rows]

    async def count_spans(
        self, tenant_id: str, query: SpanQuery, *, by: SpanGroupBy | None = None, cap: int = MAX_SPAN_COUNT,
        now: datetime | None = None,
    ) -> SpanCount:
        check_limit(cap, MAX_SPAN_COUNT)
        window = self._span_window(query, now)
        if window is None:
            return span_count([], cap=cap, by=by)
        conditions, params = _span_filter(tenant_id, query, *window)
        params.append(cap)
        template = _COUNT_SPANS_BY_STATUS_SQL if by == SpanGroupBy.STATUS else _COUNT_SPANS_SQL
        # On its own budget: past it Postgres cancels the query, and that's a limit error, never part of a count.
        async with self._lookup_conn(round(SPAN_COUNT_SECONDS * 1000)) as conn:
            rows = await conn.fetch(template.format(where=" AND ".join(conditions), cap=f"${len(params)}"), *params)
        return span_count(
            ((row["http"], row["grpc"], row["spans"], row["weight"], row["heaviest"]) for row in rows), cap=cap, by=by,
        )

    async def search_logs(self, tenant_id: str, query: LogQuery) -> list[LogRecord]:
        check_limit(query.limit, MAX_LOGS)
        start, end = lookup_window(query.start, query.end)
        # The text range uses the index; the epoch range is the exact window.
        conditions = [
            "tenant_id = $1", "recorded_at >= $2", "recorded_at < $3",
            "extract(epoch FROM recorded_at::timestamptz)::float8 >= $4::float8",
            "extract(epoch FROM recorded_at::timestamptz)::float8 < $5::float8",
        ]
        params: list[Any] = [
            tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN), start.timestamp(), end.timestamp(),
        ]
        if query.service_name is not None:
            params.append(query.service_name)
            conditions.append(f"service_name = ${len(params)}")
        if query.trace_id is not None:
            params.append(query.trace_id)
            conditions.append(f"trace_id = ${len(params)}")
        if query.min_severity_number is not None:
            params.append(query.min_severity_number)
            conditions.append(f"{_SEVERITY_SQL} >= ${len(params)}")
        if query.text:
            params.append(query.text.lower())
            conditions.append(f"strpos(lower(body), ${len(params)}) > 0")
        params.append(query.limit)
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"""SELECT trace_id, span_id, service_name, event_type, severity, body,
                           attributes, recorded_at, resource_attributes,
                           {_SEVERITY_SQL} AS severity_number
                    FROM telemetry_events WHERE {' AND '.join(conditions)}
                    ORDER BY recorded_at::timestamptz DESC
                    LIMIT ${len(params)}""",
                *params,
            )
        records = []
        for row in rows:
            when = parse_time(row["recorded_at"])
            resource = _loads(row["resource_attributes"], {})
            records.append(LogRecord(
                timestamp=when,
                service_name=row["service_name"],
                severity_text=row["severity"],
                severity_number=int(row["severity_number"]),
                body=row["body"],
                trace_id=row["trace_id"] or "",
                span_id=row["span_id"] or "",
                event_type=row["event_type"],
                attributes=read_back_all(_loads(row["attributes"], {})),
                resource_attributes={k: str(v) for k, v in resource.items()},
            ))
        return records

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
        plan = plan_series(start, end, step, now=present(now))
        params: list[Any] = [
            tenant_id, service_name, metric_name,
            _iso(plan.start - _TEXT_MARGIN), _iso(plan.end + plan.resolution + _TEXT_MARGIN),
            plan.resolution.total_seconds(), plan.step.total_seconds(),
            plan.start.timestamp(), plan.end.timestamp(),
        ]
        operation_filter = ""
        if operation_name is not None:
            params.append(operation_name)
            operation_filter = f"AND operation_name = ${len(params)}"
        # A service's k8s points are its operation "". The literal service_name <> '' is the partial index's
        # predicate: a parameter never proves it, and a prepared statement may run with a generic plan.
        k8s_points = "" if operation_name not in (None, "") else """
                        UNION ALL
                        SELECT value,
                               floor(extract(epoch FROM recorded_at::timestamptz)::float8 / $6::float8) * $6::float8 AS t
                        FROM k8s_metric_points
                        WHERE tenant_id = $1 AND service_name = $2 AND service_name <> '' AND metric_name = $3
                          AND recorded_at >= $4 AND recorded_at < $5"""
        async with self._conn() as conn:
            rows = await conn.fetch(
                f"""WITH p AS (
                        SELECT value,
                               floor(extract(epoch FROM recorded_at::timestamptz)::float8 / $6::float8) * $6::float8 AS t
                        FROM metrics_timeseries
                        WHERE tenant_id = $1 AND service_name = $2 AND metric_name = $3
                          AND recorded_at >= $4 AND recorded_at < $5 {operation_filter}{k8s_points}
                    )
                    SELECT floor(t / $7::float8) * $7::float8 AS bucket, count(*) AS n, sum(value) AS total,
                           min(value) AS lo, max(value) AS hi
                    FROM p WHERE t >= $8::float8 AND t < $9::float8
                    GROUP BY 1 ORDER BY 1""",
                *params,
            )
        return [
            MetricBucket(
                start=datetime.fromtimestamp(float(r["bucket"]), tz=timezone.utc),
                count=int(r["n"]), sum=float(r["total"]), min=float(r["lo"]), max=float(r["hi"]),
            )
            for r in rows
        ]

    async def k8s_metric_values(
        self, tenant_id: str, query: K8sMetricQuery, *, now: datetime | None = None,
    ) -> K8sMetricValues:
        check_k8s_metric_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        horizon = self._horizon(now)
        if horizon is not None:
            start = max(start, horizon)
        if start >= end:
            return K8sMetricValues(values=[], capped=False)
        # The text range uses the index; the time range is the exact window.
        params: list[Any] = [tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN), start, end]
        conditions = ["tenant_id = $1", "recorded_at >= $2", "recorded_at < $3"]

        def param(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        if query.namespace is not None:
            conditions.append(f"namespace = {param(query.namespace)}")
        if query.object_kind is not None:
            conditions.append(f"object_kind = {param(query.object_kind)}")
        if query.workload_kind is not None:
            conditions.append(
                f"workload_kind = {param(query.workload_kind)} AND workload_name = {param(query.workload_name)}",
            )
        if query.metric_names:
            conditions.append(f"metric_name = ANY({param(list(query.metric_names))}::text[])")
        limit = param(query.limit + 1)
        series = ", ".join(_K8S_SERIES)
        # The last point's: the newest, the highest value among those.
        last = "ORDER BY t DESC, value DESC))[1]"
        async with self._lookup_conn() as conn:
            rows = await conn.fetch(
                f"""WITH p AS (
                        SELECT {series}, node, workload_kind, workload_name, resource_attributes, value,
                               recorded_at::timestamptz AS t
                        FROM k8s_metric_points
                        WHERE {' AND '.join(conditions)}
                    )
                    SELECT {series}, count(*) AS n,
                           (array_agg(value ORDER BY t, value))[1] AS first_value,
                           (array_agg(value {last} AS last_value,
                           min(value) AS lo, max(value) AS hi, sum(value) AS total, min(t) AS first_at,
                           max(t) AS last_at,
                           (array_agg(node {last} AS last_node,
                           (array_agg(workload_kind {last} AS last_workload_kind,
                           (array_agg(workload_name {last} AS last_workload_name,
                           (array_agg(resource_attributes {last} AS last_resource
                    FROM p WHERE t >= $4 AND t < $5
                    GROUP BY {series}
                    ORDER BY {', '.join(f'{column} COLLATE "C"' for column in _K8S_SERIES)}
                    LIMIT {limit}""",  # noqa: S608 - fixed column names and placeholders only
                *params,
            )
        values = [
            K8sMetricValue(
                cluster=row["cluster"], namespace=row["namespace"], object_kind=row["object_kind"],
                object_name=row["object_name"], pod=row["pod"], metric_name=row["metric_name"],
                attributes=_loads(row["attributes"], {}), node=row["last_node"],
                workload_kind=row["last_workload_kind"], workload_name=row["last_workload_name"],
                resource_attributes={k: str(v) for k, v in _loads(row["last_resource"], {}).items()},
                count=int(row["n"]), first_value=float(row["first_value"]), last_value=float(row["last_value"]),
                min=float(row["lo"]), max=float(row["hi"]), sum=float(row["total"]),
                first_at=to_utc(row["first_at"]), last_at=to_utc(row["last_at"]),
            )
            for row in rows[: query.limit]
        ]
        return K8sMetricValues(values=values, capped=len(rows) > query.limit)

    async def k8s_events(
        self, tenant_id: str, query: K8sEventQuery, *, now: datetime | None = None,
    ) -> list[K8sEvent]:
        check_k8s_event_query(query)
        start, end = lookup_window(query.start, query.end, now=present(now))
        # The text range uses the index; the time range is the exact window.
        params: list[Any] = [tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN), start, end]
        conditions = [
            "tenant_id = $1", "recorded_at >= $2", "recorded_at < $3",
            "recorded_at::timestamptz >= $4", "recorded_at::timestamptz < $5",
        ]

        def param(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        if query.namespace is not None:
            conditions.append(f"namespace = {param(query.namespace)}")
        if query.object_kind is not None:
            conditions.append(f"object_kind = {param(query.object_kind)}")
        if query.object_name is not None:
            conditions.append(f"object_name = {param(query.object_name)}")
        if query.reasons:
            conditions.append(f"reason = ANY({param(list(query.reasons))}::text[])")
        if query.warnings_only:
            conditions.append("type = 'Warning'")
        limit = param(query.limit)
        async with self._lookup_conn() as conn:
            rows = await conn.fetch(_newest_events_sql(conditions, limit), *params)
        return [_k8s_event(row) for row in rows]

    async def service_workloads(
        self, tenant_id: str, since: datetime, *, now: datetime | None = None,
    ) -> list[ServiceWorkload]:
        now = present(now)
        since = lookup_since(since, now=now)
        horizon = self._horizon(now)
        if horizon is not None:  # spans past it may not be deleted yet
            since = max(since, horizon)
        # Spans grouped by the resource keys the rule reads, not by pod; then the rule itself in Python
        # (k8s.assemble_workloads), as the memory store applies it.
        keys = [CLUSTER_KEY, NAMESPACE_KEY, *(key for key, _ in K8S_WORKLOAD_KEYS)]
        async with self._lookup_conn() as conn:
            rows = await conn.fetch(
                """WITH s AS (
                       SELECT service_name, recorded_at::timestamptz AS t,
                              (SELECT jsonb_object_agg(key, value)
                               FROM jsonb_each_text(resource_attributes::jsonb)
                               WHERE key = ANY($4::text[])) AS k
                       FROM spans
                       WHERE tenant_id = $1 AND recorded_at >= $2 AND recorded_at::timestamptz >= $3
                         AND strpos(resource_attributes, '"k8s.') > 0
                   )
                   SELECT service_name, k::text AS place, max(t) AS last_seen
                   FROM s WHERE k IS NOT NULL GROUP BY service_name, k""",
                tenant_id, _iso(since - _TEXT_MARGIN), since, keys,
            )
        return assemble_workloads(
            (row["service_name"], _loads(row["place"], {}), to_utc(row["last_seen"])) for row in rows
        )

    def _raw_start(self, start: datetime, now: datetime) -> datetime:
        horizon = self._horizon(now)
        return max(start, horizon) if horizon is not None else start

    async def _owners(
        self, conn: Any, tenant_id: str, start: datetime, end: datetime, cluster: str | None, namespace: str | None,
    ) -> Owners:
        """The owners the k8s points in [start, end) say, in a cluster and namespace (None: any), and the clusters
        whose pods' points name a Deployment anywhere in the range (k8s.Owners)."""
        p = _Params(tenant_id)
        conditions = ["tenant_id = $1", *_in_range(p, start, end)]
        if cluster is not None:
            conditions.append(f"cluster = {p(cluster)}")
        if namespace is not None:
            conditions.append(f"namespace = {p(namespace)}")
        facts = await conn.fetch(
            f"""SELECT DISTINCT cluster, namespace,
                       COALESCE(resource_attributes::jsonb ->> '{REPLICASET_KEY}', '') AS replicaset,
                       workload_kind, workload_name, pod <> '' AS in_pod,
                       CASE WHEN object_kind = 'deployment' THEN object_name ELSE '' END AS deployment
                FROM k8s_metric_points
                WHERE {' AND '.join(conditions)}""",  # noqa: S608 - fixed column names and placeholders only
            *p.values,
        )
        q = _Params(tenant_id)
        clusters = await conn.fetch(
            f"""SELECT DISTINCT cluster FROM k8s_metric_points
                WHERE tenant_id = $1 AND {' AND '.join(_in_range(q, start, end))}
                  AND pod <> '' AND workload_kind = 'deployment'""",  # noqa: S608 - placeholders only
            *q.values,
        )
        return Owners((OwnerFact(*row) for row in facts), (row["cluster"] for row in clusters))

    async def _pods_seen(
        self, conn: Any, tenant_id: str, start: datetime, end: datetime, cluster: str | None, namespace: str | None,
        pods: Sequence[str] = (),
    ) -> list[PodSeen]:
        """Each pod the k8s points in [start, end) name, in a cluster and namespace (None: any), as k8s.PodSeen."""
        p = _Params(tenant_id)
        conditions = ["tenant_id = $1", *_in_range(p, start, end), "pod <> ''"]
        if cluster is not None:
            conditions.append(f"cluster = {p(cluster)}")
        if namespace is not None:
            conditions.append(f"namespace = {p(namespace)}")
        if pods:
            conditions.append(f"pod = ANY({p(list(pods))}::text[])")
        rows = await conn.fetch(
            f"""WITH p AS (
                    SELECT cluster, namespace, pod, node, workload_kind, workload_name,
                           COALESCE(resource_attributes::jsonb ->> '{REPLICASET_KEY}', '') AS replicaset,
                           COALESCE(resource_attributes::jsonb ->> '{POD_UID_KEY}', '') AS uid,
                           recorded_at::timestamptz AS t
                    FROM k8s_metric_points
                    WHERE {' AND '.join(conditions)}
                )
                SELECT DISTINCT ON (cluster, namespace, pod) cluster, namespace, pod, uid, node, replicaset,
                       workload_kind, workload_name, min(t) OVER w AS first_at, max(t) OVER w AS last_at
                FROM p
                WINDOW w AS (PARTITION BY cluster, namespace, pod)
                ORDER BY cluster, namespace, pod, t DESC, workload_kind COLLATE "C" DESC,
                         workload_name COLLATE "C" DESC, replicaset COLLATE "C" DESC, uid COLLATE "C" DESC,
                         node COLLATE "C" DESC""",  # noqa: S608 - fixed column names and placeholders only
            *p.values,
        )
        return [
            PodSeen(
                cluster=r["cluster"], namespace=r["namespace"], pod=r["pod"], uid=r["uid"], node=r["node"],
                replicaset=r["replicaset"], workload_kind=r["workload_kind"], workload_name=r["workload_name"],
                first_at=to_utc(r["first_at"]), last_at=to_utc(r["last_at"]),
            )
            for r in rows
        ]

    async def k8s_pod_workloads(
        self, tenant_id: str, query: K8sPodQuery, *, now: datetime | None = None,
    ) -> K8sPodWorkloads:
        check_k8s_pod_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = self._raw_start(start, now)
        if start >= end:
            return K8sPodWorkloads(pods=[], capped=False)
        async with self._lookup_conn() as conn:
            pods = await self._pods_seen(
                conn, tenant_id, start, end, query.cluster, query.namespace, query.pods or (),
            )
            owners = await self._owners(conn, tenant_id, start, end, query.cluster, query.namespace)
        return assemble_pods(pods, owners, query)

    async def k8s_workload_events(
        self, tenant_id: str, query: K8sWorkloadEventQuery, *, now: datetime | None = None,
    ) -> list[K8sWorkloadEvent]:
        check_k8s_workload_event_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        raw_start = self._raw_start(start, now)
        deployment = query.workload_kind == "deployment"
        async with self._lookup_conn() as conn:
            if raw_start < end:
                pods = await self._pods_seen(conn, tenant_id, raw_start, end, query.cluster, query.namespace)
                owners = await self._owners(conn, tenant_id, raw_start, end, query.cluster, query.namespace)
            else:
                pods, owners = [], Owners((), ())
            p = _Params(tenant_id)
            place = [*_in_range(p, start, end), f"cluster = {p(query.cluster)}", f"namespace = {p(query.namespace)}"]
            replicasets = []
            if deployment:
                # The ReplicaSets the namespace's events name, whatever the reasons asked for.
                prefix = p(deployment_prefix(query.workload_name))
                replicasets = [
                    row["object_name"] for row in await conn.fetch(
                        f"""SELECT DISTINCT object_name FROM k8s_events
                            WHERE tenant_id = $1 AND {' AND '.join(place)} AND object_kind = 'replicaset'
                              AND starts_with(object_name, {prefix})""",  # noqa: S608 - placeholders only
                        *p.values,
                    )
                ]
            ties = WorkloadTies(query, pods, owners, replicasets)
            q = _Params(tenant_id)
            conditions = [
                "tenant_id = $1", *_in_range(q, start, end), f"cluster = {q(query.cluster)}",
                f"namespace = {q(query.namespace)}",
                f"object_kind = ANY({q(sorted({'pod', 'replicaset', query.workload_kind}))}::text[])",
            ]
            named = f"object_name = ANY({q(ties.names)}::text[])"
            if ties.prefix is not None:
                named = f"({named} OR (object_kind IN ('pod', 'replicaset') AND starts_with(object_name, {q(ties.prefix)})))"
            if ties.pod_bases:
                named = (
                    f"({named} OR (object_kind = 'pod' AND EXISTS (SELECT 1 FROM unnest({q(ties.pod_bases)}::text[]) AS b"
                    " WHERE starts_with(object_name, b))))"
                )
            conditions.append(named)
            if query.reasons:
                conditions.append(f"reason = ANY({q(list(query.reasons))}::text[])")
            if query.warnings_only:
                conditions.append("type = 'Warning'")
            rows = await conn.fetch(_newest_events_sql(conditions), *q.values)
        return assemble_workload_events((_k8s_event(row) for row in rows), ties, query.limit)

    async def k8s_metric_series(
        self, tenant_id: str, query: K8sSeriesQuery, *, now: datetime | None = None,
    ) -> K8sMetricSeries:
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        check_k8s_series_query(query, start, end)
        held_from = first_counted(query.step, horizon=self._horizon(now))
        start = max(start, held_from) if held_from is not None else start
        if start >= end:
            return K8sMetricSeries(series=[], capped=False, held_from=held_from)
        p = _Params(tenant_id)
        conditions = ["tenant_id = $1", *_in_range(p, start, end)]
        for column in ("cluster", "namespace", "object_kind", "object_name"):
            if (value := getattr(query, column)) is not None:
                conditions.append(f"{column} = {p(value)}")
        if query.metric_names:
            conditions.append(f"metric_name = ANY({p(list(query.metric_names))}::text[])")
        series = ", ".join(_K8S_SERIES)
        async with self._lookup_conn() as conn:
            rows = await conn.fetch(
                f"""SELECT DISTINCT ON ({series}) {series}, workload_kind, workload_name
                    FROM k8s_metric_points
                    WHERE {' AND '.join(conditions)}
                    ORDER BY {series}, recorded_at::timestamptz DESC, value DESC, workload_kind COLLATE "C" DESC,
                             workload_name COLLATE "C" DESC""",  # noqa: S608 - fixed column names and placeholders only
                *p.values,
            )
            owners = await self._owners(conn, tenant_id, start, end, query.cluster, query.namespace)
            chosen, capped = choose_series((SeriesSeen(*row) for row in rows), owners, query)
            buckets: dict[tuple[str, ...], list[K8sBucket]] = {}
            if chosen:
                step = p(query.step.total_seconds())
                keys = [p([c.seen.key[i] for c in chosen]) for i in range(len(_K8S_SERIES))]
                unnest = ", ".join(f"{key}::text[]" for key in keys)
                rows = await conn.fetch(
                    f"""WITH k AS (SELECT * FROM unnest({unnest}) AS k({series})),
                        p AS (
                            SELECT {series}, value, recorded_at::timestamptz AS t,
                                   floor(extract(epoch FROM recorded_at::timestamptz)::float8 / {step}::float8)
                                       * {step}::float8 AS at
                            FROM k8s_metric_points JOIN k USING ({series})
                            WHERE {' AND '.join(conditions)}
                        )
                        SELECT {series}, at, count(*) AS n, sum(value) AS total, min(value) AS lo, max(value) AS hi,
                               (array_agg(value ORDER BY t DESC, value DESC))[1] AS last
                        FROM p
                        GROUP BY {series}, at""",  # noqa: S608 - fixed column names and placeholders only
                    *p.values,
                )
                for row in rows:
                    buckets.setdefault(tuple(row[c] for c in _K8S_SERIES), []).append(K8sBucket(
                        at=datetime.fromtimestamp(float(row["at"]), tz=timezone.utc), count=int(row["n"]),
                        sum=float(row["total"]), min=float(row["lo"]), max=float(row["hi"]), last=float(row["last"]),
                    ))
        return assemble_k8s_series(chosen, buckets, capped=capped, held_from=held_from)

    async def service_clusters(
        self, tenant_id: str, query: ServiceClusterQuery, *, now: datetime | None = None,
    ) -> list[ServiceCluster]:
        check_service_cluster_query(query)
        now = present(now)
        start, end = lookup_window(query.start, query.end, now=now)
        start = self._raw_start(start, now)
        if start >= end:
            return []
        p = _Params(tenant_id, list(query.services), list(SPAN_PLACE_KEYS))
        async with self._lookup_conn() as conn:
            # Spans grouped by the resource keys their place is read from; then the rule in Python (k8s.span_places).
            rows = await conn.fetch(
                f"""WITH s AS (
                        SELECT service_name, recorded_at::timestamptz AS t,
                               (SELECT jsonb_object_agg(key, value)
                                FROM jsonb_each_text(resource_attributes::jsonb)
                                WHERE key = ANY($3::text[])) AS k
                        FROM spans
                        WHERE tenant_id = $1 AND service_name = ANY($2::text[]) AND {' AND '.join(_in_range(p, start, end))}
                          AND strpos(resource_attributes, '"k8s.') > 0
                    )
                    SELECT service_name, k::text AS place, max(t) AS last_seen
                    FROM s WHERE k IS NOT NULL GROUP BY service_name, k""",  # noqa: S608 - placeholders only
                *p.values,
            )
            places = span_places(
                (row["service_name"], _loads(row["place"], {}), to_utc(row["last_seen"])) for row in rows
            )
            if not places:
                return []
            q = _Params(
                tenant_id, sorted({place.namespace for place in places}),
                sorted({place.cluster_uid for place in places} - {""}), sorted({place.pod_uid for place in places} - {""}),
            )
            # Each uid's cluster: its newest point's in the spans' namespaces, of several at one time the greatest.
            found = await conn.fetch(
                f"""WITH p AS (
                        SELECT cluster, resource_attributes::jsonb AS r, recorded_at::timestamptz AS t
                        FROM k8s_metric_points
                        WHERE tenant_id = $1 AND namespace = ANY($2::text[]) AND {' AND '.join(_in_range(q, start, end))}
                    ), u AS (
                        SELECT 'cluster' AS key, r ->> '{CLUSTER_UID_KEY}' AS uid, cluster, t FROM p
                        WHERE r ->> '{CLUSTER_UID_KEY}' = ANY($3::text[])
                        UNION ALL
                        SELECT 'pod' AS key, r ->> '{POD_UID_KEY}' AS uid, cluster, t FROM p
                        WHERE r ->> '{POD_UID_KEY}' = ANY($4::text[])
                    )
                    SELECT DISTINCT ON (key, uid) key, uid, cluster FROM u
                    ORDER BY key, uid, t DESC, cluster COLLATE "C" DESC""",  # noqa: S608 - placeholders only
                *q.values,
            )
        by_uid: dict[str, dict[str, str]] = {"cluster": {}, "pod": {}}
        for row in found:
            by_uid[row["key"]][row["uid"]] = row["cluster"]
        return assemble_clusters(places, by_uid["cluster"], by_uid["pod"])

    async def operation_activity(
        self, tenant_id: str, since: datetime, prefixes: Sequence[str] = DERIVE_PREFIXES,
    ) -> dict[OperationKey, OperationActivity]:
        since = floor_to(to_utc(since), MINUTE)
        window = (tenant_id, _iso(since - _TEXT_MARGIN), since.timestamp())
        async with self._conn() as conn:
            totals = await conn.fetch(
                """SELECT service_name, operation_name,
                          max(recorded_at::timestamptz) AS last_seen,
                          sum(COALESCE(sample_weight, 1))::float8 AS span_count
                   FROM spans
                   WHERE tenant_id = $1 AND recorded_at >= $2
                     AND extract(epoch FROM recorded_at::timestamptz)::float8 >= $3::float8
                   GROUP BY 1, 2""",
                *window,
            )
            latest = await conn.fetch(
                """WITH s AS (
                       SELECT service_name, operation_name, recorded_at::timestamptz AS t,
                              attributes, resource_attributes
                       FROM spans
                       WHERE tenant_id = $1 AND recorded_at >= $2
                         AND extract(epoch FROM recorded_at::timestamptz)::float8 >= $3::float8
                   ), kv AS (
                       SELECT s.service_name, s.operation_name, s.t, a.key, a.value
                       FROM s, jsonb_each(s.attributes::jsonb) a
                       WHERE EXISTS (SELECT 1 FROM unnest($4::text[]) p WHERE starts_with(a.key, p))
                       UNION ALL
                       SELECT s.service_name, s.operation_name, s.t, r.key, r.value
                       FROM s, jsonb_each(s.resource_attributes::jsonb) r
                       WHERE r.key = ANY($5::text[])
                   )
                   SELECT DISTINCT ON (service_name, operation_name, key)
                          service_name, operation_name, key, value::text AS value
                   FROM kv ORDER BY service_name, operation_name, key, t DESC""",
                *window, list(prefixes), list(DERIVE_RESOURCE_KEYS),
            )
        result = {
            OperationKey(r["service_name"], r["operation_name"]): OperationActivity(
                last_seen=to_utc(r["last_seen"]), span_count=float(r["span_count"]),
            )
            for r in totals
        }
        for r in latest:
            key = OperationKey(r["service_name"], r["operation_name"])
            value = read_back(_loads(r["value"], None))
            if key in result and value is not None:
                result[key].latest[r["key"]] = value
        return result

    async def latest_metric_values(
        self, tenant_id: str, since: datetime,
    ) -> dict[OperationKey, dict[str, float]]:
        since = to_utc(since)
        async with self._conn() as conn:
            # A service's k8s points are its operation "": the newest of both tables' points wins.
            rows = await conn.fetch(
                """SELECT DISTINCT ON (service_name, operation_name, metric_name)
                          service_name, operation_name, metric_name, value
                   FROM (
                       SELECT service_name, operation_name, metric_name, value, recorded_at
                       FROM metrics_timeseries
                       WHERE tenant_id = $1 AND recorded_at >= $2
                         AND extract(epoch FROM recorded_at::timestamptz)::float8 >= $3::float8
                       UNION ALL
                       SELECT service_name, '' AS operation_name, metric_name, value, recorded_at
                       FROM k8s_metric_points
                       WHERE tenant_id = $1 AND service_name <> '' AND recorded_at >= $2
                         AND extract(epoch FROM recorded_at::timestamptz)::float8 >= $3::float8
                   ) p
                   ORDER BY service_name, operation_name, metric_name, recorded_at::timestamptz DESC""",
                tenant_id, _iso(since - _TEXT_MARGIN), since.timestamp(),
            )
        result: dict[OperationKey, dict[str, float]] = {}
        for r in rows:
            key = OperationKey(r["service_name"], r["operation_name"] or "")
            result.setdefault(key, {})[r["metric_name"]] = float(r["value"])
        return result

    # -- ops -----------------------------------------------------------------------

    async def service_edges(self, tenant_id: str, start: datetime, end: datetime) -> list[ServiceEdge]:
        start, end = edge_window(start, end)
        child_start = start - CHILD_SLACK
        async with self._conn() as conn:
            # Each client span and its child, if one ended in [start - CHILD_SLACK, end):
            # found through idx_spans_parent, within the tenant.
            rows = await conn.fetch(
                """SELECT c.service_name, child.service_name AS callee, c.attributes, c.duration_ms,
                          COALESCE(c.sample_weight, 1) AS weight,
                          COALESCE(c.is_error, c.status_code = 2) OR COALESCE(child.failed, false) AS failed
                   FROM spans c
                   LEFT JOIN LATERAL (
                       SELECT s.service_name, COALESCE(s.is_error, s.status_code = 2) AS failed
                       FROM spans s
                       WHERE s.parent_span_id = c.id AND s.tenant_id = c.tenant_id AND s.trace_id = c.trace_id
                         AND s.span_kind = ANY($7::text[])
                         AND extract(epoch FROM s.recorded_at::timestamptz)::float8 >= $8::float8
                         AND extract(epoch FROM s.recorded_at::timestamptz)::float8 < $5::float8
                       LIMIT 1
                   ) child ON true
                   WHERE c.tenant_id = $1 AND c.recorded_at >= $2 AND c.recorded_at < $3
                     AND extract(epoch FROM c.recorded_at::timestamptz)::float8 >= $4::float8
                     AND extract(epoch FROM c.recorded_at::timestamptz)::float8 < $5::float8
                     AND c.span_kind = ANY($6::text[])""",
                tenant_id, _iso(start - _TEXT_MARGIN), _iso(end + _TEXT_MARGIN), start.timestamp(),
                end.timestamp(), list(CLIENT_KINDS), list(SERVER_KINDS), child_start.timestamp(),
            )
        cells: EdgeCells = {}
        for row in rows:
            add_call(
                cells, row["service_name"], row["callee"], read_back_all(_loads(row["attributes"], {})),
                weight=float(row["weight"]), failed=bool(row["failed"]), duration_ms=float(row["duration_ms"]),
            )
        return assemble_edges(cells)

    async def apply_retention(self, retention: RetentionSettings) -> None:
        now = datetime.now(timezone.utc)
        self._retention_days = retention.raw_days
        failed: list[tuple[str, Exception]] = []
        for table, days in (
            ("spans", retention.raw_days), ("metrics_timeseries", retention.raw_days),
            ("telemetry_events", retention.log_days), ("k8s_metric_points", retention.raw_days),
            ("k8s_events", retention.log_days),
        ):
            cutoff = kept_from(days, now)
            if cutoff is None:
                continue  # kept forever
            try:
                deleted = await self._delete_before(table, _iso(cutoff))
            except Exception as exc:
                logger.error("Retention couldn't delete from %s: %s", table, exc)
                failed.append((table, exc))
                continue
            if deleted:
                logger.info("Retention removed %d rows from %s", deleted, table)
        if failed:
            raise TelemetryRetentionError([table for table, _ in failed], [exc for _, exc in failed])

    async def _delete_before(self, table: str, cutoff: str) -> int:
        """Delete rows older than ``cutoff`` in batches, each its own short transaction.

        One DELETE over weeks of telemetry would hold one long transaction
        (WAL, dead tuples, lock waits for ingest); batches keep each one small.
        """
        total = 0
        while True:
            async with self._conn() as conn:
                status = await conn.execute(
                    f"""DELETE FROM {table} WHERE ctid = ANY(ARRAY(
                            SELECT ctid FROM {table} WHERE recorded_at < $1 LIMIT $2))""",  # noqa: S608
                    cutoff, RETENTION_BATCH_ROWS,
                )
            deleted = int(status.split()[-1])
            total += deleted
            if deleted < RETENTION_BATCH_ROWS:
                return total
            await asyncio.sleep(0)  # let ingest and queries in between batches

    async def delete_tenant(self, tenant_id: str) -> None:
        async with self._conn() as conn:
            for table in ("spans", "metrics_timeseries", "telemetry_events", "k8s_metric_points", "k8s_events"):
                await conn.execute(f"DELETE FROM {table} WHERE tenant_id = $1", tenant_id)  # noqa: S608
