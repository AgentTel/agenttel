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

