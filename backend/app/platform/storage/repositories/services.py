"""Service and Operation CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime

import aiosqlite

from app.models.service import Dependency, Operation, Service


def _dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _dt_str(val: datetime | None) -> str | None:
    if val is None:
        return None
    return val.isoformat()


# Allowed sort columns -- used to prevent SQL injection
_SORT_COLUMNS = {"name", "tier", "first_seen", "last_seen"}


def _order_clause(
    sort_by: str | None,
    sort_order: str,
    default_sort: str,
) -> str:
    if sort_by and sort_by in _SORT_COLUMNS:
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        return f"ORDER BY {sort_by} {direction}"
    return f"ORDER BY {default_sort}"


class ServiceRepository:
    """Service, Operation and Dependency CRUD operations."""

    async def save_service(self, db: aiosqlite.Connection, service: Service) -> None:
        await db.execute(
            """INSERT INTO services (name, tier, first_seen, last_seen, metadata)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                 tier=excluded.tier, last_seen=excluded.last_seen, metadata=excluded.metadata""",
            (
                service.name,
                service.tier,
                _dt_str(service.first_seen),
                _dt_str(service.last_seen),
                json.dumps(service.metadata),
            ),
        )
        # Upsert dependencies
        for dep in service.dependencies:
            await db.execute(
                """INSERT INTO dependencies (source, target, operation, avg_latency_ms, error_rate)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(source, target) DO UPDATE SET
                     operation=excluded.operation,
                     avg_latency_ms=excluded.avg_latency_ms,
                     error_rate=excluded.error_rate""",
                (dep.source, dep.target, dep.operation, dep.avg_latency_ms, dep.error_rate),
            )
        await db.commit()

    async def get_service(self, db: aiosqlite.Connection, name: str) -> Service | None:
        async with db.execute(
            "SELECT * FROM services WHERE name = ?", (name,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        deps = await self._get_dependencies(db, name)
        return Service(
            name=row["name"],
            tier=row["tier"],
            first_seen=_dt(row["first_seen"]),
            last_seen=_dt(row["last_seen"]),
            metadata=json.loads(row["metadata"]),
            dependencies=deps,
        )

    async def list_services(
        self,
        db: aiosqlite.Connection,
        *,
        tier: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Service]:
        where_parts: list[str] = []
        params: list[object] = []
        if tier:
            where_parts.append("tier = ?")
            params.append(tier)
        if search:
            where_parts.append("name LIKE ?")
            params.append(f"%{search}%")
        where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        order = _order_clause(sort_by, sort_order, "name ASC")
        sql = f"SELECT * FROM services {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        services = []
        for row in rows:
            deps = await self._get_dependencies(db, row["name"])
            services.append(
                Service(
                    name=row["name"],
                    tier=row["tier"],
                    first_seen=_dt(row["first_seen"]),
                    last_seen=_dt(row["last_seen"]),
                    metadata=json.loads(row["metadata"]),
                    dependencies=deps,
                )
            )
        return services

    async def count_services(
        self,
        db: aiosqlite.Connection,
        *,
        tier: str | None = None,
        search: str | None = None,
    ) -> int:
        where_parts: list[str] = []
        params: list[object] = []
        if tier:
            where_parts.append("tier = ?")
            params.append(tier)
        if search:
            where_parts.append("name LIKE ?")
            params.append(f"%{search}%")
        where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        sql = f"SELECT COUNT(*) FROM services {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def _get_dependencies(
        self, db: aiosqlite.Connection, service_name: str
    ) -> list[Dependency]:
        async with db.execute(
            "SELECT * FROM dependencies WHERE source = ?", (service_name,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            Dependency(
                source=r["source"],
                target=r["target"],
                operation=r["operation"],
                avg_latency_ms=r["avg_latency_ms"],
                error_rate=r["error_rate"],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    async def save_operation(
        self, db: aiosqlite.Connection, operation: Operation
    ) -> None:
        await db.execute(
            """INSERT INTO operations
                 (service_name, name, latency_p50_ms, latency_p99_ms,
                  error_rate, throughput_rpm, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(service_name, name) DO UPDATE SET
                 latency_p50_ms=excluded.latency_p50_ms,
                 latency_p99_ms=excluded.latency_p99_ms,
                 error_rate=excluded.error_rate,
                 throughput_rpm=excluded.throughput_rpm,
                 last_seen=excluded.last_seen""",
            (
                operation.service_name,
                operation.name,
                operation.latency_p50_ms,
                operation.latency_p99_ms,
                operation.error_rate,
                operation.throughput_rpm,
                _dt_str(operation.last_seen),
            ),
        )
        await db.commit()

    async def get_operations(
        self, db: aiosqlite.Connection, service_name: str
    ) -> list[Operation]:
        async with db.execute(
            "SELECT * FROM operations WHERE service_name = ?", (service_name,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            Operation(
                name=r["name"],
                service_name=r["service_name"],
                latency_p50_ms=r["latency_p50_ms"],
                latency_p99_ms=r["latency_p99_ms"],
                error_rate=r["error_rate"],
                throughput_rpm=r["throughput_rpm"],
                last_seen=_dt(r["last_seen"]),
            )
            for r in rows
        ]
