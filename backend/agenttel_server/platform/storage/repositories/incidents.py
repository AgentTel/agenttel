"""Incident CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity
from agenttel_server.platform.storage.base import UNCHANGED, Unchanged
from agenttel_server.platform.storage.tenant_rows import refuse_another_tenants_row

# Severities lowest first, and the stored severity's place in that order as SQL (-1 for a value outside it).
_SEVERITY_RANK = {Severity.LOW: 0, Severity.MEDIUM: 1, Severity.HIGH: 2, Severity.CRITICAL: 3}
_SEVERITY_RANK_SQL = (
    "(CASE severity WHEN 'low' THEN 0 WHEN 'medium' THEN 1 WHEN 'high' THEN 2 WHEN 'critical' THEN 3 ELSE -1 END)"
)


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
        """Insert/update incident and its timeline events (called within a transaction). An id another
        tenant's incident has raises AnotherTenantsRowError before the timeline is touched."""
        async with db.execute(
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
        ) as cur:
            written = cur.rowcount
        await refuse_another_tenants_row(db, written, "incidents", incident.id, tenant_id)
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

    async def append_incident_event(
        self, db: Any, tenant_id: str, incident_id: str, event: IncidentEvent
    ) -> bool:
        """Add one row to an incident's timeline; return whether it was written.

        ``save_incident`` deletes the incident's rows and writes its whole timeline
        again, so two writers that each saved their own copy would drop each other's
        rows. Writers that share an incident append instead: each call inserts one
        row and leaves every other row as it is.

        The row is written only if this tenant has an incident with this id. The
        INSERT takes the id and tenant from that incident's row, so an unknown id,
        or another tenant's, writes nothing and returns False.

        The append has no other condition: two writers that each check for a row
        and then append can both write it. A row that must appear only once needs
        its own guard.
        """
        async with db.execute(
            """INSERT INTO incident_events
                 (incident_id, tenant_id, timestamp, source, event_type, description, data)
               SELECT i.id, i.tenant_id, ?, ?, ?, ?, ?
               FROM incidents i
               WHERE i.tenant_id = ? AND i.id = ?""",
            (
                event.timestamp.isoformat(),
                event.source,
                event.event_type,
                event.description,
                json.dumps(event.data, default=str),
                tenant_id,
                incident_id,
            ),
        ) as cur:
            written = cur.rowcount > 0
        await db.commit()
        return written

    async def update_incident_state(
        self,
        db: Any,
        tenant_id: str,
        incident_id: str,
        *,
        expected_status: str,
        status: str | None = None,
        severity: Severity | str | None = None,
        resolved_at: datetime | None | Unchanged = UNCHANGED,
        context: IncidentContext | None = None,
        slo_impact: dict[str, float] | None = None,
        raise_severity_only: bool = False,
    ) -> bool:
        """Change an incident's state only if its status is still ``expected_status``.

        A writer reads the incident, decides, then writes. If another writer changed
        the status in between, this writer's decision rests on a status that is gone,
        so nothing is written and the call returns False; the writer can read again
        and decide again. True means the status was still ``expected_status`` and
        the given fields were written, even when they already held those values.

        ``status`` is the new status (None keeps ``expected_status``). ``severity``,
        ``context`` and ``slo_impact`` are kept when None. ``resolved_at`` is kept
        when left out, set by a datetime and cleared by None. The timeline is never
        touched: rows are added with ``append_incident_event``.

        Only the status is compared. Two writers that expect the same status and
        change other fields both succeed, and the last write wins. ``save_incident``
        makes no comparison at all and overwrites what this call wrote.

        ``raise_severity_only`` (with a ``severity``) also writes only while the
        stored severity is lower than ``severity`` (low < medium < high < critical),
        compared in the same UPDATE: a raise decided on a severity read earlier never
        lowers one another writer raised meanwhile. A call that would keep or lower
        the severity writes nothing, none of its other fields either, and returns
        False, as when the status moved; the writer can read again and decide again.
        """
        if raise_severity_only and severity is None:
            raise ValueError("raise_severity_only needs a severity")
        sets = ["status = ?"]
        params: list[object] = [status if status is not None else expected_status]
        if severity is not None:
            sets.append("severity = ?")
            params.append(Severity(severity).value)
        if not isinstance(resolved_at, Unchanged):
            sets.append("resolved_at = ?")
            params.append(_dt_str(resolved_at))
        if context is not None:
            sets.append("context = ?")
            params.append(context.model_dump_json())
        if slo_impact is not None:
            sets.append("slo_impact = ?")
            params.append(json.dumps(slo_impact))
        params.extend([tenant_id, incident_id, expected_status])
        sql = (
            f"UPDATE incidents SET {', '.join(sets)}"
            " WHERE tenant_id = ? AND id = ? AND status = ?"
        )
        if raise_severity_only:
            sql += f" AND {_SEVERITY_RANK_SQL} < ?"
            params.append(_SEVERITY_RANK[Severity(severity)])
        async with db.execute(sql, params) as cur:
            updated = cur.rowcount > 0
        await db.commit()
        return updated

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
