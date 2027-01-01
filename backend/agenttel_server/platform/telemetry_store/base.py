"""The telemetry store interface: the only way code writes or reads telemetry.

Spans, logs, metric points and the SLI series live behind this interface.
Postgres keeps everything else (the control plane). Three implementations
pass one contract suite (``tests/telemetry_store/``): in-memory (the test
fake), Postgres (today's tables) and ClickHouse (the default).

Rules every implementation keeps:

    tenant ─────────▶ always an argument, never the ContextVar
    now ────────────▶ the caller's, on every read that plans by time (resolution, retention
                      horizon, entry lookback): the one its range was built from, so
                      [now − 7 d, now) reads minutes and starts 7 days back. None: the
                      store's own clock, read once for the call
    sli_series ─────▶ dense buckets, epoch-aligned, [start, end), resolution
                      by age (minutes within 7 days, hours beyond), or the caller's pin:
                      one of a chart's buckets reads as the chart read it; a drill-down's
                      (lookup=True) under the store's lookup limit, as sli_breakdown.
                      from_range_start=True counts the first bucket only from the range's
                      start, so the series adds up to sli_window over the same range
    held ───────────▶ sli_held_from: the first whole bucket a series at a resolution counts, after
                      retention's cut and the store's own start, as sli_window's start is;
                      span_retention_horizon: the oldest raw span kept; both as of the caller's now
    sli_breakdown ──▶ one key's sli_series, planned and held as it is, split by operation: each
                      counted by the key's rule, ranked over the whole read and folded in the store,
                      the first MAX_BREAKDOWN_OPERATIONS named and the rest summed as others
    sli_window ─────▶ one bucket per key over [start, end), not aligned to W;
                      its start says how far back the store's data goes
                      (sli_window_start says the same without reading)
    sli_inside ─────▶ only what lies wholly inside [start, end), for correction windows:
                      whole minutes while they're held, then whole hours
    sli_first_request ▶ each key's own first request in a range: an operation can be
                      newer than its service
    raw spans ──────▶ find_spans, count_spans: each span filtered on itself, by the SLI's own
                      rules where it asks (an entry span, a histogram bucket), never from before
                      span_retention_horizon as of the caller's now, which its default range
                      ends at too; ties on time by (trace_id, span_id); a count is bounded in
                      rows (MAX_SPAN_COUNT) and time (SPAN_COUNT_SECONDS); a lookup on its caller's
                      budget (a drill-down's, DRILL_SPANS_SECONDS) runs within it, every read of it
                      together, behind the SLI reads; one without keeps the store's lookup limit
    what counts ────▶ a key's entry spans if it has a deciding one (SERVER, CONSUMER, unknown
                      kind), else all its spans, whatever range is read (series.py);
                      all_spans=True is for a caller that isn't reading an SLI, and asks what an
                      operation's spans did
    totals ─────────▶ sums of sampling weights (floats)
    latency ────────▶ percentiles from the shared exponential histogram,
                      so every store returns the same values
    can't answer ───▶ TelemetryStoreUnavailableError, never an empty result
    over a limit ───▶ ValueError (bad request) or TelemetryQueryLimitError (the
                      store refused the query's cost)
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import (
    K8sEvent,
    K8sEventQuery,
    K8sMetricPoint,
    K8sMetricQuery,
    K8sMetricSeries,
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
)

# Limits. Callers with more SLO keys split them into chunks.
MAX_KEYS_PER_CALL = 1000
MAX_BUCKETS_PER_KEY = 10_080  # 7 days of minutes
# A breakdown reads one chart's buckets, or finer cells, never more of them (platform/drill.bars_for): a chart
# has at most 400 (slo/charts.MAX_BUCKETS), and one more when its start isn't on its step. Each is a row
# for every operation it names and one for the others: at most 51 × 401, a fifth of the 100,000 rows the
# ClickHouse reader returns, and the cells a request builds stay a few thousand.
MAX_BREAKDOWN_OPERATIONS = 50
MAX_BREAKDOWN_BUCKETS = 401
MAX_TRACES = 100
MAX_SPANS = 100
# A count of raw spans stops at this many, and at this many seconds raises TelemetryQueryLimitError: a drill-down
# shows "of N" from the rollups, and asks the raw spans only whether they cover them.
MAX_SPAN_COUNT = 10_000
SPAN_COUNT_SECONDS = 3
# A drill-down's list of raw spans, on a click: its find_spans runs within this many seconds in all, behind the
# SLI reads the built-in agents and the charts make, then raises TelemetryQueryLimitError. The Traces pages'
# lookups pass no budget and keep the store's own limit.
DRILL_SPANS_SECONDS = 5
MAX_LOGS = 500
# k8s_metric_values: series a read returns, and metric names a query names.
MAX_K8S_SERIES = 10_000
MAX_K8S_METRIC_NAMES = 100
# k8s_events: events a read returns (MAX_LOGS' size), and reasons a query names.
MAX_K8S_EVENTS = 500
MAX_K8S_EVENT_REASONS = 50
# k8s_pod_workloads: pods a read returns, and pods a query names.
MAX_K8S_PODS = 10_000
MAX_K8S_PODS_NAMED = 1000
# k8s_metric_series: buckets a read may return in all (its limit of series times its buckets), each whole minutes
# from a minute to a day.
MAX_K8S_SERIES_CELLS = 200_000
MIN_K8S_SERIES_STEP = timedelta(minutes=1)
MAX_K8S_SERIES_STEP = timedelta(days=1)
# service_clusters: services a query names.
MAX_SERVICE_CLUSTER_SERVICES = 50
DEFAULT_LOOKUP_RANGE = timedelta(hours=1)
MAX_LOOKUP_RANGE = timedelta(days=7)

# Attribute prefixes the worker's derive pass reads.
DERIVE_PREFIXES: tuple[str, ...] = (
    "agenttel.baseline.",
    "agenttel.slo.",
    "agenttel.deployment.",
    "agenttel.deploy.",
    "agenttel.topology.",
    "agenttel.dependency.",
)
DERIVE_RESOURCE_KEYS: tuple[str, ...] = ("service.version", "deployment.environment")


class TelemetryStoreUnavailableError(Exception):
    """The store can't answer right now. Never the same as "no data"."""


