"""Service and Operation CRUD repository."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from agenttel_server.models.service import Dependency, Operation, Service, ServiceSightings
from agenttel_server.models.telemetry_store import ServiceEdge
from agenttel_server.platform.telemetry.server_values import with_server_values


def _dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _utc(val: datetime | None) -> datetime | None:
    """A stored time with no offset is UTC."""
    if val is None or val.tzinfo is not None:
        return val
    return val.replace(tzinfo=timezone.utc)


def _dt_str(val: datetime | None) -> str | None:
    if val is None:
        return None
    return val.isoformat()


def _dependency(row: Any) -> Dependency:
    """A ``dependencies`` row: the SDK's declared values and, once traces showed it, measured calls."""
    return Dependency(
        source=row["source"], target=row["target"], operation=row["operation"],
        avg_latency_ms=row["avg_latency_ms"], error_rate=row["error_rate"],
        kind=row["kind"], calls=row["calls"], errors=row["errors"], p50_ms=row["p50_ms"],
        p99_ms=row["p99_ms"], window_seconds=row["window_seconds"], measured_at=_dt(row["measured_at"]),
        declared=row["declared"],
    )


def _by_edge(call: Dependency | ServiceEdge) -> tuple[str, str]:
    """The order ``dependencies`` rows are written in: two transactions locking them in different orders deadlock."""
    return call.source, call.target


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so user input is treated literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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

    async def save_service(self, db: Any, tenant_id: str, service: Service) -> None:
        if hasattr(db, 'transaction'):
            async with db.transaction() as tx:
                await self._do_save_service(tx, tenant_id, service)
        else:
            await self._do_save_service(db, tenant_id, service)
            await db.commit()

    async def _do_save_service(self, db: Any, tenant_id: str, service: Service) -> None:
        """Insert/update service and its dependencies (called within a transaction)."""
        await db.execute(
            """INSERT INTO services (name, tenant_id, tier, first_seen, last_seen, metadata, team, domain)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, name) DO UPDATE SET
                 tier=excluded.tier, last_seen=excluded.last_seen, metadata=excluded.metadata,
                 team=COALESCE(excluded.team, services.team),
                 domain=COALESCE(excluded.domain, services.domain)""",
            (
                service.name,
                tenant_id,
                service.tier,
                _dt_str(service.first_seen),
                _dt_str(service.last_seen),
                json.dumps(service.metadata),
                service.team,
                service.domain,
            ),
        )
        # Upsert dependencies, locking the rows in one order: a service also saves the calls others make
        # to it, so two services saved at once write some of the same rows.
        for dep in sorted(service.dependencies, key=_by_edge):
            await db.execute(
                """INSERT INTO dependencies (source, tenant_id, target, operation, avg_latency_ms, error_rate, declared)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(tenant_id, source, target) DO UPDATE SET
                     operation=excluded.operation,
                     avg_latency_ms=excluded.avg_latency_ms,
                     error_rate=excluded.error_rate,
                     declared=dependencies.declared OR excluded.declared""",
                (dep.source, tenant_id, dep.target, dep.operation, dep.avg_latency_ms, dep.error_rate, dep.declared),
            )

    async def get_service(self, db: Any, tenant_id: str, name: str) -> Service | None:
        async with db.execute(
            "SELECT * FROM services WHERE tenant_id = ? AND name = ?", (tenant_id, name)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        deps = await self._get_dependencies(db, tenant_id, name)
        row_dict = dict(row)
        return Service(
            name=row["name"],
            tier=row["tier"],
            first_seen=_dt(row["first_seen"]),
            last_seen=_dt(row["last_seen"]),
            metadata=json.loads(row["metadata"]),
            dependencies=deps,
            team=row_dict.get("team"),
            domain=row_dict.get("domain"),
            status=row_dict.get("status"),
            status_since=row_dict.get("status_since"),
        )

    async def list_services(
        self,
        db: Any,
        tenant_id: str,
        *,
        tier: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Service]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if tier:
            where_parts.append("tier = ?")
            params.append(tier)
        if search:
            where_parts.append("name LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(search)}%")
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(sort_by, sort_order, "name ASC")
        sql = f"SELECT * FROM services {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        service_names = [row["name"] for row in rows]
        all_deps = await self._get_all_dependencies(db, tenant_id, service_names)
        services = []
        for row in rows:
            row_dict = dict(row)
            services.append(
                Service(
                    name=row["name"],
                    tier=row["tier"],
                    first_seen=_dt(row["first_seen"]),
                    last_seen=_dt(row["last_seen"]),
                    metadata=json.loads(row["metadata"]),
                    dependencies=all_deps.get(row["name"], []),
                    team=row_dict.get("team"),
                    domain=row_dict.get("domain"),
                    status=row_dict.get("status"),
                    status_since=row_dict.get("status_since"),
                )
            )
        return services

    async def count_services(
        self,
        db: Any,
        tenant_id: str,
        *,
        tier: str | None = None,
        search: str | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if tier:
            where_parts.append("tier = ?")
            params.append(tier)
        if search:
            where_parts.append("name LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(search)}%")
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM services {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def record_service_statuses(
        self, db: Any, tenant_id: str, statuses: Mapping[str, str], at: datetime,
    ) -> list[str]:
        """Set each service's status in one statement; only a changed row is written, and
        its status_since becomes ``at``. Concurrent writers can't both move status_since:
        the second sees the status already set and skips the row."""
        if not statuses:
            return []
        names = list(statuses)
        async with db.execute(
            """UPDATE services AS s
               SET status = v.status, status_since = ?::timestamptz
               FROM unnest(?::text[], ?::text[]) AS v(name, status)
               WHERE s.tenant_id = ? AND s.name = v.name AND s.status IS DISTINCT FROM v.status
               RETURNING s.name""",
            (at, names, [statuses[n] for n in names], tenant_id),
        ) as cur:
            rows = await cur.fetchall()
        return sorted(row["name"] for row in rows)

    async def service_sightings(self, db: Any, tenant_id: str) -> ServiceSightings:
        """The earliest first_seen (and its service) and the latest last_seen, in one query.

        Both columns are UTC isoformat text, so min and max order them in time.
        """
        async with db.execute(
            """SELECT (SELECT name FROM services WHERE tenant_id = ? AND first_seen IS NOT NULL
                       ORDER BY first_seen, name LIMIT 1) AS first_service,
                      min(first_seen) AS first_seen, max(last_seen) AS last_seen
               FROM services WHERE tenant_id = ?""",
            (tenant_id, tenant_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return ServiceSightings()
        return ServiceSightings(
            first_service=row["first_service"],
            first_seen=_utc(_dt(row["first_seen"])),
            last_seen=_utc(_dt(row["last_seen"])),
        )

    async def save_measured_dependencies(
        self,
        db: Any,
        tenant_id: str,
        edges: Sequence[ServiceEdge],
        *,
        measured_at: datetime,
        window_seconds: float,
    ) -> None:
        """Upsert each edge's measured calls; the declared columns are left alone."""
        if not edges:
            return
        async with db.transaction() as tx:
            for edge in sorted(edges, key=_by_edge):  # the order save_service locks them in
                await tx.execute(
                    """INSERT INTO dependencies
                         (source, tenant_id, target, kind, calls, errors, p50_ms, p99_ms, window_seconds, measured_at,
                          declared)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, FALSE)
                       ON CONFLICT(tenant_id, source, target) DO UPDATE SET
                         kind=excluded.kind, calls=excluded.calls, errors=excluded.errors,
                         p50_ms=excluded.p50_ms, p99_ms=excluded.p99_ms,
                         window_seconds=excluded.window_seconds, measured_at=excluded.measured_at""",
                    (
                        edge.source, tenant_id, edge.target, edge.kind, edge.calls, edge.errors,
                        edge.latency_p50_ms, edge.latency_p99_ms, window_seconds, measured_at.isoformat(),
                    ),
                )

    async def _get_dependencies(
        self, db: Any, tenant_id: str, service_name: str
    ) -> list[Dependency]:
        async with db.execute(
            "SELECT * FROM dependencies WHERE tenant_id = ? AND (source = ? OR target = ?)",
            (tenant_id, service_name, service_name),
        ) as cur:
            rows = await cur.fetchall()
        return [_dependency(r) for r in rows]

    async def _get_all_dependencies(
        self, db: Any, tenant_id: str, service_names: list[str]
    ) -> dict[str, list[Dependency]]:
        """Batch-fetch dependencies for multiple services in one query."""
        if not service_names:
            return {}
        placeholders = ",".join("?" for _ in service_names)
        async with db.execute(
            f"SELECT * FROM dependencies WHERE tenant_id = ? AND source IN ({placeholders})",
            [tenant_id, *service_names],
        ) as cur:
            rows = await cur.fetchall()
        result: dict[str, list[Dependency]] = {}
        for r in rows:
            result.setdefault(r["source"], []).append(_dependency(r))
        return result

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    async def save_operation(
        self, db: Any, tenant_id: str, operation: Operation
    ) -> None:
        await db.execute(
            """INSERT INTO operations
                 (service_name, tenant_id, name, latency_p50_ms, latency_p99_ms,
                  error_rate, throughput_rpm, last_seen,
                  retryable, idempotent, fallback_available,
                  escalation_level, runbook_url, span_kind)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tenant_id, service_name, name) DO UPDATE SET
                 latency_p50_ms=excluded.latency_p50_ms,
                 latency_p99_ms=excluded.latency_p99_ms,
                 error_rate=excluded.error_rate,
                 throughput_rpm=excluded.throughput_rpm,
                 last_seen=excluded.last_seen,
                 retryable=excluded.retryable,
                 idempotent=excluded.idempotent,
                 fallback_available=excluded.fallback_available,
                 escalation_level=excluded.escalation_level,
                 runbook_url=excluded.runbook_url,
                 -- a save that doesn't know the kind (the derive pass) keeps the one discovery recorded
                 span_kind=CASE WHEN excluded.span_kind = '' THEN operations.span_kind
                                ELSE excluded.span_kind END""",
            (
                operation.service_name,
                tenant_id,
                operation.name,
                operation.latency_p50_ms,
                operation.latency_p99_ms,
                operation.error_rate,
                operation.throughput_rpm,
                _dt_str(operation.last_seen),
                int(operation.retryable),
                int(operation.idempotent),
                int(operation.fallback_available),
                operation.escalation_level,
                operation.runbook_url,
                operation.span_kind,
            ),
        )
        await db.commit()

    async def list_operations(self, db: Any, tenant_id: str) -> list[Operation]:
        """Every operation of the tenant in one query, by service and name.

        The operations table's own columns only: unlike ``get_operations``, the latest
        metric values aren't overlaid, so read this for names, kinds and last_seen.
        """
        async with db.execute(
            "SELECT * FROM operations WHERE tenant_id = ? ORDER BY service_name, name", (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        result = []
        for r in rows:
            rd = dict(r)
            result.append(Operation(
                name=r["name"],
                service_name=r["service_name"],
                latency_p50_ms=r["latency_p50_ms"],
                latency_p99_ms=r["latency_p99_ms"],
                error_rate=r["error_rate"],
                throughput_rpm=r["throughput_rpm"],
                last_seen=_dt(r["last_seen"]),
                retryable=bool(rd.get("retryable", 0)),
                idempotent=bool(rd.get("idempotent", 0)),
                fallback_available=bool(rd.get("fallback_available", 0)),
                escalation_level=rd.get("escalation_level", "standard"),
                runbook_url=rd.get("runbook_url"),
                span_kind=rd.get("span_kind") or "",
            ))
        return result

    async def get_operations(
        self, db: Any, tenant_id: str, service_name: str
    ) -> list[Operation]:
        async with db.execute(
            "SELECT * FROM operations WHERE tenant_id = ? AND service_name = ?", (tenant_id, service_name)
        ) as cur:
            rows = await cur.fetchall()

        # Fetch latest metric values from the metrics table and overlay them
        # onto operations. This closes the sync gap where operations are created
        # with 0.0 defaults but real metric values live in the metrics table.
        metrics_by_op: dict[str, dict[str, float]] = {}
        if rows:
            async with db.execute(
                """SELECT operation_name,
                          MAX(CASE WHEN metric_name = 'latency_p99_ms' THEN value END) AS latency_p99_ms,
                          MAX(CASE WHEN metric_name = 'latency_p50_ms' THEN value END) AS latency_p50_ms,
                          MAX(CASE WHEN metric_name = 'throughput_rpm' THEN value END) AS throughput_rpm,
                          MAX(CASE WHEN metric_name = 'error_rate' THEN value END) AS error_rate,
                          MAX(CASE WHEN metric_name = 'computed_latency_p50_ms' THEN value END)
                            AS computed_latency_p50_ms,
                          MAX(CASE WHEN metric_name = 'computed_latency_p99_ms' THEN value END)
                            AS computed_latency_p99_ms,
                          MAX(CASE WHEN metric_name = 'computed_error_rate' THEN value END)
                            AS computed_error_rate
                   FROM metrics
                   WHERE tenant_id = ? AND service_name = ?
                   GROUP BY operation_name""",
                (tenant_id, service_name),
            ) as mcur:
                mrows = await mcur.fetchall()
            for mr in mrows:
                mrd = dict(mr)
                metrics_by_op[mrd["operation_name"]] = with_server_values({
                    k: v for k, v in mrd.items() if k != "operation_name" and v is not None
                }) or {}

        result = []
        for r in rows:
            rd = dict(r)
            # Start with values from the operations table
            latency_p50 = r["latency_p50_ms"]
            latency_p99 = r["latency_p99_ms"]
            error_rate = r["error_rate"]
            throughput = r["throughput_rpm"]

            # Overlay with metrics table values when available
            op_metrics = metrics_by_op.get(r["name"], {})
            if op_metrics.get("latency_p50_ms") is not None:
                latency_p50 = op_metrics["latency_p50_ms"]
            if op_metrics.get("latency_p99_ms") is not None:
                latency_p99 = op_metrics["latency_p99_ms"]
            if op_metrics.get("error_rate") is not None:
                error_rate = op_metrics["error_rate"]
            if op_metrics.get("throughput_rpm") is not None:
                throughput = op_metrics["throughput_rpm"]

            result.append(
                Operation(
                    name=r["name"],
                    service_name=r["service_name"],
                    latency_p50_ms=latency_p50,
                    latency_p99_ms=latency_p99,
                    error_rate=error_rate,
                    throughput_rpm=throughput,
                    last_seen=_dt(r["last_seen"]),
                    retryable=bool(rd.get("retryable", 0)),
                    idempotent=bool(rd.get("idempotent", 0)),
                    fallback_available=bool(rd.get("fallback_available", 0)),
                    escalation_level=rd.get("escalation_level", "standard"),
                    runbook_url=rd.get("runbook_url"),
                    span_kind=rd.get("span_kind") or "",
                )
            )
        return result
