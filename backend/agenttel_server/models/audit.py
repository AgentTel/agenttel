"""Audit models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field

# Who acted: an agent (or the platform itself), or a person through the API.
ActorKind = Literal["agent", "person"]
# How an action ended, whatever status its writer used (platform/audit_facts.py).
AuditOutcome = Literal["executed", "denied", "pending", "failed"]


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
    # Facts the audit log filters and shows (platform/audit_facts.py): written with
    # the entry, and derived from the row for entries written before they existed.
    actor_kind: ActorKind | None = None
    actor: str | None = None  # the agent id, or a person's username
    service: str | None = None
    operation: str | None = None
    outcome: AuditOutcome | None = None
    outcome_detail: str | None = None  # e.g. "Waiting for approval", "Rejected by sam"
    approved_by: str | None = None


class AuditQuery(BaseModel):
    """Which audit entries to read. Every filter is optional; the tenant comes from context."""

    agent_id: str | None = None
    action_type: str | None = None
    outcome: AuditOutcome | None = None
    service: str | None = None
    actor_kind: ActorKind | None = None
    action_types: tuple[str, ...] = ()  # any of these (empty: any type)
    exclude_action_types: tuple[str, ...] = ()  # e.g. the routine ones
    start: datetime | None = None  # inclusive
    end: datetime | None = None  # exclusive


class AuditPage(BaseModel):
    """One page of audit entries, newest first."""

    entries: list[AuditEntry]
    # (timestamp as stored, id) of the last entry when more follow; the next page starts after it.
    next_key: tuple[str, str] | None = None


class AuditActivityCount(BaseModel):
    """How many audit rows in a range stand for one kind of action carried out or refused
    (storage.audit_activity): by actor, action type, outcome and the service and operation
    the action was about. Rows waiting for approval and approval decisions aren't counted,
    except a decision that stands in for a run that wrote no row of its own."""

    actor_kind: ActorKind
    actor: str
    action_type: str
    outcome: AuditOutcome  # executed, failed or denied
    service: str | None = None
    operation: str | None = None
    count: int
