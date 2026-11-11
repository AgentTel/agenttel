"""Metric series for charts and the dashboard summary, read from the telemetry store.

    latency_p50_ms, latency_p99_ms, error_rate, throughput_rpm
        ──▶ sli_series (computed from spans; real percentiles per bucket)
        ──▶ no spans for that service? its OTLP metric points instead
    any other metric name
        ──▶ metric_series (OTLP metric points and server-computed values)

Before the telemetry store, these read per-span rows from
``metrics_timeseries`` (the "p99" chart plotted raw span durations) and a
``metrics_rollups`` table built without a tenant. Rollups are now the
store's job.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Literal

from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_KEYS_PER_CALL

logger = logging.getLogger(__name__)

# The chart metrics the SLI series answers.
SLI_METRICS = frozenset({"latency_p50_ms", "latency_p99_ms", "error_rate", "throughput_rpm"})
STANDARD_METRICS = SLI_METRICS | {"latency_mean_ms", "request_count"}

# OTLP metric names → standard names, applied when OTLP metrics are ingested.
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


def _sli_value(bucket: SliBucket, metric: str, step: timedelta) -> float | None:
    if metric == "throughput_rpm":
        return bucket.total / (step.total_seconds() / 60.0)
    if bucket.total <= 0:
        return None
    if metric == "error_rate":
        return bucket.errors / bucket.total
    if metric == "latency_p50_ms":
        return bucket.latency_p50_ms
    return bucket.latency_p99_ms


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
    ) -> list[dict]:
        """Points ``{timestamp, value}`` (plus ``bucket_start``/``avg``/``min``/``max``/``count``
        for metric points). An empty or ``all`` operation means the whole service.
        """
        tenant_id = get_tenant_id()
        operation = operation_name if operation_name and operation_name != "all" else None
        step = _step(start, end, resolution)
        now = datetime.now(timezone.utc)  # both reads below plan against one clock

        if metric_name in SLI_METRICS:
            key = OperationKey(service_name, operation)
            series = (await telemetry_store.sli_series(
                tenant_id, [key], start, end, step, with_p50=metric_name == "latency_p50_ms", all_spans=True,  # not an SLI
                now=now,
            ))[key]
            if any(b.total > 0 for b in series.buckets):
                points = []
                for bucket in series.buckets:
                    value = _sli_value(bucket, metric_name, series.step)
                    if value is not None:
                        points.append({"timestamp": bucket.start.isoformat(), "value": value})
                return points

        buckets = await telemetry_store.metric_series(
            tenant_id, service_name, operation, metric_name, start, end, step, now=now,
        )
        return [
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
        ]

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
                tenant_id, keys, start, end, _SUMMARY_STEP, with_p50=True, all_spans=True, now=end,  # not an SLI
            )
            for key, result in series.items():
                stats: dict[str, dict] = {}
                for metric in sorted(SLI_METRICS):
                    values = [
                        v for b in result.buckets if b.total > 0
                        for v in [_sli_value(b, metric, result.step)] if v is not None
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
