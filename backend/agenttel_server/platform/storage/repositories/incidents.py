"""Incident CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity


def _dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _dt_str(val: datetime | None) -> str | None:
    if val is None:
        return None
    return val.isoformat()


# Allowed sort columns -- used to prevent SQL injection
_SORT_COLUMNS = {
    "id", "title", "severity", "status", "service_name", "detected_at", "resolved_at",
}


def _order_clause(
    sort_by: str | None,
    sort_order: str,
    default_sort: str,
) -> str:
    if sort_by and sort_by in _SORT_COLUMNS:
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        return f"ORDER BY {sort_by} {direction}"
    return f"ORDER BY {default_sort}"


class IncidentRepository:
    """Incident, IncidentEvent and Correlation CRUD operations."""

    async def save_incident(
        self, db: Any, tenant_id: str, incident: Incident
    ) -> None:
        if hasattr(db, 'transaction'):
            async with db.transaction() as tx:
                await self._do_save_incident(tx, tenant_id, incident)
        else:
            await self._do_save_incident(db, tenant_id, incident)
            await db.commit()

    async def _do_save_incident(
        self, db: Any, tenant_id: str, incident: Incident
    ) -> None:
        """Insert/update incident and its timeline events (called within a transaction)."""
        await db.execute(
            """INSERT INTO incidents
                 (id, tenant_id, title, severity, status, service_name, operation_name,
                  detected_at, resolved_at, detected_by, context, slo_impact)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 title=excluded.title, severity=excluded.severity,
                 status=excluded.status, resolved_at=excluded.resolved_at,
                 context=excluded.context, slo_impact=excluded.slo_impact
               WHERE incidents.tenant_id = excluded.tenant_id""",
            (
                incident.id,
                tenant_id,
                incident.title,
                incident.severity.value,
                incident.status,
                incident.service_name,
                incident.operation_name,
                incident.detected_at.isoformat(),
                _dt_str(incident.resolved_at),
                incident.detected_by,
                incident.context.model_dump_json(),
                json.dumps(incident.slo_impact),
            ),
        )
        # Delete existing events to prevent duplicates on re-save
        await db.execute(
            "DELETE FROM incident_events WHERE tenant_id = ? AND incident_id = ?",
            (tenant_id, incident.id),
        )
        # Re-insert all current events
        for evt in incident.timeline:
            await db.execute(
                """INSERT INTO incident_events
                     (incident_id, tenant_id, timestamp, source, event_type, description, data)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    incident.id,
                    tenant_id,
                    evt.timestamp.isoformat(),
                    evt.source,
                    evt.event_type,
                    evt.description,
                    json.dumps(evt.data, default=str),
                ),
            )

    async def get_incident(
        self, db: Any, tenant_id: str, incident_id: str
    ) -> Incident | None:
        async with db.execute(
            "SELECT * FROM incidents WHERE tenant_id = ? AND id = ?", (tenant_id, incident_id)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return await self._row_to_incident(db, tenant_id, row)

    async def list_incidents(
        self,
        db: Any,
        tenant_id: str,
        status: str | None = None,
        *,
        severity: str | None = None,
        service_name: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[Incident]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        if severity:
            where_parts.append("severity = ?")
            params.append(severity)
        if service_name:
            where_parts.append("service_name = ?")
            params.append(service_name)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(sort_by, sort_order, "detected_at DESC")
        sql = f"SELECT * FROM incidents {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()

        # Batch-fetch events to avoid N+1 queries
        incident_ids = [r["id"] for r in rows]
        events_map = await self._batch_get_events(db, tenant_id, incident_ids)

        return [self._row_to_incident_with_events(r, events_map.get(r["id"], [])) for r in rows]

    async def count_incidents(
        self,
        db: Any,
        tenant_id: str,
        *,
        status: str | None = None,
        severity: str | None = None,
        service_name: str | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        if severity:
            where_parts.append("severity = ?")
            params.append(severity)
        if service_name:
            where_parts.append("service_name = ?")
            params.append(service_name)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM incidents {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def _row_to_incident(
        self, db: Any, tenant_id: str, r: Any
    ) -> Incident:
        timeline = await self._get_incident_events(db, tenant_id, r["id"])
        ctx_data = json.loads(r["context"])
        return Incident(
            id=r["id"],
            title=r["title"],
            severity=Severity(r["severity"]),
            status=r["status"],
            service_name=r["service_name"],
            operation_name=r["operation_name"],
            detected_at=datetime.fromisoformat(r["detected_at"]),
            resolved_at=_dt(r["resolved_at"]),
            detected_by=r["detected_by"],
            context=IncidentContext(**ctx_data),
            timeline=timeline,
            slo_impact=json.loads(r["slo_impact"]),
        )

    async def _get_incident_events(
        self, db: Any, tenant_id: str, incident_id: str
    ) -> list[IncidentEvent]:
        async with db.execute(
            "SELECT * FROM incident_events WHERE tenant_id = ? AND incident_id = ? ORDER BY timestamp",
            (tenant_id, incident_id),
        ) as cur:
            rows = await cur.fetchall()
        return [
            IncidentEvent(
                timestamp=datetime.fromisoformat(r["timestamp"]),
                source=r["source"],
                event_type=r["event_type"],
                description=r["description"],
                data=json.loads(r["data"]),
            )
            for r in rows
        ]

    async def _batch_get_events(
        self, db: Any, tenant_id: str, incident_ids: list[str]
    ) -> dict[str, list[IncidentEvent]]:
        """Batch-fetch timeline events for multiple incidents in one query."""
        if not incident_ids:
            return {}
        placeholders = ",".join(["?"] * len(incident_ids))
        sql = f"""SELECT * FROM incident_events
                  WHERE tenant_id = ? AND incident_id IN ({placeholders})
                  ORDER BY timestamp"""
        params: list[object] = [tenant_id] + incident_ids
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()

        from collections import defaultdict
        events_by_id: dict[str, list[IncidentEvent]] = defaultdict(list)
        for r in rows:
            events_by_id[r["incident_id"]].append(
                IncidentEvent(
                    timestamp=datetime.fromisoformat(r["timestamp"]),
                    source=r["source"],
                    event_type=r["event_type"],
                    description=r["description"],
                    data=json.loads(r["data"]),
                )
            )
        return dict(events_by_id)

    def _row_to_incident_with_events(
        self, r: Any, events: list[IncidentEvent]
    ) -> Incident:
        """Build an Incident from a row with pre-loaded events (no extra query)."""
        ctx_data = json.loads(r["context"])
        return Incident(
            id=r["id"],
            title=r["title"],
            severity=Severity(r["severity"]),
            status=r["status"],
            service_name=r["service_name"],
            operation_name=r["operation_name"],
            detected_at=datetime.fromisoformat(r["detected_at"]),
            resolved_at=_dt(r["resolved_at"]),
            detected_by=r["detected_by"],
            context=IncidentContext(**ctx_data),
            timeline=events,
            slo_impact=json.loads(r["slo_impact"]),
        )

    # ------------------------------------------------------------------
    # Incident queries
    # ------------------------------------------------------------------

    async def get_incidents_in_window(
        self, db: Any, tenant_id: str, start: str, end: str,
        *, limit: int = 500,
    ) -> list[Incident]:
        """Return incidents whose detected_at is within [start, end]."""
        async with db.execute(
            """SELECT * FROM incidents
               WHERE tenant_id = ? AND detected_at >= ? AND detected_at <= ?
               ORDER BY detected_at
               LIMIT ?""",
            (tenant_id, start, end, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [await self._row_to_incident(db, tenant_id, r) for r in rows]

    async def get_incidents_for_service(
        self, db: Any, tenant_id: str, service_name: str,
        *, limit: int = 100,
    ) -> list[Incident]:
        """Return all incidents for a given service."""
        async with db.execute(
            "SELECT * FROM incidents WHERE tenant_id = ? AND service_name = ? ORDER BY detected_at DESC LIMIT ?",
            (tenant_id, service_name, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [await self._row_to_incident(db, tenant_id, r) for r in rows]
