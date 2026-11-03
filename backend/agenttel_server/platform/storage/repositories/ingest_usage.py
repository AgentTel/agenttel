"""Ingest usage repository — durable per-tenant ingestion counters.

Aggregates are kept per (tenant_id, signal_type, day) with UPSERT
increments so high-volume ingest does not create one row per event.
Redis remains the real-time counter; this table is the durable
record of per-tenant usage, for historical queries.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_VALID_SIGNALS = {"spans", "metrics", "logs"}


class IngestUsageRepository:
    """Persistent storage for per-tenant ingestion counters."""

    async def record_usage(
        self,
        db,
        tenant_id: str,
        signal_type: str,
        count: int,
        *,
        day: str | None = None,
    ) -> None:
        """Upsert-increment the daily counter for a tenant+signal."""
        if count <= 0 or signal_type not in _VALID_SIGNALS:
            return
        now = datetime.now(timezone.utc)
        day = day or now.strftime("%Y-%m-%d")
        await db.execute(
            """INSERT INTO ingest_usage (tenant_id, signal_type, day, count, updated_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (tenant_id, signal_type, day) DO UPDATE SET
                 count = ingest_usage.count + excluded.count,
                 updated_at = excluded.updated_at""",
            (tenant_id, signal_type, day, int(count), now.isoformat()),
        )
        await db.commit()

    async def get_tenant_totals(
        self,
        db,
        tenant_id: str,
        *,
        start_day: str | None = None,
        end_day: str | None = None,
    ) -> dict:
        """Return aggregated totals per signal type across an optional date range."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if start_day:
            where.append("day >= ?")
            params.append(start_day)
        if end_day:
            where.append("day <= ?")
            params.append(end_day)
        sql = f"""
            SELECT signal_type, COALESCE(SUM(count), 0) AS total
            FROM ingest_usage
            WHERE {' AND '.join(where)}
            GROUP BY signal_type
        """
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        totals = {s: 0 for s in _VALID_SIGNALS}
        for r in rows:
            d = dict(r)
            totals[d["signal_type"]] = int(d["total"])
        return totals

    async def get_tenant_monthly(
        self, db, tenant_id: str, month: str,
    ) -> dict:
        """Return aggregated totals per signal for a calendar month (``YYYY-MM``)."""
        start = f"{month}-01"
        end = f"{month}-31"
        return await self.get_tenant_totals(db, tenant_id, start_day=start, end_day=end)

    async def get_tenant_daily(
        self,
        db,
        tenant_id: str,
        *,
        start_day: str | None = None,
        end_day: str | None = None,
    ) -> list[dict]:
        """Return daily breakdown rows for a tenant across an optional date range."""
        where = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if start_day:
            where.append("day >= ?")
            params.append(start_day)
        if end_day:
            where.append("day <= ?")
            params.append(end_day)
        sql = f"""
            SELECT day, signal_type, count
            FROM ingest_usage
            WHERE {' AND '.join(where)}
            ORDER BY day DESC, signal_type ASC
        """
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
