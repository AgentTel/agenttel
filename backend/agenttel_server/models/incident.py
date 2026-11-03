"""Incident models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


class Severity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class IncidentEvent(BaseModel):
    """A single event in the incident timeline."""

    timestamp: datetime
    source: str  # "agent", "system", "human"
    event_type: str  # "detected", "diagnosed", "action_taken", "resolved"
    description: str
    data: dict[str, object] = Field(default_factory=dict)


class IncidentContext(BaseModel):
    """Structured context assembled for an incident."""

    whats_happening: str = ""
    what_changed: str = ""
    whats_affected: str = ""
    what_to_do: str = ""
    root_cause_service: str | None = None
    root_cause_operation: str | None = None
    blast_radius: list[str] = Field(default_factory=list)


class Incident(BaseModel):
    """An incident detected and managed by agents."""

    id: str
    title: str
    severity: Severity
    status: str = "active"  # "active", "mitigated", "resolved"
    service_name: str
    operation_name: str | None = None
    detected_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    resolved_at: datetime | None = None
    acknowledged_at: datetime | None = None
    acknowledged_by: str | None = None
    detected_by: str = ""  # agent id
    context: IncidentContext = Field(default_factory=IncidentContext)
    timeline: list[IncidentEvent] = Field(default_factory=list)
    slo_impact: dict[str, float] = Field(default_factory=dict)  # slo_id -> budget consumed
    feedback_verdict: str | None = None  # "valid" | "false_positive"
    feedback_user_id: str | None = None
