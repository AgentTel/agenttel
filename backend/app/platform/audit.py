"""Audit logger — records all agent decisions and actions (SQLite-backed)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ulid import ULID

from app.data.storage import storage
from app.models.audit import AuditEntry

logger = logging.getLogger(__name__)


class AuditLogger:
    """Records every agent observation, decision, and action in SQLite."""

    async def initialize(self) -> None:
        logger.info("Audit logger initialized (SQLite-backed)")

    async def log_action(
        self,
        agent_id: str,
        action_type: str,
        description: str,
        input_data: dict[str, object] | None = None,
        output_data: dict[str, object] | None = None,
        status: str = "executed",
        duration_ms: float | None = None,
    ) -> AuditEntry:
        entry = AuditEntry(
            id=str(ULID()),
            agent_id=agent_id,
            action_type=action_type,
            description=description,
            input_data=input_data or {},
            output_data=output_data or {},
            status=status,
            duration_ms=duration_ms,
            timestamp=datetime.now(timezone.utc),
        )
        await storage.save_audit_entry(entry)
        logger.debug("Audit: [%s] %s — %s", agent_id, action_type, description)
        return entry

    async def list_entries(
        self,
        agent_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]:
        return await storage.list_audit_entries(agent_id=agent_id, limit=limit, offset=offset)

    async def total_count(self, agent_id: str | None = None) -> int:
        return await storage.count_audit_entries(agent_id=agent_id)


# Singleton
audit_logger = AuditLogger()
