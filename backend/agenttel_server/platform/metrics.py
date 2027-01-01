"""Metric series for charts and the dashboard summary, read from the telemetry store.

    latency_p50_ms, latency_p99_ms, error_rate, throughput_rpm
        ──▶ sli_series (computed from spans; real percentiles per bucket), counting what the key
            served as its SLOs do (series.py): the headline's requests, not the spans inside them
        ──▶ no spans for that service? its OTLP metric points instead
    any other metric name
        ──▶ metric_series (OTLP metric points and server-computed values; a service's k8s and
            container metric points among them, under operation "")

A chart's points come with the plan they were read with (``TimeseriesMeta``): the now, the
first bucket's start, the step and the resolution, and ``source``, spans or metric points.
A drill-down into a span chart sends that plan back, and counts what its buckets counted.

Before the telemetry store, these read per-span rows from
``metrics_timeseries`` (the "p99" chart plotted raw span durations) and a
``metrics_rollups`` table built without a tenant. Rollups are now the
store's job.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal

from agenttel_server.data.storage import storage
from agenttel_server.models.metrics import TimeseriesMeta
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.drill import SETTLE
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_KEYS_PER_CALL
from agenttel_server.platform.telemetry_store.series import plan_series, to_utc

logger = logging.getLogger(__name__)

# The chart metrics the SLI series answers.
SLI_METRICS = frozenset({"latency_p50_ms", "latency_p99_ms", "error_rate", "throughput_rpm"})
STANDARD_METRICS = SLI_METRICS | {"latency_mean_ms", "request_count"}

# OTLP metric names → standard names, applied when OTLP metrics are ingested. A histogram's figures are
# stored under the standard names only from a point of its own interval, its count as a rate
# (api/ingest_metrics.holds_own_interval): a DELTA point, or a cumulative one once its stream has a
# previous point, as the difference from it (platform/telemetry/cumulative.py).
METRIC_ALIASES: dict[str, list[str]] = {
    "latency_p99_ms": ["http.server.request.duration.p99"],
    "latency_p50_ms": ["http.server.request.duration.p50"],
    "throughput_rpm": ["http.server.request.duration.count"],
    "latency_mean_ms": ["http.server.request.duration.mean"],
    "error_rate": [],
}
_RAW_TO_STANDARD: dict[str, str] = {
    alias: standard for standard, aliases in METRIC_ALIASES.items() for alias in aliases
}

# Chart resolutions the API accepts.
RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "1d": 86400,
}
Resolution = Literal["1m", "5m", "15m", "1h", "6h", "1d"]

# Charts get at most about this many points when no resolution is asked for.
_TARGET_POINTS = 360
_SUMMARY_WINDOW = timedelta(hours=1)
_SUMMARY_STEP = timedelta(minutes=5)


def normalize_metric_name(raw_name: str) -> str:
    """Map a raw OTLP metric name to its standard name, or return it as is."""
    return _RAW_TO_STANDARD.get(raw_name, raw_name)


def _step(start: datetime, end: datetime, resolution: str | None) -> timedelta:
    if resolution:
        return timedelta(seconds=RESOLUTION_SECONDS[resolution])
    seconds = max(60, math.ceil((end - start).total_seconds() / _TARGET_POINTS))
    return timedelta(seconds=seconds)


def chart_operation(operation: str | None) -> str | None:
    """The operation a service chart reads: an empty or ``all`` one is the whole service (None), as the page
    asks for its charts. A drill-down into one of them reads the same key (api/services.py)."""
    return operation if operation and operation != "all" else None


def sli_value(bucket: SliBucket, metric: str, step: timedelta) -> float | None:
    """A span chart's value for one bucket ``step`` long: its requests a minute over the whole step (the
    one still filling too), or its error rate, p50 or p99, None without requests. A drill-down's figures
    read their selection with it (platform/service_drill.py), so they are the bar's."""
    if metric == "throughput_rpm":
        return bucket.total / (step.total_seconds() / 60.0)
    if bucket.total <= 0:
        return None
    if metric == "error_rate":
        return bucket.errors / bucket.total
    if metric == "latency_p50_ms":
        return bucket.latency_p50_ms
    return bucket.latency_p99_ms


@dataclass(frozen=True)
class Timeseries:
    """A chart's points, and the plan they were read with."""

    points: list[dict]
    meta: TimeseriesMeta


