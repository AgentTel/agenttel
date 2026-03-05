"""Audit log CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime

import aiosqlite

from app.models.audit import AuditEntry


class AuditRepository:
    """Audit entry CRUD operations."""

    async def save_audit_entry(
        self, db: aiosqlite.Connection, entry: AuditEntry
    ) -> None:
        await db.execute(
            """INSERT INTO audit_entries
                 (id, agent_id, action_type, description, input_data,
                  output_data, status, duration_ms, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.id,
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
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        if agent_id:
            sql = (
                "SELECT * FROM audit_entries WHERE agent_id = ? "
                "ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            )
            async with db.execute(sql, (agent_id, limit, offset)) as cur:
                rows = await cur.fetchall()
        else:
            sql = "SELECT * FROM audit_entries ORDER BY timestamp DESC LIMIT ? OFFSET ?"
            async with db.execute(sql, (limit, offset)) as cur:
                rows = await cur.fetchall()
        return [self._row_to_audit(r) for r in rows]

    async def count_audit_entries(
        self, db: aiosqlite.Connection, agent_id: str | None = None
    ) -> int:
        if agent_id:
            sql = "SELECT COUNT(*) FROM audit_entries WHERE agent_id = ?"
            async with db.execute(sql, (agent_id,)) as cur:
                row = await cur.fetchone()
        else:
            async with db.execute("SELECT COUNT(*) FROM audit_entries") as cur:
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
