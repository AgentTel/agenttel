"""Audit models."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field


class AuditEntry(BaseModel):
    """A record of an agent action for compliance and debugging."""

    id: str
    agent_id: str
    action_type: str
    description: str
    input_data: dict[str, object] = Field(default_factory=dict)
    output_data: dict[str, object] = Field(default_factory=dict)
    status: str  # "executed", "approved", "rejected", "failed"
    duration_ms: float | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
