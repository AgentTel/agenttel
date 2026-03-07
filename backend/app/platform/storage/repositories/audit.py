"""Audit log CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime

import aiosqlite

from app.models.audit import AuditEntry


class AuditRepository:
    """Audit entry CRUD operations."""

    async def save_audit_entry(
        self, db: aiosqlite.Connection, tenant_id: str, entry: AuditEntry
    ) -> None:
        await db.execute(
            """INSERT INTO audit_entries
                 (id, tenant_id, agent_id, action_type, description, input_data,
                  output_data, status, duration_ms, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.id,
                tenant_id,
                entry.agent_id,
                entry.action_type,
                entry.description,
                json.dumps(entry.input_data, default=str),
                json.dumps(entry.output_data, default=str),
                entry.status,
                entry.duration_ms,
                entry.timestamp.isoformat(),
            ),
        )
        await db.commit()

    async def list_audit_entries(
        self,
        db: aiosqlite.Connection,
        tenant_id: str,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if agent_id:
            where_parts.append("agent_id = ?")
            params.append(agent_id)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT * FROM audit_entries {where_clause} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_audit(r) for r in rows]

    async def count_audit_entries(
        self, db: aiosqlite.Connection, tenant_id: str, agent_id: str | None = None
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if agent_id:
            where_parts.append("agent_id = ?")
            params.append(agent_id)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM audit_entries {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    def _row_to_audit(self, r: aiosqlite.Row) -> AuditEntry:
        return AuditEntry(
            id=r["id"],
            agent_id=r["agent_id"],
            action_type=r["action_type"],
            description=r["description"],
            input_data=json.loads(r["input_data"]),
            output_data=json.loads(r["output_data"]),
            status=r["status"],
            duration_ms=r["duration_ms"],
            timestamp=datetime.fromisoformat(r["timestamp"]),
        )
