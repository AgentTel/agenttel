"""Audit logger — records all agent decisions and actions.

``audit_logger.counting()`` counts the rows written inside a scope (a context variable,
so only this task and the tasks it starts): approving a request uses it to tell whether
the action's run wrote a row of its own (platform/approval.py, ``run_logged``).

An agent action's row is the gate's to write: from an agent's own code, ``log_action`` outside the gate
refuses (platform/gate_scope.py), and in production writes one "outside the gate" row in its place.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import without_held
from agenttel_server.models.audit import RECORDED_ONLY_OUTCOME, AuditEntry, AuditPage, AuditQuery
from agenttel_server.platform.agent_cycle import current_cycle_id
from agenttel_server.platform.audit_facts import audit_facts
from agenttel_server.platform.gate_scope import (
    OUTSIDE_GATE_FLAG,
    OUTSIDE_THE_GATE,
    outside_the_gate,
    refuse_outside,
)

logger = logging.getLogger(__name__)


@dataclass
class RowCount:
    """Audit rows written inside an ``AuditLogger.counting()`` scope."""

    rows: int = 0


_counting: ContextVar[RowCount | None] = ContextVar("audit_rows_in_scope", default=None)


class AuditLogger:
    """Records every agent observation, decision, and action."""

    @contextmanager
    def counting(self) -> Iterator[RowCount]:
        """Count the rows this task writes until the scope ends."""
        count = RowCount()
        token = _counting.set(count)
        try:
            yield count
        finally:
            _counting.reset(token)

    async def initialize(self) -> None:
        logger.info("Audit logger initialized")

    def entry(
        self,
        agent_id: str,
        action_type: str,
        description: str,
        input_data: dict[str, object] | None = None,
        output_data: dict[str, object] | None = None,
        status: str = "executed",
        duration_ms: float | None = None,
        *,
        person: str | None = None,
        service: str | None = None,
        operation: str | None = None,
        outcome_detail: str | None = None,
        approved_by: str | None = None,
        cycle_id: str | None = None,
    ) -> AuditEntry:
        """The entry ``log_action`` records, not saved: for a change that saves its
        entry in the same transaction as itself (an SLO proposal's accept). ``cycle_id``: the agent cycle it
        belongs to, by default the one running (platform/agent_cycle.py)."""
        # What a request holds only to run with (an external tool's sealed arguments) is on no row: every row of
        # its ask, its decision and its run is written from its params, and here is where they all pass.
        input_data = without_held(input_data or {})
        output_data = output_data or {}
        facts = audit_facts(
            agent_id=agent_id,
            action_type=action_type,
            description=description,
            input_data=input_data,
            output_data=output_data,
            status=status,
            person=person,
            service=service,
            operation=operation,
            outcome_detail=outcome_detail,
            approved_by=approved_by,
        )
        return AuditEntry(
            id=str(ULID()),
            agent_id=agent_id,
            action_type=action_type,
            description=description,
            input_data=input_data,
            output_data=output_data,
            status=status,
            duration_ms=duration_ms,
            timestamp=datetime.now(timezone.utc),
            cycle_id=cycle_id or current_cycle_id(),
            **facts.as_dict(),
        )

    async def log_action(
        self,
        agent_id: str,
        action_type: str,
        description: str,
        input_data: dict[str, object] | None = None,
        output_data: dict[str, object] | None = None,
        status: str = "executed",
        duration_ms: float | None = None,
        *,
        person: str | None = None,
        service: str | None = None,
        operation: str | None = None,
        outcome_detail: str | None = None,
        approved_by: str | None = None,
        cycle_id: str | None = None,
    ) -> AuditEntry:
        """Record one action.

        ``person`` is the username when a person did it through the API (the
        entry is then theirs, about ``agent_id``). Service and operation come
        from the params unless given; outcome_detail and approved_by are
        derived unless given (platform/audit_facts.py). From an agent's own code it's an action's row, the
        gate's to write. Written outside the gate, it's never rewritten: what it says happened did, since what
        changes state refuses outside the gate before it does anything (gate_scope.gate_only). It's written as
        given, flagged ``outside_gate`` in its output, with an error in the log, raised outside production.
        """
        outside = outside_the_gate(from_agent_only=True)
        if outside:
            output_data = {**(output_data or {}), OUTSIDE_GATE_FLAG: True}
        entry = await self._save(self.entry(
            agent_id, action_type, description, input_data, output_data, status, duration_ms,
            person=person, service=service, operation=operation,
            outcome_detail=outcome_detail, approved_by=approved_by, cycle_id=cycle_id,
        ))
        if outside:
            refuse_outside("Writing the audit row", agent_id, action_type)
        return entry

    async def log_outside_the_gate(
        self, agent_id: str, action_type: str, description: str, input_data: dict[str, object] | None = None,
    ) -> AuditEntry:
        """The one row of an agent's action refused outside the gate, in production: running it, asking a person
        about it or a handler of it, each refused before it did anything. Denied, saying so."""
        return await self._save(self.entry(
            agent_id, action_type, description, input_data, {"result": OUTSIDE_THE_GATE}, "denied",
            outcome_detail=OUTSIDE_THE_GATE,
        ))

    async def _save(self, entry: AuditEntry) -> AuditEntry:
        await storage.save_audit_entry(entry)
        count = _counting.get()
        if count is not None:
            count.rows += 1
        logger.debug("Audit: [%s] %s — %s", entry.agent_id, entry.action_type, entry.description)
        return entry

    async def list_entries(
        self,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        return await storage.list_audit_entries(agent_id=agent_id, limit=limit, offset=offset)

    async def list_actions(self, agent_id: str | None = None, limit: int = 50) -> list[AuditEntry]:
        """The newest entries that stand for something that happened or was asked for:
        not the actions only recorded under record-only (outcome skipped). For readers
        that count or list what agents did (insights and reports)."""
        page = await self.page(
            AuditQuery(agent_id=agent_id, exclude_outcomes=(RECORDED_ONLY_OUTCOME,)), limit=limit,
        )
        return page.entries

    async def total_count(self, agent_id: str | None = None) -> int:
        return await storage.count_audit_entries(agent_id=agent_id)

    async def page(
        self,
        query: AuditQuery,
        *,
        limit: int = 50,
        offset: int = 0,
        after: tuple[str, str] | None = None,
    ) -> AuditPage:
        """The current tenant's entries matching ``query``, in ``query.order`` (newest first
        by default, or oldest first).

        ``after`` is the ``next_key`` of the page before, in the same order: this page starts after it.
        """
        return await storage.query_audit_entries(query, limit=limit, offset=offset, after=after)

    async def count(self, query: AuditQuery) -> int:
        return await storage.count_audit_entries(query=query)


# Singleton
audit_logger = AuditLogger()
