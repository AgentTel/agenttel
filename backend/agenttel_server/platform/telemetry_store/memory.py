"""In-memory telemetry store: the fake for unit tests, and the plainest reading of the contract.

Keeps raw spans, logs and points in lists per tenant and computes every
answer from them with the shared helpers, so it returns exactly what the
Postgres and ClickHouse stores return for the same input. Unit tests
seed it with spans instead of mocking the store.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from itertools import islice

from agenttel_server.models.service import is_deciding_span, is_entry_span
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
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.attributes import read_back, read_back_all
from agenttel_server.platform.telemetry_store.base import (
    DERIVE_PREFIXES,
    DERIVE_RESOURCE_KEYS,
    MAX_BREAKDOWN_OPERATIONS,
    MAX_LOGS,
    MAX_SPAN_COUNT,
    MAX_SPANS,
    MAX_TRACES,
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
from agenttel_server.platform.telemetry_store.k8s import (
    CLUSTER_UID_KEY,
    POD_UID_KEY,
    Owners,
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
    names_deployments,
    owner_fact,
    pods_seen,
    span_places,
)
from agenttel_server.platform.telemetry_store.series import (
    ALL_SPANS,
    MINUTE,
    CellKey,
    EntryRule,
    SeriesPlan,
    SliCell,
    assemble_breakdown,
    assemble_series,
    assemble_window,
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
    to_utc,
)
from agenttel_server.platform.telemetry_store.traces import (
    span_count,
    status_codes,
    summarize_trace,
)


class MemoryTelemetryStore(TelemetryStore):
    """Everything in process memory; ``available = False`` simulates an outage."""

    name = "memory"

    def __init__(self, now: Callable[[], datetime] | None = None) -> None:
        self.available = True
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._spans: dict[str, list[SpanRecord]] = {}
        self._logs: dict[str, list[LogRecord]] = {}
        self._points: dict[str, list[MetricPoint]] = {}
        self._k8s_points: dict[str, list[K8sMetricPoint]] = {}
        self._k8s_events: dict[str, list[K8sEvent]] = {}
        self._tokens: set[tuple[str, str, str]] = set()  # (tenant, signal, token)
        self._horizon: datetime | None = None  # oldest span time kept, once retention has run
        self._started_at: datetime | None = None  # set to play a store switched to recently

    @property
    def started_at(self) -> datetime | None:
        return self._started_at

    def _check(self) -> None:
        if not self.available:
            raise TelemetryStoreUnavailableError("in-memory store marked unavailable")

    def _present(self, now: datetime | None) -> datetime:
        """The caller's now, else this store's clock (``series.present``)."""
        return to_utc(now) if now is not None else to_utc(self._now())

    def _seen(self, tenant_id: str, signal: str, dedup_token: str | None) -> bool:
        if dedup_token is None:
            return False
        key = (tenant_id, signal, dedup_token)
        if key in self._tokens:
            return True
        self._tokens.add(key)
        return False

    async def health(self) -> StoreHealth:
        return StoreHealth(ok=self.available, backend=self.name)

    # -- writes --------------------------------------------------------------------

    async def write_spans(
        self, tenant_id: str, spans: Sequence[SpanRecord], *, dedup_token: str | None = None,
    ) -> None:
        self._check()
        if self._seen(tenant_id, "spans", dedup_token):
            return
        self._spans.setdefault(tenant_id, []).extend(s.model_copy(deep=True) for s in spans)

    async def write_logs(
        self, tenant_id: str, logs: Sequence[LogRecord], *, dedup_token: str | None = None,
    ) -> None:
        self._check()
        if self._seen(tenant_id, "logs", dedup_token):
            return
        self._logs.setdefault(tenant_id, []).extend(r.model_copy(deep=True) for r in logs)

    async def write_metric_points(
        self, tenant_id: str, points: Sequence[MetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        self._check()
        if self._seen(tenant_id, "metric_points", dedup_token):
            return
        self._points.setdefault(tenant_id, []).extend(p.model_copy() for p in points)

    async def write_k8s_metric_points(
        self, tenant_id: str, points: Sequence[K8sMetricPoint], *, dedup_token: str | None = None,
    ) -> None:
        self._check()
        if self._seen(tenant_id, "k8s_metric_points", dedup_token):
            return
        self._k8s_points.setdefault(tenant_id, []).extend(p.model_copy(deep=True) for p in points)

    async def write_k8s_events(
        self, tenant_id: str, events: Sequence[K8sEvent], *, dedup_token: str | None = None,
    ) -> None:
        self._check()
        if self._seen(tenant_id, "k8s_events", dedup_token):
            return
        self._k8s_events.setdefault(tenant_id, []).extend(e.model_copy(deep=True) for e in events)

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
        lookup: bool = False,  # no lookup limit: nothing here outlives its caller
        now: datetime | None = None,
    ) -> dict[OperationKey, SliSeries]:
        self._check()
        check_keys(keys)
        now = self._present(now)
        plan = plan_series(start, end, step, now=now, resolution=resolution, from_range_start=from_range_start)
        return self._series(
            tenant_id, keys, plan, now, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            all_spans=all_spans,
        )

    def _entry_rule(self, tenant_id: str, keys: Sequence[OperationKey], now: datetime) -> EntryRule:
        """The keys that count only their entry spans: those with a deciding span (series.py)."""
        cutoff = entry_cutoff(now, self._horizon)
        return EntryRule.decided(keys, (
            (span.service_name, span.operation_name) for span in self._spans.get(tenant_id, [])
            if to_utc(span.end_time) >= cutoff and is_deciding_span(span.span_kind)
        ), now, cutoff)

    def _cells(
        self, tenant_id: str, services: set[str], plan: SeriesPlan, *, with_histograms: bool,
        by_retention: bool = False,
    ) -> dict[CellKey, SliCell]:
        """The series' cells of some services' operations, from where reads at its resolution start counting on
        (``_held_from``), or with ``by_retention`` from where retention alone cuts them."""
        held = (
            first_counted(plan.resolution, horizon=self._horizon) if by_retention else self._held_from(plan.resolution)
        )
        cells: dict[CellKey, SliCell] = {}
        for span in self._spans.get(tenant_id, []):
            if span.service_name not in services:
                continue
            bucket = plan.bucket_of(span.end_time)
            if bucket is None or (held is not None and floor_to(span.end_time, plan.resolution) < held):
                continue
            cell = cells.setdefault((span.service_name, span.operation_name, bucket), SliCell())
            cell.add(
                span.sample_weight, span.sample_weight if span.is_error else 0.0,
                histogram.bucket_index(span.duration_ms) if with_histograms else None,
                entry=is_entry_span(span.span_kind, span.parent_span_id),
            )
        return cells

    def _series(
        self, tenant_id: str, keys: Sequence[OperationKey], plan: SeriesPlan, now: datetime, *,
        with_p50: bool = False, with_latency: bool = False, with_p99: bool = True, all_spans: bool = False,
        by_retention: bool = False,
    ) -> dict[OperationKey, SliSeries]:
        cells = self._cells(
            tenant_id, {k.service_name for k in keys}, plan, with_histograms=with_p50 or with_latency or with_p99,
            by_retention=by_retention,
        )
        return assemble_series(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            rule=ALL_SPANS if all_spans else self._entry_rule(tenant_id, keys, now),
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
        self._check()
        now = self._present(now)
        plan = plan_breakdown(
            start, end, step, now=now, resolution=resolution, max_operations=max_operations,
            from_range_start=from_range_start,
        )
        return assemble_breakdown(
            plan, key, self._cells(tenant_id, {key.service_name}, plan, with_histograms=True),
            rule=ALL_SPANS if all_spans else self._entry_rule(tenant_id, [key], now),
            rank=rank, max_operations=max_operations,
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
        self._check()
        check_keys(keys)
        now = self._present(now)
        plan = plan_window(start, end, now=now, horizon=self._horizon, store_start=self._started_at)
        services = {k.service_name for k in keys}
        cells: dict[tuple[str, str], SliCell] = {}
        for span in self._spans.get(tenant_id, []):
            if span.service_name not in services or not plan.contains(span.end_time):
                continue
            cell = cells.setdefault((span.service_name, span.operation_name), SliCell())
            cell.add(
                span.sample_weight, span.sample_weight if span.is_error else 0.0, histogram.bucket_index(span.duration_ms),
                entry=is_entry_span(span.span_kind, span.parent_span_id),
            )
        return assemble_window(
            plan, keys, cells, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            rule=ALL_SPANS if all_spans else self._entry_rule(tenant_id, keys, now),
        )

    async def sli_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        # Where its last retention pass cut, whatever the time: it holds everything after that.
        self._check()
        return self._horizon

    def _held_from(self, resolution: timedelta) -> datetime | None:
        """Where every read at the resolution but ``sli_inside`` starts counting (``series.first_counted``): the
        first whole bucket after where its last retention pass cut, since one the pass cut through reads as empty,
        whatever it still holds, and no earlier than the bucket the store began in. ``sli_inside`` cuts by
        retention alone."""
        return first_counted(resolution, horizon=self._horizon, store_start=self._started_at)

    async def sli_held_from(self, resolution: timedelta, *, now: datetime | None = None) -> datetime | None:
        self._check()
        check_resolution(resolution)
        return self._held_from(resolution)

    async def span_retention_horizon(self, *, now: datetime | None = None) -> datetime | None:
        # Its series read the same spans, so raw spans start where they do.
        self._check()
        return self._horizon

    async def sli_window_start(self, start: datetime, end: datetime, *, now: datetime | None = None) -> datetime:
        self._check()
        return plan_window(
            start, end, now=self._present(now), horizon=self._horizon, store_start=self._started_at,
        ).start

    async def sli_inside(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, with_latency: bool = False, now: datetime | None = None,
    ) -> dict[OperationKey, list[SliBucket]]:
        self._check()
        check_keys(keys)
        now = self._present(now)
        return join_inside(keys, [
            self._series(tenant_id, keys, plan, now, with_latency=with_latency, by_retention=True)
            for plan in plan_inside(start, end)
        ])

    async def sli_first_request(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        self._check()
        check_keys(keys)
        now = self._present(now)
        start, end = to_utc(start), to_utc(end)
        if self._horizon is not None:
            start = max(start, self._horizon)
        firsts: dict[tuple[str, str], datetime] = {}
        others: dict[tuple[str, str], datetime] = {}
        for span in self._spans.get(tenant_id, []):
            when = to_utc(span.end_time)
            if start <= when < end:
                pair = (span.service_name, span.operation_name)
                part = firsts if is_entry_span(span.span_kind, span.parent_span_id) else others
                part[pair] = min(part.get(pair, when), floor_to(when, MINUTE))
        return first_by_key(keys, firsts, others, self._entry_rule(tenant_id, keys, now).keys)

    async def sli_last_bucket(
        self, tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
        *, now: datetime | None = None,
    ) -> dict[OperationKey, datetime | None]:
        self._check()
        check_keys(keys)
        now = self._present(now)
        plan = plan_series(start, end, step, now=now)
        held = self._held_from(plan.resolution)
        lasts: dict[tuple[str, str], datetime] = {}
        others: dict[tuple[str, str], datetime] = {}
        for span in self._spans.get(tenant_id, []):
            bucket = plan.bucket_of(span.end_time)
            if bucket is None or span.sample_weight <= 0 or (held is not None and floor_to(span.end_time, plan.resolution) < held):
                continue
            pair = (span.service_name, span.operation_name)
            part = lasts if is_entry_span(span.span_kind, span.parent_span_id) else others
            part[pair] = max(part.get(pair, bucket), bucket)
        return last_by_key(keys, lasts, others, self._entry_rule(tenant_id, keys, now).keys)

    async def history_start(self, tenant_id: str, *, now: datetime | None = None) -> datetime | None:
        self._check()
        ends = (to_utc(s.end_time) for s in self._spans.get(tenant_id, []))
        return min((end for end in ends if self._horizon is None or end >= self._horizon), default=None)

    async def get_trace(self, tenant_id: str, trace_id: str) -> list[SpanRecord]:
        self._check()
        seen: set[str] = set()
        spans = []
        for span in sorted(
            (s for s in self._spans.get(tenant_id, []) if s.trace_id == trace_id),
            key=lambda s: s.start_time,
        ):
            if span.span_id in seen:  # a duplicate from a retried batch
                continue
            seen.add(span.span_id)
            spans.append(_as_returned(span))
        return spans

    async def find_traces(self, tenant_id: str, query: TraceQuery) -> list[TraceSummary]:
        self._check()
        check_limit(query.limit, MAX_TRACES)
        start, end = lookup_window(query.start, query.end, now=self._now())
        traces: dict[str, list[SpanRecord]] = {}
        for span in self._spans.get(tenant_id, []):
            if start <= to_utc(span.end_time) < end:
                traces.setdefault(span.trace_id, []).append(span)
        summaries = []
        for trace_id, spans in traces.items():
            if query.service_name and all(s.service_name != query.service_name for s in spans):
                continue
            summary = summarize_trace(trace_id, spans)
            if query.errors_only and not summary.has_error:
                continue
            if query.min_duration_ms is not None and summary.duration_ms < query.min_duration_ms:
                continue
            summaries.append(summary)
        summaries.sort(key=lambda t: (t.start_time, t.trace_id), reverse=True)
        return summaries[: query.limit]

    def _span_window(self, query: SpanQuery, now: datetime | None) -> tuple[datetime, datetime] | None:
        """A raw-span lookup's [start, end) as of the caller's now, from where retention last cut on;
        None when nothing of it is held."""
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        if self._horizon is not None:
            start = max(start, self._horizon)
        return (start, end) if start < end else None

    def _spans_matching(
        self, tenant_id: str, query: SpanQuery, start: datetime, end: datetime,
    ) -> Iterator[SpanRecord]:
        """Every stored span a raw-span lookup chooses from, a retried batch's duplicate too."""
        for span in self._spans.get(tenant_id, []):
            if not start <= to_utc(span.end_time) < end:
                continue
            if query.service_name and span.service_name != query.service_name:
                continue
            if query.operation_name is not None and span.operation_name != query.operation_name:
                continue
            if query.entry_only and not is_entry_span(span.span_kind, span.parent_span_id):
                continue
            if query.errors_only and not span.is_error:
                continue
            if query.min_duration_ms is not None and span.duration_ms < query.min_duration_ms:
                continue
            if query.over_bucket is not None and histogram.bucket_index(span.duration_ms) <= query.over_bucket:
                continue
            if query.weighted_only and span.sample_weight <= 0:
                continue
            yield span

    async def find_spans(
        self, tenant_id: str, query: SpanQuery, *, now: datetime | None = None, budget: float | None = None,
    ) -> list[SpanRecord]:
        # In memory a lookup takes no time worth a budget.
        self._check()
        check_limit(query.limit, MAX_SPANS)
        window = self._span_window(query, now)
        if window is None:
            return []
        found: dict[tuple[str, str], SpanRecord] = {}
        for span in self._spans_matching(tenant_id, query, *window):
            found.setdefault((span.trace_id, span.span_id), span)  # once, if a batch was retried

        def newest(span: SpanRecord) -> tuple:
            return (to_utc(span.end_time), span.trace_id, span.span_id)

        def slowest(span: SpanRecord) -> tuple:
            return (span.duration_ms, *newest(span))

        ranked = sorted(found.values(), key=slowest if query.order == SpanOrder.SLOWEST else newest, reverse=True)
        return [_as_returned(span) for span in ranked[: query.limit]]

    async def count_spans(
        self, tenant_id: str, query: SpanQuery, *, by: SpanGroupBy | None = None, cap: int = MAX_SPAN_COUNT,
        now: datetime | None = None,
    ) -> SpanCount:
        self._check()
        check_limit(cap, MAX_SPAN_COUNT)
        window = self._span_window(query, now)
        matching = self._spans_matching(tenant_id, query, *window) if window else iter(())
        rows = []
        for span in islice(matching, cap):  # every row, as the rollups count them: a duplicate too
            http, grpc = status_codes(span.attributes) if by is not None else (None, None)
            rows.append((http, grpc, 1, span.sample_weight, span.sample_weight))
        return span_count(rows, cap=cap, by=by)

    async def search_logs(self, tenant_id: str, query: LogQuery) -> list[LogRecord]:
        self._check()
        check_limit(query.limit, MAX_LOGS)
        start, end = lookup_window(query.start, query.end, now=self._now())
        text = query.text.lower() if query.text else None
        matches = [
            record for record in self._logs.get(tenant_id, [])
            if start <= to_utc(record.timestamp) < end
            and (query.service_name is None or record.service_name == query.service_name)
            and (query.trace_id is None or record.trace_id == query.trace_id)
            and (
                query.min_severity_number is None
                or record.severity_number >= query.min_severity_number
            )
            and (text is None or text in record.body.lower())
        ]
        matches.sort(key=lambda r: r.timestamp, reverse=True)
        return [
            r.model_copy(update={"attributes": read_back_all(r.attributes)})
            for r in matches[: query.limit]
        ]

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
        self._check()
        plan = plan_series(start, end, step, now=self._present(now))
        values: dict[datetime, list[float]] = {}
        for point in self._points.get(tenant_id, []):
            if (
                point.service_name != service_name
                or point.metric_name != metric_name
                or (operation_name is not None and point.operation_name != operation_name)
            ):
                continue
            bucket = plan.bucket_of(point.timestamp)
            if bucket is not None:
                values.setdefault(bucket, []).append(point.value)
        if operation_name in (None, ""):  # a service's k8s points are its operation ""
            for k8s_point in self._service_k8s_points(tenant_id, service_name):
                bucket = plan.bucket_of(k8s_point.timestamp)
                if k8s_point.metric_name == metric_name and bucket is not None:
                    values.setdefault(bucket, []).append(k8s_point.value)
        return [
            MetricBucket(start=b, count=len(v), sum=sum(v), min=min(v), max=max(v))
            for b, v in sorted(values.items())
        ]

    def _service_k8s_points(self, tenant_id: str, service_name: str | None) -> list[K8sMetricPoint]:
        """A service's k8s points (every service's with None): those whose resource named one."""
        return [
            p for p in self._k8s_points.get(tenant_id, [])
            if p.service_name and (service_name is None or p.service_name == service_name)
        ]

    async def k8s_metric_values(
        self, tenant_id: str, query: K8sMetricQuery, *, now: datetime | None = None,
    ) -> K8sMetricValues:
        self._check()
        check_k8s_metric_query(query)
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        if self._horizon is not None:  # where its last retention pass cut raw telemetry
            start = max(start, self._horizon)
        names = set(query.metric_names or ())
        series: dict[tuple[str, ...], list[K8sMetricPoint]] = {}
        for point in self._k8s_points.get(tenant_id, []):
            if (
                not start <= to_utc(point.timestamp) < end
                or (query.namespace is not None and point.namespace != query.namespace)
                or (query.object_kind is not None and point.object_kind != query.object_kind)
                or (query.workload_kind is not None and (point.workload_kind, point.workload_name)
                    != (query.workload_kind, query.workload_name))
                or (names and point.metric_name not in names)
            ):
                continue
            key = (
                point.cluster, point.namespace, point.object_kind, point.object_name, point.pod, point.metric_name,
                attributes_text(point.attributes),
            )
            series.setdefault(key, []).append(point)
        keys = sorted(series)  # str order is code point order, which is UTF-8's byte order
        return K8sMetricValues(
            values=[_k8s_value(key, series[key]) for key in keys[: query.limit]], capped=len(keys) > query.limit,
        )

    async def k8s_events(
        self, tenant_id: str, query: K8sEventQuery, *, now: datetime | None = None,
    ) -> list[K8sEvent]:
        self._check()
        check_k8s_event_query(query)
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        reasons = set(query.reasons or ())
        return _newest_events(
            (
                event for event in self._k8s_events.get(tenant_id, [])
                if start <= to_utc(event.seen_at) < end
                and (query.namespace is None or event.namespace == query.namespace)
                and (query.object_kind is None or event.object_kind == query.object_kind)
                and (query.object_name is None or event.object_name == query.object_name)
                and (not reasons or event.reason in reasons)
                and (not query.warnings_only or event.type == "Warning")
            ),
        )[: query.limit]

    async def service_workloads(
        self, tenant_id: str, since: datetime, *, now: datetime | None = None,
    ) -> list[ServiceWorkload]:
        self._check()
        since = lookup_since(since, now=self._present(now))
        if self._horizon is not None:  # where its last retention pass cut raw telemetry
            since = max(since, self._horizon)
        return assemble_workloads(
            (span.service_name, span.resource_attributes, to_utc(span.end_time))
            for span in self._spans.get(tenant_id, []) if to_utc(span.end_time) >= since
        )

    def _k8s_points_in(self, tenant_id: str, start: datetime, end: datetime) -> list[K8sMetricPoint]:
        return [p for p in self._k8s_points.get(tenant_id, []) if start <= to_utc(p.timestamp) < end]

    def _raw_start(self, start: datetime) -> datetime:
        """Where a read of raw points starts: no earlier than where its last retention pass cut."""
        return max(start, self._horizon) if self._horizon is not None else start

    @staticmethod
    def _owners(points: list[K8sMetricPoint], cluster: str | None, namespace: str | None) -> Owners:
        """The owners the points in a range say, in a cluster and namespace (None: any), with the clusters whose
        pods' points name a Deployment anywhere in the range."""
        return Owners(
            (
                owner_fact(p) for p in points
                if (cluster is None or p.cluster == cluster) and (namespace is None or p.namespace == namespace)
            ),
            {p.cluster for p in points if names_deployments(p)},
        )

    async def k8s_pod_workloads(
        self, tenant_id: str, query: K8sPodQuery, *, now: datetime | None = None,
    ) -> K8sPodWorkloads:
        self._check()
        check_k8s_pod_query(query)
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        points = self._k8s_points_in(tenant_id, self._raw_start(start), end)
        named = set(query.pods or ())
        pods = pods_seen(
            p for p in points
            if (query.cluster is None or p.cluster == query.cluster)
            and (query.namespace is None or p.namespace == query.namespace) and (not named or p.pod in named)
        )
        return assemble_pods(pods, self._owners(points, query.cluster, query.namespace), query)

    async def k8s_workload_events(
        self, tenant_id: str, query: K8sWorkloadEventQuery, *, now: datetime | None = None,
    ) -> list[K8sWorkloadEvent]:
        self._check()
        check_k8s_workload_event_query(query)
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        points = self._k8s_points_in(tenant_id, self._raw_start(start), end)
        place = (query.cluster, query.namespace)
        events = [
            e for e in self._k8s_events.get(tenant_id, [])
            if start <= to_utc(e.seen_at) < end and (e.cluster, e.namespace) == place
        ]
        prefix = deployment_prefix(query.workload_name) if query.workload_kind == "deployment" else None
        ties = WorkloadTies(
            query, pods_seen(p for p in points if (p.cluster, p.namespace) == place),
            self._owners(points, *place),
            # The ReplicaSets the namespace's events name, whatever the reasons asked for.
            {
                e.object_name for e in events
                if prefix is not None and e.object_kind == "replicaset" and e.object_name.startswith(prefix)
            },
        )
        kinds = {"pod", "replicaset", query.workload_kind}
        names, reasons = set(ties.names), set(query.reasons or ())
        return assemble_workload_events(
            _newest_events(
                e for e in events
                if e.object_kind in kinds
                and (e.object_name in names or (
                    ties.prefix is not None and e.object_kind in ("pod", "replicaset")
                    and e.object_name.startswith(ties.prefix)
                ) or (e.object_kind == "pod" and any(e.object_name.startswith(b) for b in ties.pod_bases)))
                and (not reasons or e.reason in reasons) and (not query.warnings_only or e.type == "Warning")
            ),
            ties, query.limit,
        )

    async def k8s_metric_series(
        self, tenant_id: str, query: K8sSeriesQuery, *, now: datetime | None = None,
    ) -> K8sMetricSeries:
        self._check()
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        check_k8s_series_query(query, start, end)
        held_from = first_counted(query.step, horizon=self._horizon, store_start=self._started_at)
        start = max(start, held_from) if held_from is not None else start
        if start >= end:
            return K8sMetricSeries(series=[], capped=False, held_from=held_from)
        points = self._k8s_points_in(tenant_id, start, end)
        names = set(query.metric_names or ())
        newest: dict[tuple[str, ...], tuple] = {}
        for p in points:
            if (
                (query.cluster is None or p.cluster == query.cluster)
                and (query.namespace is None or p.namespace == query.namespace)
                and (query.object_kind is None or p.object_kind == query.object_kind)
                and (query.object_name is None or p.object_name == query.object_name)
                and (not names or p.metric_name in names)
            ):
                key = (
                    p.cluster, p.namespace, p.object_kind, p.object_name, p.pod, p.metric_name,
                    attributes_text(p.attributes),
                )
                rank = (to_utc(p.timestamp), p.value, p.workload_kind, p.workload_name)
                newest[key] = max(newest.get(key, rank), rank)
        chosen, capped = choose_series(
            (SeriesSeen(*key, rank[2], rank[3]) for key, rank in newest.items()),
            self._owners(points, query.cluster, query.namespace), query,
        )
        keys = {c.seen.key for c in chosen}
        cells: dict[tuple[str, ...], dict[datetime, list[tuple[datetime, float]]]] = {}
        for p in points:
            key = (
                p.cluster, p.namespace, p.object_kind, p.object_name, p.pod, p.metric_name,
                attributes_text(p.attributes),
            )
            if key in keys:
                at = floor_to(p.timestamp, query.step)
                cells.setdefault(key, {}).setdefault(at, []).append((to_utc(p.timestamp), p.value))
        buckets = {
            key: [
                K8sBucket(
                    at=at, count=len(values), sum=sum(v for _, v in values), min=min(v for _, v in values),
                    max=max(v for _, v in values), last=max(values)[1],
                )
                for at, values in by_bucket.items()
            ]
            for key, by_bucket in cells.items()
        }
        return assemble_k8s_series(chosen, buckets, capped=capped, held_from=held_from)

    async def service_clusters(
        self, tenant_id: str, query: ServiceClusterQuery, *, now: datetime | None = None,
    ) -> list[ServiceCluster]:
        self._check()
        check_service_cluster_query(query)
        start, end = lookup_window(query.start, query.end, now=self._present(now))
        start = self._raw_start(start)
        services = set(query.services)
        places = span_places(
            (s.service_name, s.resource_attributes, to_utc(s.end_time))
            for s in self._spans.get(tenant_id, [])
            if s.service_name in services and start <= to_utc(s.end_time) < end
        )
        namespaces = {p.namespace for p in places}
        uids = {CLUSTER_UID_KEY: {p.cluster_uid for p in places} - {""}, POD_UID_KEY: {p.pod_uid for p in places} - {""}}
        newest: dict[str, dict[str, tuple[datetime, str]]] = {CLUSTER_UID_KEY: {}, POD_UID_KEY: {}}
        for p in self._k8s_points_in(tenant_id, start, end):
            if p.namespace not in namespaces:
                continue
            for key, wanted in uids.items():
                uid = p.resource_attributes.get(key, "")
                if uid in wanted:
                    rank = (to_utc(p.timestamp), p.cluster)
                    newest[key][uid] = max(newest[key].get(uid, rank), rank)
        return assemble_clusters(
            places, *({uid: rank[1] for uid, rank in newest[key].items()} for key in (CLUSTER_UID_KEY, POD_UID_KEY)),
        )

    async def operation_activity(
        self, tenant_id: str, since: datetime, prefixes: Sequence[str] = DERIVE_PREFIXES,
    ) -> dict[OperationKey, OperationActivity]:
        self._check()
        since = floor_to(to_utc(since), MINUTE)
        latest: dict[OperationKey, dict[str, tuple[datetime, object]]] = {}
        activity: dict[OperationKey, OperationActivity] = {}
        for span in self._spans.get(tenant_id, []):
            when = to_utc(span.end_time)
            if when < since:
                continue
            key = OperationKey(span.service_name, span.operation_name)
            entry = activity.get(key)
            if entry is None:
                entry = activity[key] = OperationActivity(last_seen=when, span_count=0.0)
            entry.last_seen = max(entry.last_seen, when)
            entry.span_count += span.sample_weight
            values = latest.setdefault(key, {})
            candidates = [(k, v) for k, v in span.attributes.items() if k.startswith(tuple(prefixes))]
            candidates += [
                (k, span.resource_attributes[k])
                for k in DERIVE_RESOURCE_KEYS if k in span.resource_attributes
            ]
            for attr, value in candidates:
                if attr not in values or values[attr][0] <= when:
                    values[attr] = (when, value)
        for key, values in latest.items():
            for attr, (_, value) in values.items():
                converted = read_back(value)
                if converted is not None:
                    activity[key].latest[attr] = converted
        return activity

    async def latest_metric_values(
        self, tenant_id: str, since: datetime,
    ) -> dict[OperationKey, dict[str, float]]:
        self._check()
        since = to_utc(since)
        newest: dict[OperationKey, dict[str, tuple[datetime, float]]] = {}
        points = [
            *((OperationKey(p.service_name, p.operation_name), p) for p in self._points.get(tenant_id, [])),
            *((OperationKey(p.service_name, ""), p) for p in self._service_k8s_points(tenant_id, None)),
        ]
        for key, point in points:
            when = to_utc(point.timestamp)
            if when < since:
                continue
            values = newest.setdefault(key, {})
            if point.metric_name not in values or values[point.metric_name][0] <= when:
                values[point.metric_name] = (when, float(point.value))
        return {key: {name: value for name, (_, value) in values.items()} for key, values in newest.items()}

    # -- ops -----------------------------------------------------------------------

    async def service_edges(self, tenant_id: str, start: datetime, end: datetime) -> list[ServiceEdge]:
        self._check()
        start, end = edge_window(start, end)
        spans = self._spans.get(tenant_id, [])
        children = {
            (span.trace_id, span.parent_span_id): span
            for span in spans
            if span.span_kind in SERVER_KINDS and span.parent_span_id
            and start - CHILD_SLACK <= span.end_time < end
        }
        cells: EdgeCells = {}
        for span in spans:
            if span.span_kind not in CLIENT_KINDS or not start <= span.end_time < end:
                continue
            child = children.get((span.trace_id, span.span_id))
            add_call(
                cells, span.service_name, child.service_name if child else None, span.attributes,
                weight=span.sample_weight, failed=span.is_error or bool(child and child.is_error),
                duration_ms=span.duration_ms,
            )
        return assemble_edges(cells)

    async def apply_retention(self, retention: RetentionSettings) -> None:
        self._check()
        now = to_utc(self._now())
        raw_cutoff = kept_from(retention.raw_days, now)  # None: kept forever
        if raw_cutoff is not None:
            self._horizon = max(self._horizon or raw_cutoff, raw_cutoff)
            for tenant_id, spans in self._spans.items():
                self._spans[tenant_id] = [s for s in spans if to_utc(s.end_time) >= raw_cutoff]
            for tenant_id, points in self._points.items():
                self._points[tenant_id] = [p for p in points if to_utc(p.timestamp) >= raw_cutoff]
            for tenant_id, k8s_points in self._k8s_points.items():
                self._k8s_points[tenant_id] = [p for p in k8s_points if to_utc(p.timestamp) >= raw_cutoff]
        log_cutoff = kept_from(retention.log_days, now)
        if log_cutoff is not None:
            for tenant_id, logs in self._logs.items():
                self._logs[tenant_id] = [r for r in logs if to_utc(r.timestamp) >= log_cutoff]
            for tenant_id, events in self._k8s_events.items():
                self._k8s_events[tenant_id] = [e for e in events if to_utc(e.seen_at) >= log_cutoff]

    async def delete_tenant(self, tenant_id: str) -> None:
        self._check()
        self._spans.pop(tenant_id, None)
        self._logs.pop(tenant_id, None)
        self._points.pop(tenant_id, None)
        self._k8s_points.pop(tenant_id, None)
        self._k8s_events.pop(tenant_id, None)
        self._tokens = {t for t in self._tokens if t[0] != tenant_id}


