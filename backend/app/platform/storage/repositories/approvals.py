"""Approval CRUD repository."""

from __future__ import annotations

from datetime import datetime

import aiosqlite

from app.models.approval import ApprovalRequest, ApprovalStatus


def _dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    return datetime.fromisoformat(val)


def _dt_str(val: datetime | None) -> str | None:
    if val is None:
        return None
    return val.isoformat()


# Allowed sort columns -- used to prevent SQL injection
_SORT_COLUMNS = {"id", "agent_id", "action_type", "risk_level", "status", "created_at"}


def _order_clause(
    sort_by: str | None,
    sort_order: str,
    default_sort: str,
) -> str:
    if sort_by and sort_by in _SORT_COLUMNS:
        direction = "ASC" if sort_order.lower() == "asc" else "DESC"
        return f"ORDER BY {sort_by} {direction}"
    return f"ORDER BY {default_sort}"


class ApprovalRepository:
    """Approval CRUD operations."""

    async def save_approval(
        self, db: aiosqlite.Connection, tenant_id: str, approval: ApprovalRequest
    ) -> None:
        await db.execute(
            """INSERT INTO approvals
                 (id, tenant_id, agent_id, action_id, action_type, description, reasoning,
                  risk_level, status, created_at, resolved_at, resolved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status,
                 resolved_at=excluded.resolved_at,
                 resolved_by=excluded.resolved_by""",
            (
                approval.id,
                tenant_id,
                approval.agent_id,
                approval.action_id,
                approval.action_type,
                approval.description,
                approval.reasoning,
                approval.risk_level,
                approval.status.value,
                approval.created_at.isoformat(),
                _dt_str(approval.resolved_at),
                approval.resolved_by,
            ),
        )
        await db.commit()

    async def get_approval(
        self, db: aiosqlite.Connection, tenant_id: str, approval_id: str
    ) -> ApprovalRequest | None:
        async with db.execute(
            "SELECT * FROM approvals WHERE tenant_id = ? AND id = ?", (tenant_id, approval_id)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_approval(row)

    async def list_approvals(
        self,
        db: aiosqlite.Connection,
        tenant_id: str,
        status: str | None = None,
        *,
        risk_level: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        sort_by: str | None = None,
        sort_order: str = "desc",
    ) -> list[ApprovalRequest]:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        if risk_level:
            where_parts.append("risk_level = ?")
            params.append(risk_level)
        where_clause = "WHERE " + " AND ".join(where_parts)
        order = _order_clause(sort_by, sort_order, "created_at DESC")
        sql = f"SELECT * FROM approvals {where_clause} {order}"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [self._row_to_approval(r) for r in rows]

    async def count_approvals(
        self,
        db: aiosqlite.Connection,
        tenant_id: str,
        *,
        status: str | None = None,
        risk_level: str | None = None,
    ) -> int:
        where_parts: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        if status:
            where_parts.append("status = ?")
            params.append(status)
        if risk_level:
            where_parts.append("risk_level = ?")
            params.append(risk_level)
        where_clause = "WHERE " + " AND ".join(where_parts)
        sql = f"SELECT COUNT(*) FROM approvals {where_clause}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    def _row_to_approval(self, r: aiosqlite.Row) -> ApprovalRequest:
        return ApprovalRequest(
            id=r["id"],
            agent_id=r["agent_id"],
            action_id=r["action_id"],
            action_type=r["action_type"],
            description=r["description"],
            reasoning=r["reasoning"],
            risk_level=r["risk_level"],
            status=ApprovalStatus(r["status"]),
            created_at=datetime.fromisoformat(r["created_at"]),
            resolved_at=_dt(r["resolved_at"]),
            resolved_by=r["resolved_by"],
        )