class TelemetryQueryLimitError(Exception):
    """The store refused a query that went over its time or memory limits."""


class TelemetryRequestError(ValueError):
    """A request the store won't run: over a limit, or an empty or too-long range."""


def error_kind(exc: BaseException) -> str | None:
    """The kind agenttel_telemetry_store_errors_total counts a store error as, None for any other error."""
    if isinstance(exc, TelemetryStoreUnavailableError):
        return "unavailable"
    if isinstance(exc, TelemetryQueryLimitError):
        return "query_limit"
    return None


class TelemetryRetentionError(Exception):
    """A retention run that couldn't remove all it should: ``failed`` names each step that failed (a
    table, a table's partition or its TTL). Every other step was tried, and the next run tries again.
    ``kinds``: the kinds of store error among ``errors``, the steps' own (``error_kind``), so the run
    is counted as any other call that met them."""

    def __init__(self, failed: Sequence[str], errors: Sequence[BaseException] = ()) -> None:
        self.failed = list(failed)
        self.kinds = sorted({kind for kind in map(error_kind, errors) if kind is not None})
        super().__init__("retention steps failed: " + ", ".join(self.failed))


def check_keys(keys: Sequence[OperationKey]) -> None:
    """Reject an ``sli_series`` call over the key limit; callers chunk instead."""
    if len(keys) > MAX_KEYS_PER_CALL:
        raise TelemetryRequestError(
            f"{len(keys)} keys in one call; the limit is {MAX_KEYS_PER_CALL}, split them into chunks",
        )


