"""Metrics storage and aggregation repository."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


class MetricsRepository:
    """Metrics snapshot, timeseries and rollup operations."""

    # ------------------------------------------------------------------
    # Metrics (current snapshots)
    # ------------------------------------------------------------------

    async def record_metrics(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metrics: dict[str, float],
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for name, value in metrics.items():
            await db.execute(
                """INSERT INTO metrics (service_name, tenant_id, operation_name, metric_name, value, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tenant_id, service_name, operation_name, metric_name) DO UPDATE SET
                     value=excluded.value, updated_at=excluded.updated_at""",
                (service_name, tenant_id, operation_name, name, value, now),
            )
        await db.commit()

    async def get_metrics(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
    ) -> dict[str, float] | None:
        async with db.execute(
            "SELECT metric_name, value FROM metrics WHERE tenant_id = ? AND service_name = ? AND operation_name = ?",
            (tenant_id, service_name, operation_name),
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            return None
        return {r["metric_name"]: r["value"] for r in rows}

    async def get_metrics_batch(
        self,
        db: Any,
        tenant_id: str,
        pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], dict[str, float]]:
        """Fetch metrics for multiple (service_name, operation_name) pairs in one query.

        Returns a dict keyed by (service_name, operation_name) with metric dicts as values.
        Pairs with no metrics are omitted from the result.
        """
        if not pairs:
            return {}

        # Build a single query with OR conditions to avoid N+1
        conditions = []
        params: list[object] = [tenant_id]
        for svc, op in pairs:
            conditions.append("(service_name = ? AND operation_name = ?)")
            params.extend([svc, op])

        where_clause = " OR ".join(conditions)
        sql = (
            f"SELECT service_name, operation_name, metric_name, value "
            f"FROM metrics WHERE tenant_id = ? AND ({where_clause})"
        )

        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()

        result: dict[tuple[str, str], dict[str, float]] = {}
        for r in rows:
            key = (r["service_name"], r["operation_name"])
            if key not in result:
                result[key] = {}
            result[key][r["metric_name"]] = r["value"]
        return result

    async def record_metrics_batch(
        self, db: Any, tenant_id: str, rows: list[tuple[str, str, str, float, str]]
    ) -> int:
        """Bulk-upsert metric snapshots.

        Each row is (service_name, operation_name, metric_name, value, updated_at).
        Uses executemany with a single commit for performance.
        """
        if not rows:
            return 0
        # Inject tenant_id into each row
        tenant_rows = [(r[0], tenant_id, r[1], r[2], r[3], r[4]) for r in rows]
        await db.executemany(
            """INSERT INTO metrics (service_name, tenant_id, operation_name, metric_name, value, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, service_name, operation_name, metric_name) DO UPDATE SET
                 value=excluded.value, updated_at=excluded.updated_at""",
            tenant_rows,
        )
        await db.commit()
        return len(rows)

    # ------------------------------------------------------------------
    # Metrics Timeseries
    # ------------------------------------------------------------------

    async def record_timeseries(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metric_name: str,
        value: float,
        recorded_at: str,
    ) -> None:
        """Insert a single raw data point into metrics_timeseries."""
        await db.execute(
            """INSERT INTO metrics_timeseries
                 (service_name, tenant_id, operation_name, metric_name, value, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (service_name, tenant_id, operation_name, metric_name, value, recorded_at),
        )
        await db.commit()

    async def record_timeseries_batch(
        self, db: Any, tenant_id: str, rows: list[tuple[str, str, str, float, str]]
    ) -> int:
        """Bulk-insert raw data points into metrics_timeseries.

        Each row is (service_name, operation_name, metric_name, value, recorded_at).
        Uses executemany with a single commit for performance.
        """
        if not rows:
            return 0
        # Inject tenant_id into each row
        tenant_rows = [(r[0], tenant_id, r[1], r[2], r[3], r[4]) for r in rows]
        await db.executemany(
            """INSERT INTO metrics_timeseries
                 (service_name, tenant_id, operation_name, metric_name, value, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            tenant_rows,
        )
        await db.commit()
        return len(rows)

    async def query_timeseries_raw(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metric_name: str,
        start: str,
        end: str,
    ) -> list[dict]:
        """Query raw timeseries data points within a time range."""
        async with db.execute(
            """SELECT value, recorded_at FROM metrics_timeseries
               WHERE tenant_id = ? AND service_name = ? AND operation_name = ? AND metric_name = ?
                 AND recorded_at >= ? AND recorded_at <= ?
               ORDER BY recorded_at""",
            (tenant_id, service_name, operation_name, metric_name, start, end),
        ) as cur:
            rows = await cur.fetchall()
        return [{"timestamp": r["recorded_at"], "value": r["value"]} for r in rows]

    async def hourly_timeseries_averages(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metric_name: str,
        start: str,
        positive_only: bool = False,
    ) -> list[float]:
        """The average of each UTC hour's points since ``start``, oldest hour first.

        ``recorded_at`` is ISO-8601 UTC text, so its first 13 characters
        (``YYYY-MM-DDTHH``) name the hour. Reads the raw table, not
        ``metrics_rollups``, because rollups aren't kept per tenant yet.
        ``positive_only`` skips zeros, for metrics that write 0 to mean "no data".
        """
        value_filter = " AND value > 0" if positive_only else ""
        async with db.execute(
            f"""SELECT substr(recorded_at, 1, 13) AS hour, AVG(value) AS value
               FROM metrics_timeseries
               WHERE tenant_id = ? AND service_name = ? AND operation_name = ? AND metric_name = ?
                 AND recorded_at >= ?{value_filter}
               GROUP BY substr(recorded_at, 1, 13)
               ORDER BY hour""",
            (tenant_id, service_name, operation_name, metric_name, start),
        ) as cur:
            rows = await cur.fetchall()
        return [float(r["value"]) for r in rows]

    async def query_timeseries_rollup(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metric_name: str,
        start: str,
        end: str,
        resolution: str,
    ) -> list[dict]:
        """Query pre-aggregated rollup data within a time range."""
        async with db.execute(
            """SELECT bucket_start, min_value, max_value, avg_value, sum_value, count
               FROM metrics_rollups
               WHERE tenant_id = ? AND service_name = ? AND operation_name = ? AND metric_name = ?
                 AND resolution = ? AND bucket_start >= ? AND bucket_start <= ?
               ORDER BY bucket_start""",
            (tenant_id, service_name, operation_name, metric_name, resolution, start, end),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "bucket_start": r["bucket_start"],
                "min": r["min_value"],
                "max": r["max_value"],
                "avg": r["avg_value"],
                "sum": r["sum_value"],
                "count": r["count"],
            }
            for r in rows
        ]

    async def get_unrolled_timeseries(
        self,
        db: Any,
        resolution_seconds: int,
        before: str | None = None,
    ) -> list[dict]:
        """Return raw data points grouped by bucket for rollup computation.

        Groups raw timeseries data into buckets of *resolution_seconds* width.
        If *before* is given, only include data points with recorded_at < before.
        Returns one dict per (service, operation, metric, bucket) with
        min/max/avg/sum/count.

        Note: This is a global operation used for rollup computation, no tenant filter.
        """
        where_clause = ""
        if before:
            where_clause = "WHERE recorded_at < ?"

        # Note: This method uses SQLite-specific SQL and is not called by PostgresStorage,
        # which delegates to pg_timeseries.query_unrolled_timeseries_pg() instead.
        sql = f"""
            SELECT service_name, operation_name, metric_name,
                   REPLACE(
                     datetime(
                       (CAST(strftime('%s', recorded_at) AS INTEGER) / ?) * ?,
                       'unixepoch'
                     ),
                     ' ', 'T'
                   ) AS bucket_start,
                   MIN(value) AS min_value,
                   MAX(value) AS max_value,
                   AVG(value) AS avg_value,
                   SUM(value) AS sum_value,
                   COUNT(*) AS cnt
            FROM metrics_timeseries
            {where_clause}
            GROUP BY service_name, operation_name, metric_name, bucket_start
            ORDER BY bucket_start
        """
        # Resolution appears twice in the SELECT expression
        params_final: list[object] = [resolution_seconds, resolution_seconds]
        if before:
            params_final.append(before)

        async with db.execute(sql, params_final) as cur:
            rows = await cur.fetchall()
        return [
            {
                "service_name": r["service_name"],
                "operation_name": r["operation_name"],
                "metric_name": r["metric_name"],
                "bucket_start": r["bucket_start"],
                "min_value": r["min_value"],
                "max_value": r["max_value"],
                "avg_value": r["avg_value"],
                "sum_value": r["sum_value"],
                "count": r["cnt"],
            }
            for r in rows
        ]

    async def upsert_rollup(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        metric_name: str,
        resolution: str,
        bucket_start: str,
        min_value: float,
        max_value: float,
        avg_value: float,
        sum_value: float,
        count: int,
    ) -> None:
        """Insert or replace a rollup bucket."""
        await db.execute(
            """INSERT INTO metrics_rollups
                 (service_name, tenant_id, operation_name, metric_name, resolution,
                  bucket_start, min_value, max_value, avg_value, sum_value, count)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, service_name, operation_name, metric_name, resolution, bucket_start)
               DO UPDATE SET
                 min_value=excluded.min_value, max_value=excluded.max_value,
                 avg_value=excluded.avg_value, sum_value=excluded.sum_value,
                 count=excluded.count""",
            (
                service_name, tenant_id, operation_name, metric_name, resolution,
                bucket_start, min_value, max_value, avg_value, sum_value, count,
            ),
        )

    async def delete_old_timeseries(
        self, db: Any, before: str
    ) -> int:
        """Delete raw timeseries data points older than *before*.
        Returns the number of rows deleted.
        Note: Global cleanup — no tenant filter needed."""
        async with db.execute(
            "DELETE FROM metrics_timeseries WHERE recorded_at < ?", (before,)
        ) as cur:
            count = cur.rowcount
        await db.commit()
        return count

    async def delete_old_rollups(
        self, db: Any, before: str
    ) -> int:
        """Delete rollup data older than *before*.
        Returns the number of rows deleted.
        Note: Global cleanup — no tenant filter needed."""
        async with db.execute(
            "DELETE FROM metrics_rollups WHERE bucket_start < ?", (before,)
        ) as cur:
            count = cur.rowcount
        await db.commit()
        return count

    async def get_dashboard_summary(
        self, db: Any, tenant_id: str, service_name: str, since: str
    ) -> list[dict]:
        """Get aggregated metrics for all operations in a service since a timestamp."""
        async with db.execute(
            """SELECT operation_name, metric_name,
                      MIN(value) AS min_value,
                      MAX(value) AS max_value,
                      AVG(value) AS avg_value,
                      SUM(value) AS sum_value,
                      COUNT(*) AS count
               FROM metrics_timeseries
               WHERE tenant_id = ? AND service_name = ? AND recorded_at >= ?
               GROUP BY operation_name, metric_name
               ORDER BY operation_name, metric_name""",
            (tenant_id, service_name, since),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "operation_name": r["operation_name"],
                "metric_name": r["metric_name"],
                "min": r["min_value"],
                "max": r["max_value"],
                "avg": r["avg_value"],
                "sum": r["sum_value"],
                "count": r["count"],
            }
            for r in rows
        ]
