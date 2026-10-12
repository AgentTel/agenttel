"""Metrics aggregation pipeline with time-series rollups.

Provides recording, rollup, querying, and cleanup for time-series metrics
stored via the shared Storage layer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Literal

from agenttel_server.data.storage import storage

logger = logging.getLogger(__name__)

# Supported metric names
STANDARD_METRICS = frozenset({
    "error_rate",
    "latency_p50_ms",
    "latency_p99_ms",
    "latency_mean_ms",
    "throughput_rpm",
    "request_count",
})

# OTel / raw metric names → standard names mapping.
# Used at both ingestion time (normalization) and query time (alias resolution).
METRIC_ALIASES: dict[str, list[str]] = {
    "latency_p99_ms": [
        "http.server.request.duration.p99",
        "current_latency_ms",
    ],
    "latency_p50_ms": [
        "http.server.request.duration.p50",
    ],
    "throughput_rpm": [
        "http.server.request.duration.count",
    ],
    "latency_mean_ms": [
        "http.server.request.duration.mean",
    ],
    "error_rate": [],
}

# Reverse map: raw name → standard name (for ingestion normalization)
_RAW_TO_STANDARD: dict[str, str] = {}
for _std, _aliases in METRIC_ALIASES.items():
    for _alias in _aliases:
        _RAW_TO_STANDARD[_alias] = _std


def resolve_metric_names(metric_name: str) -> list[str]:
    """Return list of all metric names to query for a given standard name.

    If the requested metric is a standard name, returns it plus all known
    aliases so queries match both normalized and raw data.
    If the requested metric is a raw name, returns just that name.
    """
    names = [metric_name]
    if metric_name in METRIC_ALIASES:
        names.extend(METRIC_ALIASES[metric_name])
    return names


def normalize_metric_name(raw_name: str) -> str:
    """Map a raw/OTel metric name to its standard name, or return as-is."""
    return _RAW_TO_STANDARD.get(raw_name, raw_name)

# Resolution label -> bucket width in seconds
RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "1d": 86400,
}

Resolution = Literal["1m", "5m", "15m", "1h", "6h", "1d"]


class MetricsAggregator:
    """Records raw metrics, computes rollups, answers time-series queries."""

    # ------------------------------------------------------------------
    # Record
    # ------------------------------------------------------------------

    async def record(
        self,
        service_name: str,
        operation_name: str,
        metric_name: str,
        value: float,
        recorded_at: datetime | None = None,
    ) -> None:
        """Write a data point to both the current-value metrics table and
        the metrics_timeseries table.

        *recorded_at* defaults to ``datetime.now(timezone.utc)``.
        """
        ts = recorded_at or datetime.now(timezone.utc)
        ts_iso = ts.isoformat()

        # Current-value upsert (backward compatible with existing record_metrics)
        await storage.record_metrics(
            service_name, operation_name, {metric_name: value}
        )

        # Append to timeseries
        await storage.record_timeseries(
            service_name, operation_name, metric_name, value, ts_iso
        )

    # ------------------------------------------------------------------
    # Rollup
    # ------------------------------------------------------------------

    async def rollup(self, resolution: Resolution = "1m") -> int:
        """Aggregate raw timeseries data into the rollups table.

        Returns the number of rollup buckets written.
        """
        bucket_seconds = RESOLUTION_SECONDS.get(resolution)
        if bucket_seconds is None:
            raise ValueError(f"Unsupported resolution: {resolution}")

        rows = await storage.get_unrolled_timeseries(bucket_seconds)
        count = 0
        for row in rows:
            await storage.upsert_rollup(
                service_name=row["service_name"],
                operation_name=row["operation_name"],
                metric_name=row["metric_name"],
                resolution=resolution,
                bucket_start=row["bucket_start"],
                min_value=row["min_value"],
                max_value=row["max_value"],
                avg_value=row["avg_value"],
                sum_value=row["sum_value"],
                count=row["count"],
            )
            count += 1
        await storage.commit()
        logger.info("Rollup %s: wrote %d buckets", resolution, count)
        return count

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    async def query_timeseries(
        self,
        service_name: str,
        operation_name: str,
        metric_name: str,
        start: datetime,
        end: datetime,
        resolution: Resolution | None = None,
    ) -> list[dict]:
        """Query time-series data with automatic metric name alias resolution.

        If *resolution* is given, return pre-aggregated rollup buckets
        (bucket_start, min, max, avg, count).  Otherwise return raw data
        points (timestamp, value).

        Tries the requested metric name first, then falls back to known
        aliases (e.g., ``latency_p99_ms`` also searches
        ``http.server.request.duration.p99`` and ``current_latency_ms``).

        Similarly, if no data is found for the given operation, falls back
        to trying just the HTTP method prefix (e.g., ``GET`` from
        ``GET /auth/verify``) and then empty string (service-wide).
        """
        start_iso = start.isoformat()
        end_iso = end.isoformat()

        # Build ordered list of (operation, metric) candidates to try
        metric_names = resolve_metric_names(metric_name)
        op_candidates = [operation_name]
        # If operation looks like "GET /path", also try just "GET"
        if " " in operation_name:
            op_candidates.append(operation_name.split(" ")[0])
        # Also try empty string (service-wide metrics from OTLP ingest)
        if "" not in op_candidates:
            op_candidates.append("")

        # Try rollup first if resolution requested, then fall back to raw
        for op in op_candidates:
            for mn in metric_names:
                if resolution:
                    data = await storage.query_timeseries_rollup(
                        service_name, op, mn,
                        start_iso, end_iso, resolution,
                    )
                    if data:
                        return data
                # Raw data (primary when no resolution, fallback when rollup empty)
                data = await storage.query_timeseries_raw(
                    service_name, op, mn,
                    start_iso, end_iso,
                )
                if data:
                    return data

        return []

    # ------------------------------------------------------------------
    # Dashboard Summary
    # ------------------------------------------------------------------

    async def query_dashboard_summary(self, service_name: str) -> dict:
        """Return last-hour aggregated stats for all operations in a service.

        Grouped by operation -> metric -> {min, max, avg, count}.
        """
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        rows = await storage.get_dashboard_summary(service_name, since)

        # Reshape into {operation: {metric: stats}}
        operations: dict[str, dict[str, dict]] = {}
        for r in rows:
            op = r["operation_name"]
            metric = r["metric_name"]
            if op not in operations:
                operations[op] = {}
            operations[op][metric] = {
                "min": r["min"],
                "max": r["max"],
                "avg": round(r["avg"], 4),
                "sum": r["sum"],
                "count": r["count"],
            }
        return {
            "service_name": service_name,
            "window": "1h",
            "operations": operations,
        }

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def cleanup(self, retention_days: int = 7) -> dict[str, int]:
        """Delete raw timeseries data older than *retention_days*.

        Rollups are kept for 10x longer (or at least 90 days) to support
        long-term dashboards.

        Returns counts of deleted rows.
        """
        cutoff_raw = (
            datetime.now(timezone.utc) - timedelta(days=retention_days)
        ).isoformat()
        rollup_retention = max(retention_days * 10, 90)
        cutoff_rollup = (
            datetime.now(timezone.utc) - timedelta(days=rollup_retention)
        ).isoformat()

        raw_deleted = await storage.delete_old_timeseries(cutoff_raw)
        rollup_deleted = await storage.delete_old_rollups(cutoff_rollup)
        logger.info(
            "Cleanup: deleted %d raw rows (>%dd), %d rollup rows (>%dd)",
            raw_deleted, retention_days, rollup_deleted, rollup_retention,
        )
        return {"raw_deleted": raw_deleted, "rollup_deleted": rollup_deleted}


# Singleton
metrics_aggregator = MetricsAggregator()
