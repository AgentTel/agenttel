"""Metrics aggregation pipeline with time-series rollups.

Provides recording, rollup, querying, and cleanup for time-series metrics
stored in SQLite via the shared Storage layer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.data.storage import storage

logger = logging.getLogger(__name__)

# Supported metric names
STANDARD_METRICS = frozenset({
    "error_rate",
    "latency_p50_ms",
    "latency_p99_ms",
    "throughput_rpm",
    "request_count",
})

# Resolution label -> bucket width in seconds
RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "1h": 3600,
    "1d": 86400,
}

Resolution = Literal["1m", "5m", "1h", "1d"]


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
        """Query time-series data.

        If *resolution* is given, return pre-aggregated rollup buckets
        (bucket_start, min, max, avg, count).  Otherwise return raw data
        points (timestamp, value).
        """
        start_iso = start.isoformat()
        end_iso = end.isoformat()

        if resolution:
            return await storage.query_timeseries_rollup(
                service_name, operation_name, metric_name,
                start_iso, end_iso, resolution,
            )
        return await storage.query_timeseries_raw(
            service_name, operation_name, metric_name,
            start_iso, end_iso,
        )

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
