"""Approval CRUD repository."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from agenttel_server.models.approval import ApprovalCount, ApprovalRequest, ApprovalStatus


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
        self, db: Any, tenant_id: str, approval: ApprovalRequest
    ) -> None:
        await db.execute(
            """INSERT INTO approvals
                 (id, tenant_id, agent_id, action_id, action_type, description, reasoning,
                  risk_level, status, created_at, resolved_at, resolved_by, params)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb)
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
                json.dumps(approval.params, default=str),
            ),
        )
        await db.commit()

    async def get_approval(
        self, db: Any, tenant_id: str, approval_id: str
    ) -> ApprovalRequest | None:
        async with db.execute(
            "SELECT * FROM approvals WHERE tenant_id = ? AND id = ?", (tenant_id, approval_id)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        return self._row_to_approval(row)

    async def get_approval_by_action_id(
        self, db: Any, tenant_id: str, action_id: str
    ) -> ApprovalRequest | None:
        async with db.execute(
            "SELECT * FROM approvals WHERE tenant_id = ? AND action_id = ? ORDER BY created_at DESC LIMIT 1",
            (tenant_id, action_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else self._row_to_approval(row)

    async def get_latest_for_service(
        self, db: Any, tenant_id: str, agent_id: str, action_type: str, service: str
    ) -> ApprovalRequest | None:
        """The newest request by ``agent_id`` for ``action_type`` on ``service``."""
        async with db.execute(
            """SELECT * FROM approvals
               WHERE tenant_id = ? AND agent_id = ? AND action_type = ? AND params->>'service' = ?
               ORDER BY created_at DESC LIMIT 1""",
            (tenant_id, agent_id, action_type, service),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else self._row_to_approval(row)

    async def resolve_pending(
        self,
        db: Any,
        tenant_id: str,
        approval_id: str,
        status: ApprovalStatus,
        resolved_by: str,
        resolved_at: datetime,
    ) -> ApprovalRequest | None:
        """Approve or reject in one statement, only while the request is pending,
        so two people (or two workers) can't both resolve it."""
        async with db.execute(
            """UPDATE approvals SET status = ?, resolved_by = ?, resolved_at = ?
               WHERE tenant_id = ? AND id = ? AND status = 'pending'
               RETURNING *""",
            (status.value, resolved_by, resolved_at.isoformat(), tenant_id, approval_id),
        ) as cur:
            row = await cur.fetchone()
        return None if row is None else self._row_to_approval(row)

    async def record_execution(
        self,
        db: Any,
        tenant_id: str,
        approval_id: str,
        execution_status: str,
        execution_result: str,
        executed_at: datetime,
    ) -> None:
        await db.execute(
            """UPDATE approvals SET execution_status = ?, execution_result = ?, executed_at = ?
               WHERE tenant_id = ? AND id = ?""",
            (execution_status, execution_result, executed_at.isoformat(), tenant_id, approval_id),
        )
        await db.commit()

    async def list_approvals(
        self,
        db: Any,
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
        db: Any,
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

    async def count_by_action(
        self, db: Any, tenant_id: str, start: datetime, end: datetime,
    ) -> list[ApprovalCount]:
        """Requests created in [start, end), counted by agent, action type and status now."""
        async with db.execute(
            """SELECT agent_id, action_type, status, COUNT(*) AS n FROM approvals
               WHERE tenant_id = ? AND created_at::timestamptz >= ?::timestamptz
                 AND created_at::timestamptz < ?::timestamptz
               GROUP BY agent_id, action_type, status""",
            (tenant_id, start, end),
        ) as cur:
            rows = await cur.fetchall()
        return [
            ApprovalCount(
                agent_id=r["agent_id"], action_type=r["action_type"], status=ApprovalStatus(r["status"]), count=r["n"],
            )
            for r in rows
        ]

    def _row_to_approval(self, r: Any) -> ApprovalRequest:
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
            params=json.loads(r["params"]) if isinstance(r["params"], str) else (r["params"] or {}),
            execution_status=r["execution_status"],
            execution_result=r["execution_result"],
            executed_at=_dt(r["executed_at"]),
        )