class MetricsAggregator:
    """Chart series and the dashboard summary, for the caller's tenant."""

    async def query_timeseries(
        self,
        service_name: str,
        operation_name: str,
        metric_name: str,
        start: datetime,
        end: datetime,
        resolution: Resolution | None = None,
    ) -> Timeseries:
        """Points ``{timestamp, value}`` (plus ``bucket_start``/``avg``/``min``/``max``/``count``
        for metric points), and the plan they were read with. An empty or ``all`` operation means
        the whole service.
        """
        tenant_id = get_tenant_id()
        operation = chart_operation(operation_name)
        now = datetime.now(timezone.utc)  # both reads below plan against one clock
        start, end = to_utc(start), to_utc(end)
        if start < now < end:
            # A browser clock ahead of the server's asks for an end still to come: the chart reads, and says
            # it read, up to now, so a drill-down's pin, never past the chart's to, is never past its as_of.
            end = now
        step = _step(start, end, resolution)

        if metric_name in SLI_METRICS:
            key = OperationKey(service_name, operation)
            series = (await telemetry_store.sli_series(
                tenant_id, [key], start, end, step, with_p50=metric_name == "latency_p50_ms", now=now,
            ))[key]
            if any(b.total > 0 for b in series.buckets):
                points = []
                for bucket in series.buckets:
                    value = sli_value(bucket, metric_name, series.step)
                    if value is not None:
                        points.append({"timestamp": bucket.start.isoformat(), "value": value})
                # The store's own plan: its buckets are dense, from the start it aligned.
                return Timeseries(points, TimeseriesMeta(
                    as_of=now, from_=series.buckets[0].start, to=to_utc(end), step_seconds=int(series.step.total_seconds()),
                    resolution_seconds=int(series.resolution.total_seconds()),
                    settle_seconds=int(SETTLE.total_seconds()), source="spans",
                ))

        buckets = await telemetry_store.metric_series(
            tenant_id, service_name, operation, metric_name, start, end, step, now=now,
        )
        # Metric points come back only for buckets that have some, so the plan is the planner's rule for
        # the range (a ClickHouse store keeping raw data under 7 days reads their hours sooner). Nothing
        # drills into them: the source says so.
        plan = plan_series(start, end, step, now=now)
        return Timeseries([
            {
                "timestamp": b.start.isoformat(),
                "value": b.avg,
                "bucket_start": b.start.isoformat(),
                "avg": b.avg,
                "min": b.min,
                "max": b.max,
                "sum": b.sum,
                "count": b.count,
            }
            for b in buckets
        ], TimeseriesMeta(
            as_of=now, from_=plan.start, to=plan.end, step_seconds=int(plan.step.total_seconds()),
            resolution_seconds=int(plan.resolution.total_seconds()),
            settle_seconds=int(SETTLE.total_seconds()), source="metric_points",
        ))

    async def query_dashboard_summary(self, service_name: str) -> dict:
        """Last-hour stats per operation: p50, p99, error rate and throughput.

        Each metric's ``min``/``max``/``avg`` are across 5-minute buckets that
        had traffic; ``count`` is how many such buckets there were.
        """
        tenant_id = get_tenant_id()
        end = datetime.now(timezone.utc)
        start = end - _SUMMARY_WINDOW
        names = sorted(op.name for op in await storage.get_operations(service_name))
        operations: dict[str, dict[str, dict]] = {}
        for i in range(0, len(names), MAX_KEYS_PER_CALL):
            keys = [OperationKey(service_name, name) for name in names[i:i + MAX_KEYS_PER_CALL]]
            series = await telemetry_store.sli_series(
                tenant_id, keys, start, end, _SUMMARY_STEP, with_p50=True, now=end,
            )
            for key, result in series.items():
                stats: dict[str, dict] = {}
                for metric in sorted(SLI_METRICS):
                    values = [
                        v for b in result.buckets if b.total > 0
                        for v in [sli_value(b, metric, result.step)] if v is not None
                    ]
                    if values:
                        stats[metric] = {
                            "min": min(values),
                            "max": max(values),
                            "avg": round(sum(values) / len(values), 4),
                            "sum": sum(values),
                            "count": len(values),
                        }
                if stats:
                    operations[key.operation_name or ""] = stats
        return {"service_name": service_name, "window": "1h", "operations": operations}


# Singleton
metrics_aggregator = MetricsAggregator()