def _as_returned(span: SpanRecord) -> SpanRecord:
    """A span as stores return it: attribute values per the read-back rule."""
    return span.model_copy(update={"attributes": read_back_all(span.attributes)}, deep=True)


def _k8s_value(key: tuple[str, ...], points: list[K8sMetricPoint]) -> K8sMetricValue:
    """One series' points as k8s_metric_values returns them: first the lowest of the oldest, last the highest
    of the newest, and the last one's context."""
    cluster, namespace, object_kind, object_name, pod, metric_name, attributes = key
    first = min(points, key=lambda p: (to_utc(p.timestamp), p.value))
    last = max(points, key=lambda p: (to_utc(p.timestamp), p.value))
    return K8sMetricValue(
        cluster=cluster, namespace=namespace, object_kind=object_kind, object_name=object_name, pod=pod,
        metric_name=metric_name, attributes=json.loads(attributes), node=last.node,
        workload_kind=last.workload_kind, workload_name=last.workload_name,
        resource_attributes=dict(last.resource_attributes), count=len(points), first_value=first.value,
        last_value=last.value, min=min(p.value for p in points), max=max(p.value for p in points),
        sum=sum(p.value for p in points),
        first_at=to_utc(first.timestamp), last_at=to_utc(last.timestamp),
    )


