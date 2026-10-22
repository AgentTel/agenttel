"""Health score storage repository."""

from __future__ import annotations

from typing import Any


class HealthRepository:
    """Health score CRUD operations."""

    async def save_health_score(
        self,
        db: Any,
        tenant_id: str,
        service_name: str,
        overall_score: float,
        status: str,
        components: str,
        computed_at: str,
    ) -> None:
        """Insert a health score snapshot."""
        await db.execute(
            """INSERT INTO health_scores
                 (service_name, tenant_id, overall_score, status, components, computed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (service_name, tenant_id, overall_score, status, components, computed_at),
        )
        await db.commit()

    async def get_health_snapshots(
        self, db: Any, tenant_id: str, since: str, until: str,
    ) -> list[dict]:
        """Every service's health snapshots in [since, until), oldest first (the report's trend)."""
        async with db.execute(
            """SELECT service_name, overall_score, computed_at
               FROM health_scores
               WHERE tenant_id = ? AND computed_at >= ? AND computed_at < ?
               ORDER BY computed_at ASC""",
            (tenant_id, since, until),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {"service_name": r["service_name"], "overall_score": r["overall_score"], "computed_at": r["computed_at"]}
            for r in rows
        ]

    async def get_health_trend(
        self, db: Any, tenant_id: str, service_name: str, since: str
    ) -> list[dict]:
        """Return health score snapshots for *service_name* since *since*."""
        async with db.execute(
            """SELECT overall_score, status, components, computed_at
               FROM health_scores
               WHERE tenant_id = ? AND service_name = ? AND computed_at >= ?
               ORDER BY computed_at ASC""",
            (tenant_id, service_name, since),
        ) as cur:
            rows = await cur.fetchall()
        return [
            {
                "overall_score": r["overall_score"],
                "status": r["status"],
                "components": r["components"],
                "computed_at": r["computed_at"],
            }
            for r in rows
        ]