def check_limit(limit: int, maximum: int) -> None:
    """Reject a lookup asking for more rows than the store returns."""
    if limit < 1 or limit > maximum:
        raise TelemetryRequestError(f"limit must be between 1 and {maximum}")


def lookup_window(
    start: datetime | None, end: datetime | None, *, now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """The time range of a trace or log lookup: the last hour by default, 7 days at most."""
    from agenttel_server.platform.telemetry_store.series import to_utc

    end = to_utc(end) if end else to_utc(now) if now else datetime.now(timezone.utc)
    start = to_utc(start) if start else end - DEFAULT_LOOKUP_RANGE
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    if end - start > MAX_LOOKUP_RANGE:
        raise TelemetryRequestError("a lookup covers at most 7 days")
    return start, end


def lookup_since(since: datetime, *, now: datetime) -> datetime:
    """``since`` in UTC, for a read of everything since then: at most 7 days before ``now``."""
    from agenttel_server.platform.telemetry_store.series import to_utc

    since = to_utc(since)
    if since < to_utc(now) - MAX_LOOKUP_RANGE:
        raise TelemetryRequestError("a lookup covers at most 7 days")
    return since


def check_k8s_metric_query(query: K8sMetricQuery) -> None:
    """Reject a ``k8s_metric_values`` query over its limits."""
    check_limit(query.limit, MAX_K8S_SERIES)
    if query.metric_names is not None and len(query.metric_names) > MAX_K8S_METRIC_NAMES:
        raise TelemetryRequestError(f"a query names at most {MAX_K8S_METRIC_NAMES} metrics")


def check_k8s_event_query(query: K8sEventQuery) -> None:
    """Reject a ``k8s_events`` query over its limits."""
    check_limit(query.limit, MAX_K8S_EVENTS)
    if query.reasons is not None and len(query.reasons) > MAX_K8S_EVENT_REASONS:
        raise TelemetryRequestError(f"a query names at most {MAX_K8S_EVENT_REASONS} reasons")


def check_k8s_pod_query(query: K8sPodQuery) -> None:
    """Reject a ``k8s_pod_workloads`` query over its limits."""
    check_limit(query.limit, MAX_K8S_PODS)
    if query.pods is not None and len(query.pods) > MAX_K8S_PODS_NAMED:
        raise TelemetryRequestError(f"a query names at most {MAX_K8S_PODS_NAMED} pods")


def check_k8s_workload_event_query(query: K8sWorkloadEventQuery) -> None:
    """Reject a ``k8s_workload_events`` query over its limits."""
    check_limit(query.limit, MAX_K8S_EVENTS)
    if query.reasons is not None and len(query.reasons) > MAX_K8S_EVENT_REASONS:
        raise TelemetryRequestError(f"a query names at most {MAX_K8S_EVENT_REASONS} reasons")


def check_k8s_series_query(query: K8sSeriesQuery, start: datetime, end: datetime) -> None:
    """Reject a ``k8s_metric_series`` query over its limits, for its range [start, end) (``lookup_window``'s):
    a step that isn't whole minutes from a minute to a day, or more than MAX_K8S_SERIES_CELLS buckets in all."""
    check_limit(query.limit, MAX_K8S_SERIES)
    if query.metric_names is not None and len(query.metric_names) > MAX_K8S_METRIC_NAMES:
        raise TelemetryRequestError(f"a query names at most {MAX_K8S_METRIC_NAMES} metrics")
    step = query.step
    if not MIN_K8S_SERIES_STEP <= step <= MAX_K8S_SERIES_STEP or step % MIN_K8S_SERIES_STEP:
        raise TelemetryRequestError("a step is whole minutes, from a minute to a day")
    buckets = -((end - start) // -step)  # ceil
    if query.limit * buckets > MAX_K8S_SERIES_CELLS:
        raise TelemetryRequestError(
            f"{query.limit} series of {buckets} buckets is over {MAX_K8S_SERIES_CELLS}: a longer step, a shorter "
            "range or a lower limit",
        )


def check_service_cluster_query(query: ServiceClusterQuery) -> None:
    """Reject a ``service_clusters`` query naming no service, or over MAX_SERVICE_CLUSTER_SERVICES."""
    if not 1 <= len(query.services) <= MAX_SERVICE_CLUSTER_SERVICES:
        raise TelemetryRequestError(f"a query names 1 to {MAX_SERVICE_CLUSTER_SERVICES} services")


class TelemetryStore(ABC):
    """Writes and reads telemetry for one tenant at a time."""

    name: str = "abstract"

    async def initialize(self) -> None:  # noqa: B027 - optional hook
        """Connect and prepare; called once at startup."""

    async def close(self) -> None:  # noqa: B027 - optional hook
        """Release connections; called once at shutdown."""

    @abstractmethod
    async def health(self) -> StoreHealth:
        """Whether the store can answer queries right now."""

    # -- writes: return once stored, else raise TelemetryStoreUnavailableError --------

    @abstractmethod
    async def write_spans(
        self, tenant_id: str, spans: Sequence[SpanRecord], *, dedup_token: str | None = None,
    ) -> None:
        """Store spans. A batch resent with the same token is stored once."""

    @abstractmethod
    async def write_logs(
        self, tenant_id: str, logs: Sequence[LogRecord], *, dedup_token: str | None = None,
    ) -> None:
        """Store log records. A batch resent with the same token is stored once."""

    @abstractmethod
    async def write_metric_points(
        self, tenant_id: str, points: Sequence[MetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        """Store metric data points; a batch resent with the same ``dedup_token`` is stored once."""

    @abstractmethod
    async def write_k8s_metric_points(
        self, tenant_id: str, points: Sequence[K8sMetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        """Store k8s metric points (k8s.py); a batch resent with the same ``dedup_token`` is stored once."""

    @abstractmethod
    async def write_k8s_events(
        self, tenant_id: str, events: Sequence[K8sEvent], *, dedup_token: str | None = None,
    ) -> None:
        """Store k8s event observations (k8s.k8s_event); a batch resent with the same ``dedup_token`` is
        stored once."""

    # -- reads ---------------------------------------------------------------------

    @abstractmethod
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
        """Total, errors and latency per bucket for every key, in one call. ``with_p99`` False is for
        a caller that only counts: asked for no percentile and no histogram, the store reads none,
        which on a long range over many keys is most of the read's memory. ``now``: the caller's,
        which the resolution and retention are measured back from (see the rules above).
        ``resolution``: MINUTE or HOUR, read at instead of what the range's age says
        (``series.plan_series``); retention still cuts where ``sli_held_from`` says for it.
        ``from_range_start``: the first bucket, its start on the step's grid as ever, counts only from
        ``start`` floored to the resolution, where ``sli_window`` starts too. Without it, from its own start.
        ``lookup``: a read someone waiting on a panel may give up on (a drill-down's), which runs under
        the store's lookup limit, as ``sli_breakdown`` always does, and past it raises
        TelemetryQueryLimitError; what it counts is the same."""

    @abstractmethod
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
        """``sli_series`` for one key, planned and held exactly as it is with this ``now``, ``resolution``
        and ``from_range_start``, with its operations apart: each counted by the key's rule, ranked by
        ``rank`` over the whole read, the first ``max_operations`` named and the rest summed as ``others``,
        in the store, so a service with thousands of operations still returns ``max_operations`` + 1 rows a
        bucket. Always with histograms;
        percentiles on its series only, since a caller adds an operation's buckets up and reads its
        percentiles from their merged histogram. Its operations and others add up to its series, bucket by
        bucket (``series.assemble_breakdown``).
        Raises TelemetryRequestError over MAX_BREAKDOWN_BUCKETS buckets or MAX_BREAKDOWN_OPERATIONS named."""

    @abstractmethod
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
        """One bucket per key over [start floored to the resolution, end): totals and a merged p99.

        For burn windows and budgets ("the last 6 hours", "the last 30 days"):
        unlike ``sli_series`` with step = W, the bucket isn't aligned to a
        multiple of W. When the store's retention starts after ``start``, the
        bucket's ``start`` is the oldest time it covers, so callers can tell
        a short history from a quiet one. Planned against ``now``, the caller's: a
        window starting 7 days before it reads whole minutes, one starting earlier whole
        hours, from the hour it starts in.
        """

    @abstractmethod
    async def sli_window_start(self, start: datetime, end: datetime, *, now: datetime | None = None) -> datetime:
        """Where ``sli_window(start, end, now=now)`` would start, without reading any telemetry:
        later than ``start`` when retention, or the store's own start, cuts the window short."""

    @abstractmethod
    async def sli_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        """The oldest time retention leaves in the SLI rollup a long read uses, as of ``now``, None while
        nothing is deleted. Retention alone, unlike ``sli_window_start``: a store that began recently has
        deleted nothing, and its windows really are still growing."""

    @abstractmethod
    async def sli_held_from(self, resolution: timedelta, *, now: datetime | None = None) -> datetime | None:
        """The first whole bucket of ``resolution`` (MINUTE or HOUR) the store holds as of ``now``, None while
        it holds everything: where every ``sli_series`` read at that resolution starts counting, whatever its
        start, since a bucket retention cut through reads as empty. No earlier than the bucket the store's own
        start falls in, as ``sli_window`` starts: a span that ended before it is in no series, breakdown or
        window. A read at a finer resolution than a chart's holds the chart's spans only from here on."""

    @abstractmethod
    async def span_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        """The oldest span time raw retention keeps as of ``now``, None while nothing deletes spans. Raw spans
        can be kept for less time than the SLI series counts them (ClickHouse's rollups outlive them): a
        bucket's own spans are there only after this."""

    @abstractmethod
    async def sli_inside(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, with_latency: bool = False, now: datetime | None = None,
    ) -> dict[OperationKey, list[SliBucket]]:
        """Per key, the buckets with requests lying wholly inside [start, end), oldest first:
        whole minutes while the store holds minutes, whole hours before that, at any age
        (``series.plan_inside``). What a correction window subtracts: a bucket only partly
        inside stays counted, so nothing outside the correction is ever removed. Cut by retention
        alone, not where the store began: a read in hours counts the whole hour it began in, so
        each caller starts a correction where the read it subtracts from starts counting.
        """

    @abstractmethod
    async def sli_first_request(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        """Per key, the start of the first bucket with requests in [start, end), None for a key
        with none. To the minute within the last 3 days, a whole hour may be all a store
        says before that. No later than the first request, and never from before retention.
        """

    @abstractmethod
    async def sli_last_bucket(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        """Per key, the start of the last bucket of ``step`` with requests: what ``sli_series`` over
        the same arguments has as its last bucket with requests, without building the others. None for
        a key with none."""

    @property
    def started_at(self) -> datetime | None:
        """When this store began holding telemetry, if it started later than the service
        did (a switch to a new store); None when it's as old as the install's telemetry."""
        return None

    @abstractmethod
    async def history_start(self, tenant_id: str, *, now: datetime | None = None) -> datetime | None:
        """When the tenant's history starts: its oldest span the store still answers for,
        None when it has none. Never earlier than where an ``sli_window`` over all of
        time would start (retention, and a store's own start); a store that reads hourly
        rollups for this answers to the hour.
        """

    @abstractmethod
    async def get_trace(self, tenant_id: str, trace_id: str) -> list[SpanRecord]:
        """Every span of one trace, oldest first; empty if it expired or never existed."""

    @abstractmethod
    async def find_traces(self, tenant_id: str, query: TraceQuery) -> list[TraceSummary]:
        """Recent, slow or failed traces, newest first."""

    @abstractmethod
    async def find_spans(
        self, tenant_id: str, query: SpanQuery, *, now: datetime | None = None, budget: float | None = None,
    ) -> list[SpanRecord]:
        """Spans in [start, end) by when they ended, each filtered on its own service, operation,
        kind, status, duration, histogram bucket and weight. Newest or slowest first, ties on time
        by (trace_id, span_id) descending, a retried batch's duplicate once. No other span of their
        traces is read, so its cost doesn't depend on how big the traces are. ``now``: the caller's,
        which the default range ends at and the retention horizon is measured back from: nothing
        from before ``span_retention_horizon(now=now)`` is read. ``budget``: seconds the caller gives
        the whole lookup (a drill-down's DRILL_SPANS_SECONDS), which then runs behind the SLI reads,
        on less memory, and past it raises TelemetryQueryLimitError; None, the store's lookup limit.
        """

    @abstractmethod
    async def count_spans(
        self, tenant_id: str, query: SpanQuery, *, by: SpanGroupBy | None = None, cap: int = MAX_SPAN_COUNT,
        now: datetime | None = None,
    ) -> SpanCount:
        """The stored spans ``find_spans`` would choose from (its order and limit aside), at most ``cap``
        (1 to MAX_SPAN_COUNT): how many rows, a retried batch's duplicate included where the store keeps
        one, and their weight. With ``by=STATUS``, split by status code (``traces.status_key``), from the
        same rows. Over SPAN_COUNT_SECONDS it raises TelemetryQueryLimitError rather than return part of
        a count that would look whole.
        """

    @abstractmethod
    async def search_logs(self, tenant_id: str, query: LogQuery) -> list[LogRecord]:
        """Log records matching the query, newest first."""

    @abstractmethod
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
        """Metric points bucketed by step, only buckets that have points, oldest first. A service's k8s metric
        points (those whose resource named it: ``K8sMetricPoint.service_name``) are among its points, under
        operation ``""``: an operation of None or ``""`` reads them beside its own, merged per bucket, and any
        other operation reads none."""

    @abstractmethod
    async def k8s_metric_values(
        self, tenant_id: str, query: K8sMetricQuery, *, now: datetime | None = None,
    ) -> K8sMetricValues:
        """Per k8s series with points in [start, end) (``lookup_window`` as of ``now``: the last hour by
        default, 7 days at most), its count, first, last, min and max values and times, the sum of its
        values (``sum``: for a counter, stored as its increases, how much it grew in the range; for a gauge,
        the sum of what was sent), and the node, workload and resource of its last point. First is the lowest value among the oldest points, last
        the highest among the newest, so every store picks the same one. Ordered by cluster, namespace,
        object_kind, object_name, pod, metric_name, then the attributes as stored text (k8s.attributes_text),
        each in byte order. Of two newest points with one value and a different node, workload or resource,
        which one's are returned is unspecified. At most ``limit`` series; ``capped`` when more matched.
        Never from before the raw retention horizon. Points are as ingest stores them: a cumulative monotonic
        sum's point is its increase since its stream's previous point (an interval's, not a running total);
        gauges and other sums are as sent. Raises TelemetryRequestError over MAX_K8S_SERIES series or
        MAX_K8S_METRIC_NAMES names. The workload filter is by the workload each point was stored with, so a
        ReplicaSet's own points stay the ReplicaSet's; ``k8s_metric_series`` resolves a ReplicaSet's Deployment."""

    @abstractmethod
    async def k8s_events(
        self, tenant_id: str, query: K8sEventQuery, *, now: datetime | None = None,
    ) -> list[K8sEvent]:
        """k8s events observed in [start, end) (``lookup_window`` as of ``now``: the last hour by default, 7
        days at most), the filters applied to each observation, each event (cluster, uid) once as its newest
        observation there (of two at one time, the higher count, then the higher type, reason,
        namespace, object kind, object name and detail codes joined by ",", in that order, in byte order: every
        store picks the same one), with that observation's ``detail_codes``, its ``first_seen`` the earliest
        among the observations the read takes. Newest first, then by uid and
        cluster descending, each in byte order; at most ``limit``. Never from before the log retention horizon.
        Raises TelemetryRequestError over MAX_K8S_EVENTS events or MAX_K8S_EVENT_REASONS reasons."""

    @abstractmethod
    async def service_workloads(
        self, tenant_id: str, since: datetime, *, now: datetime | None = None,
    ) -> list[ServiceWorkload]:
        """Per (service, cluster, namespace, workload) its spans named since ``since`` (k8s.span_workload:
        spans naming no namespace and no workload count for none), with the newest of those spans' ends.
        Ordered by service, cluster, namespace, workload kind and name, each in byte order. ``since`` at most 7
        days before ``now`` (``lookup_since``; TelemetryRequestError further back), and never from before the
        raw retention horizon."""

    @abstractmethod
    async def k8s_pod_workloads(
        self, tenant_id: str, query: K8sPodQuery, *, now: datetime | None = None,
    ) -> K8sPodWorkloads:
        """Per k8s pod (cluster, namespace, pod) among the k8s points in [start, end) that name one (a container's,
        volume's or pod's; ``lookup_window`` as of ``now``: the last hour by default, 7 days at most): its oldest
        and newest point's times, and its uid, node, ReplicaSet and workload from its newest point (of several at
        that time, the one whose workload kind, workload name, ReplicaSet, uid and node are greatest, in that order,
        in byte order). A pod whose workload is its ReplicaSet belongs to that ReplicaSet's Deployment when the
        names Kubernetes gives them say so (k8s.Owners: the Deployment's own data is in the range in the same
        cluster and namespace, no point names the ReplicaSet with another workload, and no pod's point names it
        with no workload in a cluster where pods' points name Deployments); ``workload_by_name`` says so. Where the
        Collector names pods' Deployments, the pod's own points are such a point, so it keeps its ReplicaSet. The
        filters apply after that: a Deployment's takes those pods too. Ordered by cluster, namespace and pod, each
        in byte order; at most ``limit``, ``capped`` when more matched. Never from before the raw retention
        horizon. Raises TelemetryRequestError over MAX_K8S_PODS pods or MAX_K8S_PODS_NAMED pods named."""

    @abstractmethod
    async def k8s_workload_events(
        self, tenant_id: str, query: K8sWorkloadEventQuery, *, now: datetime | None = None,
    ) -> list[K8sWorkloadEvent]:
        """The k8s events in the query's cluster and namespace observed in [start, end) (``lookup_window``) about
        a workload: about the workload itself (``via`` "workload"), a ReplicaSet it owns ("replicaset": one a pod's
        point in the range names with the workload or, for a Deployment, one it owns by name, k8s.Owners) or one
        of its pods ("pod": one whose points in the range give it the workload, as ``k8s_pod_workloads`` decides,
        or, for a Deployment, a pod with no points whose name is one of its ReplicaSets' pods' by the names
        Kubernetes gives them, among the ReplicaSets the namespace's points and events name). ``by_name`` says
        when names tied it. Each event is read as ``k8s_events`` reads it: the filters applied to each
        observation, its newest observation with that observation's ``detail_codes``, the earliest ``first_seen``,
        the same tie rule and order; at most
        ``limit``, taken after the rule. Never from before the log retention horizon (the pods' points: the raw
        horizon). Raises TelemetryRequestError over MAX_K8S_EVENTS events or MAX_K8S_EVENT_REASONS reasons."""

    @abstractmethod
    async def k8s_metric_series(
        self, tenant_id: str, query: K8sSeriesQuery, *, now: datetime | None = None,
    ) -> K8sMetricSeries:
        """Each k8s series (as ``k8s_metric_values`` keys it) in [start, end) (``lookup_window``) in buckets of
        ``step``, a multiple of it since the Unix epoch, only those with points, oldest first: each bucket's count,
        sum, lowest and highest value, and last (the highest among its newest points). A series' workload is its
        newest point's; a ReplicaSet's own series belongs to the Deployment a pod's point names with it, else the
        one its name says (as ``k8s_pod_workloads`` decides for a pod), so a Deployment's filter takes its own
        series, its pods' and containers' and its ReplicaSets'. ``held_from``: the first bucket the store holds
        whole (series.first_counted: after the raw retention horizon, and from the bucket the store began in),
        None while it holds everything; points count from the later of it and ``start``, and no bucket starts
        before it. Series in ``k8s_metric_values``' order, at most ``limit``, ``capped`` when more matched. Raises
        TelemetryRequestError over MAX_K8S_SERIES series, MAX_K8S_METRIC_NAMES names or MAX_K8S_SERIES_CELLS
        buckets in all, or for a step that isn't whole minutes from a minute to a day."""

    @abstractmethod
    async def service_clusters(
        self, tenant_id: str, query: ServiceClusterQuery, *, now: datetime | None = None,
    ) -> list[ServiceCluster]:
        """For the services' spans in [start, end) (``lookup_window``) whose resource names a namespace or a
        workload (k8s.span_workload) and no ``k8s.cluster.name``: the cluster they ran in, by the span resource's
        ``k8s.cluster.uid`` on that cluster's k8s points in the spans' namespaces (``matched_by`` "cluster_uid"),
        else its ``k8s.pod.uid`` on them ("pod_uid"); each uid's cluster is its newest such point's (of several at
        one time, the greatest name in byte order). Never by a namespace's or a workload's name. Spans matching
        neither give cluster "" and ``matched_by`` "". One row per service, namespace, workload, cluster and
        ``matched_by``, with the newest of those spans' ends, ordered by those fields in byte order. Spans that name
        a cluster are ``service_workloads``'. Never from before the raw retention horizon. Raises
        TelemetryRequestError for no service or over MAX_SERVICE_CLUSTER_SERVICES."""

    @abstractmethod
    async def operation_activity(
        self, tenant_id: str, since: datetime, prefixes: Sequence[str] = DERIVE_PREFIXES,
    ) -> dict[OperationKey, OperationActivity]:
        """Per operation since ``since`` floored to the minute: last seen, weighted span
        count, and the latest value of every attribute under ``prefixes`` (plus the derive
        resource keys). Whole minutes, so a store can answer from minute rollups; ``prefixes``
        must be a subset of DERIVE_PREFIXES (ClickHouse keeps only those)."""

    @abstractmethod
    async def latest_metric_values(
        self, tenant_id: str, since: datetime,
    ) -> dict[OperationKey, dict[str, float]]:
        """Per (service, operation) with metric points since ``since``: each metric's newest value.

        The derive pass puts OTLP metrics in the snapshot with it. The
        operation is as written: ``""`` for a service-level metric, never None.
        A service's k8s metric points are among its points, under operation
        ``""``: the newest of its own and its k8s points of a name wins (of two
        at one time, either).
        """

    @abstractmethod
    async def service_edges(self, tenant_id: str, start: datetime, end: datetime) -> list[ServiceEdge]:
        """Calls between services over [start, end), from CLIENT and PRODUCER spans.

        The rule is in ``edges.py``: a client span whose child SERVER or CONSUMER span is in
        another service is a call to it; one with no such child, a call to the leaf its
        attributes name; a child in the same service, no edge. At most MAX_EDGES edges,
        most calls first. Raises TelemetryRequestError for a range over MAX_EDGE_RANGE.
        """

    # -- ops -----------------------------------------------------------------------

    @abstractmethod
    async def apply_retention(self, retention: RetentionSettings) -> None:
        """Remove telemetry older than the retention settings, whenever it was written; a setting of 0
        or less keeps what it covers forever (``kept_from``). Each table is tried whatever another did,
        then TelemetryRetentionError names what failed."""

    @abstractmethod
    async def delete_tenant(self, tenant_id: str) -> None:
        """Remove every row of one tenant."""