def _newest_events(observations: Iterable[K8sEvent]) -> list[K8sEvent]:
    """Each event (cluster, uid) among ``observations`` once, as k8s_events reads it: its newest observation
    (_event_rank), ``first_seen`` the earliest among them; newest first, then by uid and cluster descending."""
    newest: dict[tuple[str, str], K8sEvent] = {}
    first: dict[tuple[str, str], datetime] = {}  # the earliest first time among each event's observations
    for event in observations:
        key = (event.cluster, event.uid)
        held = newest.get(key)
        if held is None or _event_rank(event) > _event_rank(held):
            newest[key] = event
        first[key] = min(first.get(key, to_utc(event.first_seen)), to_utc(event.first_seen))
    found = sorted(newest.values(), key=lambda e: (to_utc(e.seen_at), e.uid, e.cluster), reverse=True)
    return [
        e.model_copy(update={"seen_at": to_utc(e.seen_at), "first_seen": first[(e.cluster, e.uid)]}, deep=True)
        for e in found
    ]


def _event_rank(event: K8sEvent) -> tuple:
    """Which of an event's observations k8s_events returns: the newest, the higher count, then the higher type,
    reason, namespace, object kind, object name and detail codes joined by "," (str order is code point order,
    UTF-8's byte order), as the other stores order them."""
    return (
        to_utc(event.seen_at), event.count, event.type, event.reason, event.namespace,
        event.object_kind, event.object_name, detail_codes_text(event.detail_codes),
    )
