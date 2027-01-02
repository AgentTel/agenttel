"""Approval CRUD repository."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from agenttel_server.models.approval import (
    HELD_PARAMS,
    ApprovalCount,
    ApprovalRequest,
    ApprovalStatus,
    HandoverRecord,
    WaitingHandover,
)
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.slo import AGENT_DECIDER, SLO_REMOVED_REASON, RemovedSlo, slo_subject
from agenttel_server.platform.storage.tenant_rows import refuse_another_tenants_row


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


# What a request holds only to run with, which leaves it once it's decided or closed (models/approval.py)
_HELD = sorted(HELD_PARAMS)


def _optional_column(row: Any, name: str) -> Any:
    """A column a row read with an explicit column list may leave out: None then."""
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def _worded_by(value: object) -> WordedBy | None:
    """A stored worded_by; None for one not said, or a value this version doesn't know."""
    try:
        return WordedBy(value) if value else None
    except ValueError:
        return None


class ApprovalRepository:
    """Approval CRUD operations."""

    async def save_approval(
        self, db: Any, tenant_id: str, approval: ApprovalRequest,
        *, asked_by: str | None = None, handed: Mapping[str, HandoverRecord] | None = None,
    ) -> None:
        """``asked_by`` and ``handed`` are the first save's: saving it again leaves who has it alone.
        An id another tenant's request has writes nothing and raises AnotherTenantsRowError."""
        async with db.execute(
            """INSERT INTO approvals
                 (id, tenant_id, agent_id, action_id, action_type, description, reasoning,
                  risk_level, status, created_at, resolved_at, resolved_by, params, ask_slo_id, ask_freeze_id,
                  asked_by, handed, cycle_id, worded_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?, ?, ?::jsonb, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 status=excluded.status,
                 resolved_at=excluded.resolved_at,
                 resolved_by=excluded.resolved_by
               WHERE approvals.tenant_id = excluded.tenant_id""",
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
                approval.ask_slo_id,
                approval.ask_freeze_id,
                asked_by,
                None if handed is None else json.dumps(handed),
                approval.cycle_id,
                approval.worded_by.value if approval.worded_by is not None else None,
            ),
        ) as cur:
            written = cur.rowcount
        await db.commit()
        await refuse_another_tenants_row(db, written, "approvals", approval.id, tenant_id)

    async def list_waiting_handovers(self, db: Any, tenant_id: str) -> list[WaitingHandover]:
        async with db.execute(
            """SELECT * FROM approvals WHERE tenant_id = ? AND status = 'pending' AND handed IS NOT NULL
               ORDER BY created_at, id""",
            (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [
            WaitingHandover(
                request=self._row_to_approval(r), asked_by=r["asked_by"],
                handed=json.loads(r["handed"]) if isinstance(r["handed"], str) else r["handed"],
            )
            for r in rows
        ]

    async def take_handover(
        self, db: Any, tenant_id: str, approval_id: str, to: str, expected: HandoverRecord | None,
    ) -> bool:
        """In one statement, so two senders (or two processes) can't both have it, and one that comes after
        the answer has nothing: the second waits for the first's write, and then finds the record changed."""
        async with db.execute(
            """UPDATE approvals SET handed = handed || jsonb_build_object(?::text, '{"missed_at": null}'::jsonb)
               WHERE tenant_id = ? AND id = ? AND status = 'pending' AND handed IS NOT NULL
                 AND (handed -> ?::text) IS NOT DISTINCT FROM ?::jsonb
               RETURNING id""",
            (to, tenant_id, approval_id, to, None if expected is None else json.dumps(expected)),
        ) as cur:
            row = await cur.fetchone()
        await db.commit()
        return row is not None

    async def missed_handover(self, db: Any, tenant_id: str, approval_id: str, to: str, at: datetime) -> None:
        """Only where ``to`` is down as having it. A miss already written keeps its time."""
        await db.execute(
            """UPDATE approvals SET handed = handed || jsonb_build_object(?::text, jsonb_build_object('missed_at', ?::text))
               WHERE tenant_id = ? AND id = ? AND (handed -> ?::text) = '{"missed_at": null}'::jsonb""",
            (to, at.isoformat(), tenant_id, approval_id, to),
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

    async def get_latest_for_freeze(
        self, db: Any, tenant_id: str, agent_id: str, action_type: str, freeze_id: str
    ) -> ApprovalRequest | None:
        """The newest request by ``agent_id`` for ``action_type`` about one freeze (params' freeze_id)."""
        async with db.execute(
            """SELECT * FROM approvals
               WHERE tenant_id = ? AND agent_id = ? AND action_type = ? AND params->>'freeze_id' = ?
               ORDER BY created_at DESC LIMIT 1""",
            (tenant_id, agent_id, action_type, freeze_id),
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
        so two people (or two workers) can't both resolve it. What it held only to run with (HELD_PARAMS)
        leaves the saved request in that statement: the one returned has it still, once, for its run."""
        async with db.execute(
            """UPDATE approvals AS a SET status = ?, resolved_by = ?, resolved_at = ?, params = CASE WHEN jsonb_typeof(a.params) = 'object' THEN a.params - ?::text[] ELSE a.params END
               FROM approvals AS asked
               WHERE a.tenant_id = ? AND a.id = ? AND a.status = 'pending'
                 AND asked.tenant_id = a.tenant_id AND asked.id = a.id
               RETURNING a.*, asked.params AS asked_params""",
            (status.value, resolved_by, resolved_at.isoformat(), _HELD, tenant_id, approval_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        approval = self._row_to_approval(row)
        asked = json.loads(row["asked_params"]) if isinstance(row["asked_params"], str) else row["asked_params"]
        return approval.model_copy(update={"params": asked}) if isinstance(asked, dict) else approval

    async def expire_freeze_requests(
        self, db: Any, tenant_id: str, services: Sequence[str], reason: str, at: datetime,
    ) -> list[ApprovalRequest]:
        """Close the freeze requests waiting on a person for these services that rest on a budget
        (they have budget_remaining): status expired, with ``reason``. Their figure is from when they
        asked, and approving one would freeze a service that no longer needs it. One a person
        asked for with a reason of its own stays. Returns them."""
        if not services:
            return []
        async with db.execute(
            """UPDATE approvals SET status = 'expired', closed_reason = ?, resolved_by = ?, resolved_at = ?,
                 params = CASE WHEN jsonb_typeof(params) = 'object' THEN params - ?::text[] ELSE params END
               WHERE tenant_id = ? AND status = 'pending'
                 AND action_type IN ('enforce_deployment_freeze', 'enforce_deploy_freeze')
                 AND params->>'service' = ANY(?::text[]) AND params->>'budget_remaining' IS NOT NULL
               RETURNING *""",
            (reason, AGENT_DECIDER, at.isoformat(), _HELD, tenant_id, list(services)),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return [self._row_to_approval(r) for r in rows]

    async def expire_external_calls(
        self, db: Any, tenant_id: str, reason: str, at: datetime, *,
        server: str | None = None, asked_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        """Close the calls to an external MCP server's tool still waiting on a person: to ``server``, or asked
        before ``asked_before``. Status expired, with ``reason``, and the arguments held to run with gone.
        Returns them."""
        if server is None and asked_before is None:
            return []
        async with db.execute(
            """UPDATE approvals SET status = 'expired', closed_reason = ?, resolved_by = ?, resolved_at = ?,
                 params = CASE WHEN jsonb_typeof(params) = 'object' THEN params - ?::text[] ELSE params END
               WHERE tenant_id = ? AND status = 'pending' AND action_type = 'call_external_tool'
                 AND (?::text IS NULL OR params->>'server' = ?::text)
                 AND (?::timestamptz IS NULL OR created_at::timestamptz < ?::timestamptz)
               RETURNING *""",
            (
                reason, AGENT_DECIDER, at.isoformat(), _HELD, tenant_id, server, server,
                asked_before, asked_before,
            ),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return [self._row_to_approval(r) for r in rows]

    async def expire_lift_requests(
        self, db: Any, tenant_id: str, approval_ids: Sequence[str], reason: str, at: datetime,
    ) -> list[ApprovalRequest]:
        """Close these requests to lift a freeze, still waiting on a person, that name the freeze they're
        about: the Error Budget agent's own ask, in its params (freeze_id), and a person's override or lift
        through a tool, beside them (ask_freeze_id). By request, as two can wait on one service, about a
        freeze that ended and the one after it. Status expired, with ``reason``. One that names none, saved
        before requests kept their freeze, stays. Returns them."""
        if not approval_ids:
            return []
        async with db.execute(
            """UPDATE approvals SET status = 'expired', closed_reason = ?, resolved_by = ?, resolved_at = ?,
                 params = CASE WHEN jsonb_typeof(params) = 'object' THEN params - ?::text[] ELSE params END
               WHERE tenant_id = ? AND status = 'pending'
                 AND action_type IN ('lift_deploy_freeze', 'override_deployment_freeze')
                 AND id = ANY(?::text[]) AND (params->>'freeze_id' IS NOT NULL OR ask_freeze_id IS NOT NULL)
               RETURNING *""",
            (reason, AGENT_DECIDER, at.isoformat(), _HELD, tenant_id, list(approval_ids)),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return [self._row_to_approval(r) for r in rows]

    async def expire_for_removed_slo(
        self, db: Any, tenant_id: str, slo: RemovedSlo, at: datetime,
    ) -> list[ApprovalRequest]:
        """Close what's waiting on a person about an SLO just removed: status expired, reason
        "SLO removed". Run in the removal's transaction, after the SLO is marked. Returns them.

            params.slo_id, or params.slos[] with no SLO left that isn't removed
            propose_slo, create_slo   for its service, operation and type
            a freeze request          for its service, when it rests on a budget (it has
                                      budget_remaining): the agent asks again if the rest still
                                      hold it low. One a person asked for with a reason of its
                                      own isn't about this SLO, and stays.
        """
        service, operation, slo_type = slo_subject(slo.service_name, slo.operation_name, slo.slo_type.value)
        async with db.execute(
            """UPDATE approvals SET status = 'expired', closed_reason = ?, resolved_by = ?, resolved_at = ?,
                 params = CASE WHEN jsonb_typeof(params) = 'object' THEN params - ?::text[] ELSE params END
               WHERE tenant_id = ? AND status = 'pending' AND (
                 (
                   (params->>'slo_id' = ? OR params->'slos' @> ?::jsonb)
                   AND NOT EXISTS (
                     SELECT 1 FROM jsonb_array_elements(
                       CASE WHEN jsonb_typeof(params->'slos') = 'array' THEN params->'slos' ELSE '[]'::jsonb END
                     ) entry
                     WHERE entry->>'slo_id' NOT IN (
                       SELECT id FROM slos WHERE tenant_id = ? AND removed_at IS NOT NULL
                     )
                   )
                 )
                 OR (
                   action_type = 'propose_slo' AND params->>'service' = ?
                   AND COALESCE(params->>'operation', '') = ? AND params->>'slo_type' = ?
                 )
                 OR (
                   action_type = 'create_slo' AND params->>'service' = ?
                   AND COALESCE(params->>'operation_name', '') = ? AND params->>'slo_type' = ?
                 )
                 OR (
                   action_type IN ('enforce_deployment_freeze', 'enforce_deploy_freeze')
                   AND params->>'service' = ? AND params->'budget_remaining' IS NOT NULL
                 )
               )
               RETURNING *""",
            (
                SLO_REMOVED_REASON, slo.removed_by, at.isoformat(), _HELD, tenant_id,
                slo.id, json.dumps([{"slo_id": slo.id}]), tenant_id,
                service, operation, slo_type,
                service, operation, slo_type,
                service,
            ),
        ) as cur:
            return [self._row_to_approval(r) for r in await cur.fetchall()]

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

    async def mark_outcome_unknown(
        self, db: Any, tenant_id: str, result: str, *, since: datetime,
        approval_id: str | None = None, resolved_before: datetime | None = None,
    ) -> list[ApprovalRequest]:
        """Mark approved requests whose run saved no outcome: ``approval_id``, or those approved before
        ``resolved_before``, and in either case at or after ``since``. execution_status unknown, with ``result``, and
        no executed_at, as it isn't known to have run. Only one with no outcome yet, so a saved one is never
        overwritten, and a second sweep finds none. Returns them."""
        if approval_id is None and resolved_before is None:
            return []
        async with db.execute(
            """UPDATE approvals SET execution_status = 'unknown', execution_result = ?
               WHERE tenant_id = ? AND status = 'approved' AND execution_status IS NULL
                 AND resolved_at IS NOT NULL AND resolved_at::timestamptz >= ?::timestamptz
                 AND (?::text IS NULL OR id = ?::text)
                 AND (?::timestamptz IS NULL OR resolved_at::timestamptz < ?::timestamptz)
               RETURNING *""",
            (result, tenant_id, since, approval_id, approval_id, resolved_before, resolved_before),
        ) as cur:
            rows = await cur.fetchall()
        await db.commit()
        return [self._row_to_approval(r) for r in rows]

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

    async def count_pending_by_agent(self, db: Any, tenant_id: str) -> dict[str, int]:
        """Requests waiting for a person, by the agent that asked."""
        async with db.execute(
            "SELECT agent_id, COUNT(*) AS waiting FROM approvals WHERE tenant_id = ? AND status = 'pending' "
            "GROUP BY agent_id",
            (tenant_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {r["agent_id"]: int(r["waiting"]) for r in rows}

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
        params = json.loads(r["params"]) if isinstance(r["params"], str) else r["params"]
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
            # A request saved before requests carried params has {} (the column's default), or a JSON
            # null: no params either, rather than a row nothing can read (approving it fails, unrun).
            params=params if isinstance(params, dict) else {},
            execution_status=r["execution_status"],
            execution_result=r["execution_result"],
            executed_at=_dt(r["executed_at"]),
            closed_reason=r["closed_reason"],
            ask_slo_id=r["ask_slo_id"],
            ask_freeze_id=r["ask_freeze_id"],
            cycle_id=_optional_column(r, "cycle_id"),
            worded_by=_worded_by(_optional_column(r, "worded_by")),
        )
