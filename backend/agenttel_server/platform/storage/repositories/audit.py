"""Audit log CRUD repository.

Timestamps are stored as ISO 8601 text in UTC, so they sort as text: every
query orders by (timestamp, id) newest first, and pages continue after the last
(timestamp, id) seen (keyset pagination, stable when timestamps repeat).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from agenttel_server.models.audit import AuditEntry, AuditPage, AuditQuery
from agenttel_server.platform.audit_facts import audit_facts

logger = logging.getLogger(__name__)

_FACT_COLUMNS = ("actor_kind", "actor", "service", "operation", "outcome", "outcome_detail", "approved_by")


def _stored_time(value: datetime) -> str:
    """A time as the audit table stores it: ISO 8601 in UTC (naive means UTC)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _json_object(text: Any) -> dict[str, object]:
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


class AuditRepository:
    """Audit entry CRUD operations."""

    async def save_audit_entry(
        self, db: Any, tenant_id: str, entry: AuditEntry
    ) -> None:
        if entry.actor_kind is None:  # built by hand rather than by AuditLogger.log_action
            entry = self._with_facts(entry)
        await db.execute(
            """INSERT INTO audit_entries
                 (id, tenant_id, agent_id, action_type, description, input_data,
                  output_data, status, duration_ms, timestamp,
                  actor_kind, actor, service, operation, outcome, outcome_detail, approved_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                _stored_time(entry.timestamp),
                *(getattr(entry, column) for column in _FACT_COLUMNS),
            ),
        )
        await db.commit()

    async def list_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        page = await self.query_audit_entries(
            db, tenant_id, AuditQuery(agent_id=agent_id), limit=limit, offset=offset,
        )
        return page.entries

    async def query_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        query: AuditQuery,
        *,
        limit: int = 50,
        offset: int = 0,
        after: tuple[str, str] | None = None,
    ) -> AuditPage:
        """One page of the tenant's entries matching ``query``, newest first.

        ``after`` is the (timestamp, id) of the previous page's last entry.
        """
        where, params = self._where(tenant_id, query)
        if after is not None:
            where.append("(timestamp, id) < (?, ?)")
            params.extend(after)
        sql = (
            f"SELECT * FROM audit_entries WHERE {' AND '.join(where)} "
            "ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit + 1, offset])
        async with db.execute(sql, params) as cur:
            rows = await cur.fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        next_key = (rows[-1]["timestamp"], rows[-1]["id"]) if more and rows else None
        return AuditPage(entries=[self._row_to_audit(r) for r in rows], next_key=next_key)

    async def count_audit_entries(
        self,
        db: Any,
        tenant_id: str,
        agent_id: str | None = None,
        *,
        query: AuditQuery | None = None,
    ) -> int:
        where, params = self._where(tenant_id, query or AuditQuery(agent_id=agent_id))
        sql = f"SELECT COUNT(*) FROM audit_entries WHERE {' AND '.join(where)}"
        async with db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return row[0] if row else 0

    async def backfill_facts(self, db: Any, *, batch_size: int = 500) -> int:
        """Fill the fact columns of rows written before they existed; returns how many.

        Touches only rows whose facts are still NULL (a partial index finds them),
        each from its own data, so it is safe to run on every start and from two
        workers at once.
        """
        filled = 0
        last_id = ""
        while True:
            async with db.execute(
                """SELECT id, agent_id, action_type, description, input_data, output_data, status
                   FROM audit_entries WHERE actor_kind IS NULL AND id > ?
                   ORDER BY id LIMIT ?""",
                (last_id, batch_size),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                return filled
            updates = []
            for r in rows:
                facts = audit_facts(
                    agent_id=r["agent_id"],
                    action_type=r["action_type"],
                    description=r["description"] or "",
                    input_data=_json_object(r["input_data"]),
                    output_data=_json_object(r["output_data"]),
                    status=r["status"] or "",
                )
                updates.append((*(getattr(facts, c) for c in _FACT_COLUMNS), r["id"]))
            await db.executemany(
                f"""UPDATE audit_entries SET {', '.join(f'{c} = ?' for c in _FACT_COLUMNS)}
                    WHERE id = ? AND actor_kind IS NULL""",
                updates,
            )
            filled += len(rows)
            last_id = rows[-1]["id"]

    @staticmethod
    def _where(tenant_id: str, query: AuditQuery) -> tuple[list[str], list[object]]:
        where: list[str] = ["tenant_id = ?"]
        params: list[object] = [tenant_id]
        for column, value in (
            ("agent_id", query.agent_id),
            ("action_type", query.action_type),
            ("outcome", query.outcome),
            ("service", query.service),
            ("actor_kind", query.actor_kind),
        ):
            if value:
                where.append(f"{column} = ?")
                params.append(value)
        if query.exclude_action_types:
            where.append("action_type <> ALL(?::text[])")
            params.append(list(query.exclude_action_types))
        if query.start is not None:
            where.append("timestamp >= ?")
            params.append(_stored_time(query.start))
        if query.end is not None:
            where.append("timestamp < ?")
            params.append(_stored_time(query.end))
        return where, params

    def _row_to_audit(self, r: Any) -> AuditEntry:
        entry = AuditEntry(
            id=r["id"],
            agent_id=r["agent_id"],
            action_type=r["action_type"],
            description=r["description"],
            input_data=_json_object(r["input_data"]),
            output_data=_json_object(r["output_data"]),
            status=r["status"],
            duration_ms=r["duration_ms"],
            timestamp=datetime.fromisoformat(r["timestamp"]),
            **{column: r[column] for column in _FACT_COLUMNS},
        )
        # Written before the facts existed, and not filled yet: derive them.
        return entry if entry.actor_kind is not None else self._with_facts(entry)

    @staticmethod
    def _with_facts(entry: AuditEntry) -> AuditEntry:
        facts = audit_facts(
            agent_id=entry.agent_id,
            action_type=entry.action_type,
            description=entry.description,
            input_data=entry.input_data,
            output_data=entry.output_data,
            status=entry.status,
            service=entry.service,
            operation=entry.operation,
        )
        return entry.model_copy(update=facts.as_dict())
