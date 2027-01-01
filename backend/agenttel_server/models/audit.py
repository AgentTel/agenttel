"""Audit models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Who acted: an agent (or the platform itself), or a person through the API.
ActorKind = Literal["agent", "person"]
# How an action ended, whatever status its writer used (platform/audit_facts.py).
# skipped: the agent's policy is record-only, so it only recorded what it would have done.
AuditOutcome = Literal["executed", "denied", "pending", "failed", "skipped"]
# The outcome of an action only recorded: nothing happened, so readers that count what
# agents did leave it out (AuditLogger.list_actions).
RECORDED_ONLY_OUTCOME: AuditOutcome = "skipped"
# Which end a read starts from, by (timestamp, id): the newest entries (the default), or the
# oldest, so a range reads from its start.
AuditOrder = Literal["newest", "oldest"]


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
    # The agent cycle it belongs to (platform/agent_cycle.py), which that cycle's requests and LLM calls carry too.
    # None: written outside a cycle, by a person, or before cycles had ids.
    cycle_id: str | None = None


class AuditQuery(BaseModel):
    """Which audit entries to read. Every filter is optional; the tenant comes from context."""

    agent_id: str | None = None
    action_type: str | None = None
    outcome: AuditOutcome | None = None
    service: str | None = None
    actor_kind: ActorKind | None = None
    cycle_id: str | None = None  # one agent cycle's entries (platform/agent_cycle.py)
    slo_id: str | None = None  # entries that name this SLO in their input, or name none
    # With slo_id a service-wide SLO: also the burn-rate alerts, and their clears, naming an SLO on one of
    # its service's operations, but a person's decision on one (False: only the entries above)
    operation_alerts: bool = True
    action_types: tuple[str, ...] = ()  # any of these (empty: any type)
    exclude_action_types: tuple[str, ...] = ()  # e.g. the routine ones
    exclude_outcomes: tuple[AuditOutcome, ...] = ()  # e.g. the actions only recorded
    start: datetime | None = None  # inclusive
    end: datetime | None = None  # exclusive
    order: AuditOrder = "newest"  # how a page reads them; counting ignores it


class AuditPage(BaseModel):
    """One page of audit entries, in the query's order."""

    entries: list[AuditEntry]
    # (timestamp as stored, id) of the last entry when more follow; the next page starts after it,
    # in the same order.
    next_key: tuple[str, str] | None = None


class AuditActivityCount(BaseModel):
    """How many audit rows in a range stand for one kind of action carried out, refused or
    only recorded (storage.audit_activity): by actor, action type, outcome, the service and
    operation the action was about, and the latency decision it is, if any. Rows waiting for
    approval and approval decisions aren't counted, except a decision that stands in for a run
    that wrote no row of its own."""

    actor_kind: ActorKind
    actor: str
    action_type: str
    outcome: AuditOutcome  # executed, failed, denied or skipped
    service: str | None = None
    operation: str | None = None
    # Latency proposals waiting for hours with requests, recorded as skips (audit_facts.is_latency_wait)
    latency_wait: bool = False
    # Latency proposals and real skips of latency SLOs, which end a wait (audit_facts.ends_latency_wait)
    ends_latency_wait: bool = False
    # The same for availability: proposals waiting for a sample to settle a target, and what ends them
    # (audit_facts.is_availability_wait, ends_availability_wait)
    availability_wait: bool = False
    ends_availability_wait: bool = False
    count: int
    last_at: datetime  # the newest of these rows: which of an operation's latency decisions came last


class ProposalWaitEnd(BaseModel):
    """What ends an operation's waits of one SLO type beyond its audit rows (storage.proposal_wait_ends): a
    request to propose an SLO of the type on it made in a range, one to create such an SLO made in the range
    that still waited for a person at its end, an SLO of the type made on it in the range, and one it has at
    the range's end."""

    service: str
    operation: str | None = None
    slo_type: str = "latency"  # latency or availability
    # The newest of those requests, or SLO made, in the range (removed since or not); None when there is none
    last_at: datetime | None = None
    # An SLO of the type on it made before the range's end and not removed by then: it isn't waiting to be proposed one
    has_slo: bool = False


# --- GET /api/audit/summary ----------------------------------------------------------------------


class ActivityOutcomes(BaseModel):
    """Actions in the range by how they ended: ran, failed, or refused by policy; and
    skipped, the ones an agent set to record-only only recorded (not in ``count``)."""

    executed: int = 0
    failed: int = 0
    denied: int = 0
    skipped: int = 0


class ActivityApprovals(BaseModel):
    """Approval requests created in the range, by their status now."""

    asked: int = 0  # approved + rejected + waiting_now + closed
    approved: int = 0
    rejected: int = 0
    waiting_now: int = 0
    closed: int = 0  # closed with nobody deciding: its figures stopped holding, or its SLO was edited or removed


class ActivitySubject(BaseModel):
    """A service and operation an action was about (operation None: the whole service)."""

    service: str
    operation: str | None = None


class ActivityGroup(BaseModel):
    """What one actor did in a range under one action label."""

    actor_kind: ActorKind
    actor: str  # an agent id, or a person's username
    actor_label: str  # "SLO agent", "AgentTel", a username, "Someone"
    action_label: str  # "Proposed an SLO"; "Would have proposed an SLO" for skipped rows
    action_types: list[str]  # the action types merged under the label (the UI's stable key)
    # The latency proposals still waiting for hours with requests at the range's end ("Waiting to propose
    # a latency SLO"), grouped apart from the skips of the same type: the UI's key for their own sentence.
    # A wait isn't gated by policy, so one only recorded under record-only is here too (outcomes.skipped)
    latency_wait: bool = False
    # The same for availability proposals waiting for a sample to settle a target ("Waiting to propose an
    # availability SLO")
    availability_wait: bool = False
    routine: bool = False
    count: int  # executed + failed + denied (never skipped)
    outcomes: ActivityOutcomes
    approvals: ActivityApprovals
    subjects: list[ActivitySubject]  # up to 5, most frequent first
    subjects_total: int  # distinct subjects in all


class ActivityAgent(BaseModel):
    """A registered agent, in display order, and whether it runs now."""

    actor: str
    actor_label: str
    running: bool


class AuditSummaryMeta(BaseModel):
    """The range GET /api/audit/summary counted, what it left out, and every registered agent."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")  # the envelope adds timestamp, request_id

    from_: datetime = Field(alias="from")
    to: datetime
    routine_left_out: int  # routine actions not returned as groups (0 with include_routine)
    agents: list[ActivityAgent]  # display order
