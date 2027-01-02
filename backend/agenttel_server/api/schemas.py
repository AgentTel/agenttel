"""Shared Pydantic response models for OpenAPI documentation.

These models enrich the auto-generated OpenAPI spec with proper schemas,
example values, and field descriptions for every API endpoint.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Generic, Literal, TypeVar, Union

from pydantic import BaseModel, ConfigDict, Field

from agenttel_server.models.audit import ActivityGroup, AuditOutcome, AuditSummaryMeta
from agenttel_server.models.drill import RequestPage, ServiceBreakdown, SloBreakdown
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.report import Report
from agenttel_server.models.slo import (
    RecheckCadence,
    SloBudgetHistory,
    SloBudgetStep,
    SloPreview,
    SloSeries,
)

T = TypeVar("T")

# Timestamp fields may arrive as datetime objects (from model_dump) or strings.
# Using a union keeps FastAPI response validation happy in both cases.
Timestamp = Union[datetime, str]  # noqa: UP007 — runtime alias, not an annotation
OptionalTimestamp = Union[datetime, str, None]  # noqa: UP007


# ---------------------------------------------------------------------------
# Generic response envelopes
# ---------------------------------------------------------------------------


class PaginationMeta(BaseModel):
    """Metadata about a paginated response."""

    total: int = Field(..., description="Total number of items matching the query", examples=[42])
    limit: int = Field(..., description="Maximum items returned per page", examples=[50])
    offset: int = Field(..., description="Number of items skipped", examples=[0])
    has_more: bool = Field(..., description="Whether more pages are available", examples=[False])


class ApiResponse(BaseModel, Generic[T]):
    """Standard API response envelope."""

    data: T
    error: str | None = Field(None, description="Error message, null on success")


class PaginatedApiResponse(BaseModel, Generic[T]):
    """Paginated API response envelope."""

    data: list[T]
    meta: PaginationMeta
    error: None = Field(None, description="Error message, null on success")


# ---------------------------------------------------------------------------
# Service responses
# ---------------------------------------------------------------------------


class OperationResponse(BaseModel):
    """A single API operation discovered from telemetry."""

    name: str = Field(..., description="Operation name", examples=["POST /api/payments"])
    service_name: str = Field(..., description="Owning service", examples=["payment-service"])
    latency_p50_ms: float = Field(0.0, description="Median latency in ms", examples=[45.0])
    latency_p99_ms: float = Field(0.0, description="99th percentile latency in ms", examples=[230.0])
    error_rate: float = Field(0.0, description="Error rate (0.0 to 1.0)", examples=[0.002])
    throughput_rpm: float = Field(0.0, description="Requests per minute", examples=[1200.0])
    last_seen: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of last activity")
    is_entry: bool = Field(
        ...,
        description="Whether requests come into the service here, so an SLO can be set on it: a SERVER, "
        "CONSUMER or unrecorded span kind, the operations the SLO agent proposes SLOs for. False for "
        "calls out (CLIENT, PRODUCER) and inner work (INTERNAL)",
        examples=[True],
    )


class HealthResponse(BaseModel):
    """Computed health summary for a service."""

    status: str = Field("healthy", description="Overall status", examples=["healthy", "degraded", "critical"])
    avg_error_rate: float = Field(0.0, description="Average error rate across operations", examples=[0.001])
    max_p99_ms: float = Field(0.0, description="Highest p99 latency across operations", examples=[340.0])
    operations: int = Field(0, description="Number of operations", examples=[5])


class HealthComponentResponse(BaseModel):
    """One part of the health score."""

    score: float = Field(..., description="The component's score, 0-100")
    weight: float = Field(..., description="Its weight in the health score")


class ServiceResponse(BaseModel):
    """A discovered service and its summary over the requested range (platform/service_summary.py)."""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(..., description="Service name", examples=["payment-service"])
    tier: str = Field("standard", description="Service tier", examples=["critical", "standard", "background"])
    first_seen: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of first discovery")
    last_seen: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of last activity")
    metadata: dict[str, str] = Field(default_factory=dict, description="Arbitrary key-value metadata")
    status: str | None = Field(
        None, description="The worst of its SLOs' statuses now, or no_slo",
        examples=["breached", "at_risk", "healthy", "warming_up", "no_data", "no_slo"],
    )
    status_since: OptionalTimestamp = Field(
        None, description="When the status last changed, as the worker recorded it; null until it has",
    )
    from_: OptionalTimestamp = Field(None, alias="from", description="Start of the range the numbers cover")
    to: OptionalTimestamp = Field(None, description="End of the range the numbers cover")
    window: str | None = Field(None, description="The window shorthand the range was asked with, if any")
    requests_per_second: float | None = Field(
        None, description="Requests per second over the range; 0 with no requests, null if the store can't answer",
    )
    requests: float | None = Field(
        None, description="Requests over the range; 0 with no requests, null if the store can't answer",
    )
    error_rate: float | None = Field(
        None, description="Errors ÷ requests over the range (request-weighted); null with no requests",
    )
    p50_ms: float | None = Field(None, description="Median latency over the range in ms; null with no requests")
    p99_ms: float | None = Field(None, description="p99 latency over the range in ms; null with no requests")
    health_score: float | None = Field(None, description="The health scorer's score, 0-100")
    health_components: dict[str, HealthComponentResponse] = Field(
        default_factory=dict, description="The health score's components, each with its score and weight",
    )
    slo_counts: dict[str, int] = Field(
        default_factory=dict, description="Its SLOs by status, zeros left out", examples=[{"at_risk": 1, "healthy": 1}],
    )
    pending_proposals: int = Field(0, description="Pending SLO proposals for the service")


class DependencyResponse(BaseModel):
    """A dependency relationship between services."""

    source: str = Field(..., description="Source service", examples=["payment-service"])
    target: str = Field(..., description="Target service", examples=["postgres"])
    operation: str | None = Field(None, description="Specific operation")
    avg_latency_ms: float = Field(0.0, description="Average latency to dependency in ms")
    error_rate: float = Field(0.0, description="Error rate for calls to dependency")


class ServiceDetailResponse(ServiceResponse):
    """Detailed service view including health, operations, and dependencies."""

    health: dict = Field(default_factory=dict, description="Computed health metrics")
    operations: list[OperationResponse] = Field(default_factory=list, description="Discovered operations")
    dependencies: list[DependencyResponse] = Field(default_factory=list, description="Service dependencies")


# Concrete envelope types for services
class ServiceListResponse(PaginatedApiResponse[ServiceResponse]):
    """Paginated list of services."""
    pass


class ServiceDetailEnvelope(ApiResponse[ServiceDetailResponse]):
    """Single service detail response."""
    pass


class StatusSliceResponse(BaseModel):
    """One slice of a status history."""

    start: Timestamp = Field(..., description="The store's bucket, clipped to the range")
    end: Timestamp
    status: str = Field(..., examples=["breached", "at_risk", "healthy", "warming_up", "no_data", "no_slo"])
    slo_ids: list[str] = Field(
        ..., description="The SLOs at the slice's status, fastest burn first (no burn last, ties in the order "
        "they were created); empty for no_slo",
    )
    bucket_start: Timestamp = Field(..., description="The store's bucket, not clipped to the range")
    bucket_end: Timestamp


class ServiceStatusHistoryResponse(BaseModel):
    """A service's status slice by slice, and the share of the range in each status."""

    model_config = ConfigDict(populate_by_name=True)

    service_name: str
    from_: Timestamp = Field(..., alias="from")
    to: Timestamp
    as_of: Timestamp = Field(..., description="The now the read planned against")
    step_seconds: int = Field(..., description="The store's step: the range over the slices, rounded up to its resolution")
    resolution_seconds: int = Field(..., description="What spans were floored to: 60, or 3600 for a range starting over 7 days ago")
    segments: list[StatusSliceResponse]
    summary: dict[str, float] = Field(
        ..., description="<status>_pct for breached, at_risk, healthy, warming_up, no_data and no_slo",
    )


class ServiceStatusHistoryEnvelope(ApiResponse[ServiceStatusHistoryResponse]):
    """A service's status history."""
    pass


class ReportEnvelope(ApiResponse[Report]):
    """The Reliability Report over a range (GET /api/report)."""
    pass


# ---------------------------------------------------------------------------
# Incident responses
# ---------------------------------------------------------------------------


class IncidentContextResponse(BaseModel):
    """Structured context assembled for an incident."""

    whats_happening: str = Field("", description="Description of current issue")
    what_changed: str = Field("", description="Recent changes that may be relevant")
    whats_affected: str = Field("", description="Affected services and operations")
    what_to_do: str = Field("", description="Recommended remediation steps")
    root_cause_service: str | None = Field(None, description="Suspected root cause service")
    root_cause_operation: str | None = Field(None, description="Suspected root cause operation")
    blast_radius: list[str] = Field(default_factory=list, description="Affected downstream services")


class IncidentTimelineEvent(BaseModel):
    """A single event in the incident timeline."""

    timestamp: Any = Field(..., description="ISO-8601 timestamp")
    source: str = Field("", description="Event source (agent, system, human)")
    event_type: str = Field("", description="Event type (detected, diagnosed, etc.)")
    description: str = Field("", description="Event description")
    data: dict[str, Any] = Field(default_factory=dict, description="Additional event data")


class IncidentResponse(BaseModel):
    """An incident detected and managed by agents."""

    id: str = Field(..., description="Unique incident ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    title: str = Field(..., description="Incident title", examples=["High error rate on POST /api/payments"])
    severity: Any = Field(..., description="Severity level", examples=["critical", "high", "medium", "low"])
    status: str = Field("active", description="Incident status", examples=["active", "mitigated", "resolved"])
    service_name: str = Field(..., description="Affected service", examples=["payment-service"])
    operation_name: str | None = Field(None, description="Affected operation")
    detected_at: Timestamp = Field(..., description="ISO-8601 detection timestamp")
    resolved_at: OptionalTimestamp = Field(None, description="ISO-8601 resolution timestamp")
    detected_by: str = Field("", description="Agent that detected the incident", examples=["my-agent"])
    context: IncidentContextResponse = Field(default_factory=IncidentContextResponse, description="Agent diagnosis context")
    timeline: list[IncidentTimelineEvent] = Field(default_factory=list, description="Incident timeline events")
    slo_impact: dict[str, float] = Field(default_factory=dict, description="SLO budget impact (slo_id → budget consumed)")


class IncidentDetailEnvelope(ApiResponse[IncidentResponse]):
    """Single incident detail response."""
    pass


class IncidentListResponse(PaginatedApiResponse[IncidentResponse]):
    """Paginated list of incidents."""
    pass


# ---------------------------------------------------------------------------
# SLO responses
# ---------------------------------------------------------------------------


class SloResponse(BaseModel):
    """An SLO definition.

    Optionally enriched with current-budget fields when sourced from the
    batched ``GET /api/slos`` endpoint, which LEFT JOINs ``slo_budgets``.
    Budget fields are ``None`` when the SLO Agent has not yet computed a budget.
    """

    id: str = Field(..., description="Unique SLO ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    name: str = Field(..., description="SLO name", examples=["payment-service availability"])
    service_name: str = Field(..., description="Service this SLO covers", examples=["payment-service"])
    operation_name: str | None = Field(None, description="Specific operation, or null for service-wide")
    slo_type: Any = Field(..., description="SLO type", examples=["availability", "latency"])
    target: float = Field(..., description="Target value: a fraction for availability (0.999 for 99.9%), milliseconds for latency", examples=[0.999, 300.0])
    objective: float = Field(..., description="The share of requests it promises: the target for availability, the objective for latency", examples=[0.999])
    threshold_ms: float | None = Field(None, description="What a request has to beat, in milliseconds (latency); null for availability", examples=[300.0])
    statement: str = Field(..., description="Its promise in words", examples=["99.9% availability", "99% of requests under 300 ms"])
    statement_short: str = Field(..., description="The promise where a row has little room", examples=["99% under 725 ms", "99.9%"])
    bad_noun: str = Field(..., description="What counts against its budget, for a sentence", examples=["failed requests", "slow requests"])
    window_days: int = Field(30, description="Rolling window in days", examples=[30])
    created_at: Timestamp = Field(..., description="ISO-8601 creation timestamp")
    updated_at: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of last mutation (None for unpersisted SLOs)")
    created_by: str = Field("manual", description="Creator: 'manual' or agent ID", examples=["manual", "slo-agent"])
    # Optional budget enrichment (populated by GET /api/slos via LEFT JOIN slo_budgets).
    burn_rate: float | None = Field(None, description="Current burn rate (None if no budget computed yet)", examples=[14.4])
    budget_remaining: float | None = Field(None, description="Budget remaining 0.0-1.0", examples=[0.85])
    budget_minutes_remaining: float | None = Field(None, description="Estimated minutes of budget remaining")
    budget_computed_at: Timestamp | None = Field(None, description="When the budget was last computed")
    budget_has_data: bool = Field(False, description="False until a budget is measured, or with no requests in the window, or fewer than 5: no budget to report")
    budget_covered_from: OptionalTimestamp = Field(None, description="Set when the telemetry store's history starts inside the SLO window, so the budget covers this time to now; null: the whole window")
    budget_warming_up: bool = Field(False, description="True while the SLO has under 24 hours of history, counted from its own first request: the budget is shown but drives no zones, warnings or freezes. Burn alerts fire once a row's own long window is fully held")
    budget_warming_up_until: OptionalTimestamp = Field(None, description="When warming up ends: zones, warnings and freezes start then")
    budget_status: str = Field("no_data", description="One status for every screen: healthy, at_risk (a burn alert firing, or 25% or less of the budget left: the Error Budget agent's yellow line, a service's own where it has one), breached (budget spent), stale (its last measurement failed), warming_up or no_data", examples=["healthy", "at_risk"])
    budget_status_reason: str | None = Field(None, description="Why: within_target, alert_firing, low_budget, low_traffic, budget_spent, warming_up, no_requests, too_few_requests, stopped_serving, needs_operation or not_measured")
    budget_status_since: OptionalTimestamp = Field(None, description="When the status last changed")
    budget_stale_since: OptionalTimestamp = Field(None, description="Set while the last measurement failed, from when: the figures are as of budget_computed_at")
    budget_sli: float | None = Field(None, description="The share of good requests over the measured window: availability, or the share under the threshold; null when there's nothing to measure", examples=[0.9947])
    budget_exhaustion_hours: float | None = Field(None, description="Hours until the budget runs out: 0 once spent, then only while a burn row is firing, at that row's rate; null otherwise", examples=[120.0])
    unmeasurable_reason: str | None = Field(None, description="Why it has no budget however much traffic it sees: needs_operation, for a latency SLO saved on a whole service. Null otherwise")
    budget_bad: float | None = Field(None, description="Bad requests over the measured window: failed, or over the threshold")
    budget_total: float | None = Field(None, description="Requests over the measured window")
    budget_allowed_bad: float | None = Field(None, description="How many bad requests the objective allows over that window: total x (1 - objective)")
    budget_low_traffic: bool = Field(False, description="A low budget spent by too few bad requests to act on: reads at_risk, not breached, and drives no zone, warning or freeze")
    service_frozen: bool = Field(False, description="True while this SLO's service has an active deployment freeze")


class SloBudgetResponse(BaseModel):
    """Current SLO error budget state."""

    slo_id: str = Field(..., description="SLO ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    budget_remaining: float = Field(..., description="Remaining budget (0.0 to 1.0)", examples=[0.85])
    burn_rate: float | None = Field(None, description="The last hour's burn rate (1.0 = nominal); null without requests in that hour: no rate, not a rate of zero", examples=[1.2])
    budget_minutes_remaining: float = Field(0.0, description="Minutes of budget remaining", examples=[4320.0])
    computed_at: Timestamp = Field(..., description="ISO-8601 computation timestamp")
    has_data: bool = Field(True, description="False with no requests in the window, or fewer than 5: no budget to report")
    covered_from: OptionalTimestamp = Field(None, description="Set when the telemetry store's history starts inside the SLO window, so the budget covers this time to now; null: the whole window")
    warming_up: bool = Field(False, description="True while the SLO has under 24 hours of history, counted from its own first request: the budget is shown but drives no zones, warnings or freezes. Burn alerts fire once a row's own long window is fully held")
    warming_up_until: OptionalTimestamp = Field(None, description="When warming up ends: zones, warnings and freezes start then")
    status: str | None = Field(None, description="healthy, at_risk (a burn alert firing, or the budget left at or under `at_risk_line`), breached (budget spent), stale (its last measurement failed), warming_up or no_data", examples=["healthy"])
    status_reason: str | None = Field(None, description="within_target, alert_firing, low_budget, low_traffic, budget_spent, warming_up, no_requests, too_few_requests, stopped_serving, needs_operation or not_measured")
    status_since: OptionalTimestamp = Field(None, description="When the status last changed")
    at_risk_line: float | None = Field(None, description="The budget left at or under which the status reads at_risk: the Error Budget agent's yellow line for the service when the budget was measured, 0.25 by default, a service's own where it has one. Null on a budget measured before the line was kept; read it as 0.25.", examples=[0.25])
    firing_alert: dict | None = Field(None, description="The most severe firing multiwindow burn alert: severity, long_window_hours, short_window_minutes, threshold, long_burn_rate, short_burn_rate")
    sli: float | None = Field(None, description="The share of good requests over the measured window: availability, or the share under the threshold")
    bad: float | None = Field(None, description="Bad requests over the measured window: failed, or over the threshold. Correction windows removed")
    total: float | None = Field(None, description="Requests over the measured window. Correction windows removed")
    allowed_bad: float | None = Field(None, description="How many bad requests the objective allows over that window: total x (1 - objective)")
    p99_ms: float | None = Field(None, description="Latency SLOs: the last hour's p99, to read. It decides nothing")
    exhaustion_hours: float | None = Field(None, description="Hours until the budget runs out: 0 once spent, then only while a burn row is firing, at that row's rate; null otherwise")
    low_traffic: bool = Field(False, description="A low budget spent by too few bad requests to act on: reads at_risk, not breached, and drives no zone, warning or freeze")
    stale_since: OptionalTimestamp = Field(None, description="Set while the last measurement failed, from when: the figures are as of computed_at")
    sli_set: str | None = Field(None, description="Which spans its SLI counted: served (what the operation serves, as it had a SERVER, CONSUMER or unknown-kind span in the last entry_lookback_days days) or all (every span); null on a budget from before that rule, which counted every span")
    entry_lookback_days: int | None = Field(None, description="How far back the store looked for a request it served, to decide sli_set")
    served_none_last_hour: bool = Field(False, description="With no burn rate: its last hour served none while its other spans went on")


class SloWithBudgetResponse(BaseModel):
    """SLO definition paired with its current budget."""

    slo: dict = Field(..., description="SLO definition")
    budget: dict | None = Field(None, description="Current budget state, or null if not computed")
    status_reason: str | None = Field(None, description="Why the SLO has its status, also while `budget` is null: within_target, alert_firing, low_budget, low_traffic, budget_spent, warming_up, no_requests, too_few_requests, stopped_serving, needs_operation or not_measured; null until measured")
    service_frozen: bool = Field(False, description="True while the SLO's service has an active deployment freeze")


class SloProposalResponse(BaseModel):
    """An SLO proposed by an agent, awaiting approval."""

    id: str = Field(..., description="Proposal ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    agent_id: str = Field(..., description="Proposing agent", examples=["slo-agent"])
    service_name: str = Field(..., description="Target service", examples=["payment-service"])
    operation_name: str = Field(..., description="Target operation", examples=["POST /api/payments"])
    slo_type: Any = Field(..., description="Proposed SLO type", examples=["availability"])
    proposed_target: float = Field(..., description="Proposed target value", examples=[0.999])
    objective: float = Field(..., description="The share of requests it promises: the target for availability, the objective for latency", examples=[0.999])
    threshold_ms: float | None = Field(None, description="What a request has to beat, in milliseconds (latency); null for availability", examples=[300.0])
    statement: str = Field(..., description="Its promise in words", examples=["99.9% availability", "99% of requests under 300 ms"])
    statement_short: str = Field(..., description="The promise where a row has little room", examples=["99% under 725 ms", "99.9%"])
    bad_noun: str = Field(..., description="What counts against its budget, for a sentence", examples=["failed requests", "slow requests"])
    reasoning: str = Field(..., description="Agent's reasoning for the proposal")
    worded_by: WordedBy | None = Field(
        None, description="Who wrote its reasoning: the agent's rules, or the LLM from what the rules decided; null for "
        "proposals from before this was kept",
    )
    observed_baseline: float = Field(..., description="Measured baseline value", examples=[0.9995])
    observed_share: float | None = Field(None, description="The share of requests the proposed target counts as good over the last observed_share_days days: not failed for availability; under the threshold for latency. Null until read, and without requests", examples=[0.993])
    observed_share_from: OptionalTimestamp = Field(None, description="When what observed_share counted begins: later than observed_share_days ago when less is held")
    observed_share_days: int | None = Field(None, description="The days observed_share reads back: 14", examples=[14])
    observed_budget_left: float | None = Field(None, description="The budget left on observed_share, rounded down to a whole percent, as its reason says it. An availability proposal without a share uses observed_baseline; null with neither", examples=[0.2])
    headroom_pct: float = Field(..., description="Buffer between baseline and target", examples=[10.0])
    created_at: Timestamp = Field(..., description="ISO-8601 creation timestamp")
    updated_at: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of last mutation (accept/reject/PATCH)")
    status: str = Field(
        "pending", description="Proposal status",
        examples=["pending", "approved", "rejected", "snoozed"],
    )
    snoozed_until: OptionalTimestamp = Field(
        None, description="While snoozed: when the proposal comes back as pending (re-checked)",
    )
    provisional: bool = Field(
        True,
        description=(
            "Made on under 24 hours of data and no baseline (the server's or the SDK's). "
            "A card made on a baseline never has it, and a card that loses it doesn't get it back."
        ),
    )
    data_hours: float = Field(0.0, description="Hours of data behind the numbers", examples=[99.2])
    rechecked_at: OptionalTimestamp = Field(
        None, description="The agent's last re-check; null until the first one",
    )
    recheck_every: RecheckCadence = Field(
        ...,
        description="How often the agent re-checks it while it waits for a person: hourly for an "
        "availability proposal on under 24 hours of data whose target the agent set, daily otherwise",
        examples=["hourly", "daily"],
    )
    previous_target: float | None = Field(
        None,
        description="The target before the last re-check, set only when that re-check moved it "
        "more than 5% (latency: the target; availability: the error budget, 1 - target)",
        examples=[0.999],
    )
    risk: Literal["roomy", "tight", "risky", "provisional"] = Field(
        "risky",
        description="roomy: met in >= 99% of past hours with half the error budget left at the "
        "observed rate; tight: met in >= 95%; risky: after 24 h of data, anything else, and at any age "
        "10% of the budget left or less; provisional: under 24 h of data, with more than 10% of the budget "
        "left or none to read",
    )
    met_pct: float | None = Field(
        None,
        description="Share of past hours (percent) the target would have held in, from an hourly "
        "backtest over the last 14 days; null without a full hour of data",
        examples=[99.4],
    )
    target_edited: bool = Field(
        False,
        description="A person set the target (PATCH): re-checks keep it and refresh only the evidence",
    )
    decided_by: str | None = Field(
        None,
        description="Who last changed its status: a username (accept, snooze, dismiss, restore), "
        "or \"agent\" when the agent did (the daily re-check bringing a snoozed proposal back); "
        "null until its status first changes",
        examples=["alice", "agent"],
    )
    decided_at: OptionalTimestamp = Field(
        None, description="When its status last changed (ISO-8601, UTC); null until then",
    )
    slo_id: str | None = Field(
        None,
        description="The SLO its accept created (accept or accept-all); null otherwise",
        examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"],
    )
    closed_reason: str | None = Field(
        None, description="Why it closed without a person deciding on it (status expired)", examples=["SLO removed"],
    )


class SloProposalEnvelope(ApiResponse[SloProposalResponse]):
    """Single SLO proposal response."""
    pass


class SloDetailEnvelope(ApiResponse[SloResponse]):
    """Single SLO response."""
    pass


class SloListSummary(BaseModel):
    """Aggregate counts across the filtered SLO set (not just the current page).

    Drives the SLO Dashboard stat cards so they show global totals as the user
    paginates. healthy + at_risk + breached + stale + warming_up + no_data == meta.total.
    """

    healthy: int = Field(..., description="SLOs whose status is healthy", examples=[180])
    at_risk: int = Field(0, description="SLOs at risk: a burn alert firing, or 25% or less of the budget left (the Error Budget agent's yellow line, a service's own where it has one)", examples=[3])
    breached: int = Field(0, description="SLOs whose budget is spent", examples=[1])
    warming_up: int = Field(0, description="SLOs with under 24 hours of history", examples=[2])
    stale: int = Field(0, description="SLOs whose last measurement failed, last read as healthy or warming up", examples=[0])
    no_data: int = Field(..., description="SLOs with no budget measured, or no requests in the window, or fewer than 5", examples=[14])
    burning: int = Field(0, description="Old: SLOs with burn_rate > 1. Kept for one release", examples=[12])


class SloListResponse(PaginatedApiResponse[SloResponse]):
    """Paginated list of SLOs, with global summary counts."""

    summary: SloListSummary | None = Field(
        None,
        description="Global aggregate counts across the filtered set",
    )


class SloRemovedResponse(BaseModel):
    """An SLO just removed: its row and history stay, and it has left every list."""

    id: str = Field(..., description="The SLO's ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    removed_at: Timestamp = Field(..., description="ISO-8601 time it was removed")
    removed_by: str = Field(..., description="Who removed it", examples=["alice"])


class SloRemovedEnvelope(ApiResponse[SloRemovedResponse]):
    """The response of removing an SLO."""
    pass


class SloBudgetEnvelope(ApiResponse[SloWithBudgetResponse]):
    """SLO with budget response."""
    pass


class SloPreviewEnvelope(ApiResponse[SloPreview]):
    """What an unsaved definition would measure now."""
    pass


class SloSeriesEnvelope(ApiResponse[SloSeries]):
    """An SLO's chart series over a range."""
    pass


class SloBudgetHistoryEnvelope(ApiResponse[SloBudgetHistory]):
    """An SLO's budget over its window."""
    pass


class ResponseMeta(BaseModel):
    """The envelope's meta on a response with no paging: when it was answered (the middleware adds
    request_id)."""

    model_config = ConfigDict(extra="allow")

    timestamp: Timestamp


class SloBreakdownEnvelope(ApiResponse[SloBreakdown]):
    """A selection of an SLO chart's bars, broken down."""

    meta: ResponseMeta


class SloBudgetStepEnvelope(ApiResponse[SloBudgetStep]):
    """How an SLO's budget burndown came to one of its points."""

    meta: ResponseMeta


class RequestPageMeta(ResponseMeta):
    """A request list's meta: the length asked for, and whether a longer list would show more."""

    limit: int
    has_more: bool


class SloBadRequestsEnvelope(ApiResponse[RequestPage]):
    """The stored requests behind a selection of an SLO chart's bars."""

    meta: RequestPageMeta


class ServiceBreakdownEnvelope(ApiResponse[ServiceBreakdown]):
    """A selection of a service chart's bars, broken down."""

    meta: ResponseMeta


class ServiceRequestsEnvelope(ApiResponse[RequestPage]):
    """The stored requests behind a selection of a service chart's bars."""

    meta: RequestPageMeta


class SloProposalListResponse(PaginatedApiResponse[SloProposalResponse]):
    """Paginated list of SLO proposals."""
    pass


# ---------------------------------------------------------------------------
# Agent responses
# ---------------------------------------------------------------------------


class AgentConfigResponse(BaseModel):
    """Per-agent configuration."""

    loop_interval_seconds: int = Field(30, description="Agent loop interval", examples=[30])
    policy: str = Field(
        "require-approval",
        description="require-approval, auto-approve, record-only (only records what it would do) or disabled",
        examples=["require-approval", "auto-approve", "record-only", "disabled"],
    )
    enabled: bool = Field(True, description="Whether the agent is enabled")
    params: dict = Field(default_factory=dict, description="Extra parameters")


class AgentResponse(BaseModel):
    """Agent summary returned by the API."""

    id: str = Field(..., description="Unique agent ID", examples=["slo-agent"])
    name: str = Field(..., description="Display name", examples=["SLO Agent"])
    description: str = Field(..., description="What the agent does")
    status: Any = Field("stopped", description="Current status", examples=["idle", "running", "stopped", "error"])
    config: AgentConfigResponse = Field(default_factory=AgentConfigResponse)
    last_run: OptionalTimestamp = Field(None, description="ISO-8601 timestamp of last execution")
    recent_actions: list[dict] = Field(default_factory=list, description="Recent agent actions")


class AgentListEnvelope(ApiResponse[list[AgentResponse]]):
    """List of all agents."""
    pass


class AgentDetailEnvelope(ApiResponse[AgentResponse]):
    """Single agent detail."""
    pass


class AgentStatusEnvelope(ApiResponse[dict]):
    """Agent status change response."""
    pass


class FreezeOverrideResponse(BaseModel):
    """A person's ask to override a service's freeze, as the Error Budget agent decided it."""

    service: str = Field(..., description="The service whose freeze it overrides", examples=["checkout"])
    approval_status: str = Field(
        ...,
        description="What happened: pending_approval (a request waits in Decisions), skipped (record-only: only "
        "recorded), denied (refused by policy), executed (run at once), or failed (nothing was frozen, the read of "
        "the freeze failed, or the run failed: result says which)",
        examples=["pending_approval", "skipped", "denied", "executed", "failed"],
    )
    action_id: str = Field(..., description="The action's ID; a request made for it keeps it")
    result: str | None = Field(
        ...,
        description="The action's result, in its words: present on every approval_status, and null where the action "
        "has no words yet. When failed, why, as its audit row's outcome says it: \"{service} wasn't frozen\" when "
        "nothing was frozen, \"The action failed\" when the read of the freeze failed",
        examples=["checkout wasn't frozen", "The action failed"],
    )


class FreezeOverrideEnvelope(ApiResponse[FreezeOverrideResponse]):
    """The response of asking to override a freeze."""
    pass


# ---------------------------------------------------------------------------
# Approval responses
# ---------------------------------------------------------------------------


class ApprovalResponse(BaseModel):
    """An approval request for a human-in-the-loop decision."""

    id: str = Field(..., description="Request ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    agent_id: str = Field(..., description="Requesting agent", examples=["slo-agent"])
    action_id: str = Field(..., description="Associated action ID")
    action_type: str = Field(..., description="Type of action", examples=["propose_slo"])
    description: str = Field(..., description="Human-readable description")
    reasoning: str = Field(..., description="Agent's reasoning")
    risk_level: str = Field("medium", description="Risk level", examples=["low", "medium", "high"])
    approver_role: str = Field("operator", description="The least role that can approve this", examples=["operator", "admin"])
    status: Any = Field("pending", description="Current status", examples=["pending", "approved", "rejected", "expired"])
    created_at: Timestamp = Field(..., description="ISO-8601 creation timestamp")
    resolved_at: OptionalTimestamp = Field(None, description="ISO-8601 resolution timestamp")
    resolved_by: str | None = Field(None, description="Who resolved it")
    params: dict[str, Any] = Field(default_factory=dict, description="The action's parameters")
    execution_status: str | None = Field(
        None, description="After approval: whether the action ran (executed or failed), or unknown: its run saved "
        "no outcome, so it may have happened or not; null until its outcome is saved", examples=["executed", "failed", "unknown"],
    )
    execution_result: str | None = Field(None, description="What running the action did, or why it failed")
    executed_at: OptionalTimestamp = Field(None, description="ISO-8601 time the action ran")
    closed_reason: str | None = Field(
        None, description="Why it closed without anyone deciding on it (status expired)", examples=["SLO removed"],
    )
    cycle_id: str | None = Field(None, description="The agent cycle that asked: GET /api/audit?cycle= lists its rows")
    worded_by: WordedBy | None = Field(
        None, description="Who wrote its words: the agent's rules, or the LLM from what the rules decided; null when "
        "a person asked, or for requests from before this was kept",
    )


class ApprovalListResponse(PaginatedApiResponse[ApprovalResponse]):
    """Paginated list of approval requests."""
    pass


class ApprovalDetailEnvelope(ApiResponse[ApprovalResponse]):
    """Single approval resolution response."""
    pass


# ---------------------------------------------------------------------------
# Audit responses
# ---------------------------------------------------------------------------


class AuditEntryResponse(BaseModel):
    """An audit log entry: what an agent or a person did, in plain words."""

    id: str = Field(..., description="Audit entry ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    timestamp: Timestamp = Field(..., description="ISO-8601 timestamp")
    actor_kind: Literal["agent", "person"] = Field(..., description="Who acted: an agent or a person")
    actor: str = Field(..., description="The agent's id, or the person's username", examples=["slo-agent", "sam"])
    actor_label: str = Field(
        ..., description="The agent's display name, or the person's username", examples=["SLO agent", "sam"],
    )
    action_type: str = Field(..., description="Action type", examples=["propose_slo", "burn_rate_alert"])
    action_label: str = Field(
        ...,
        description="What happened, as a plain verb: the action when done; \"Asked to …\" while it waits on "
        "a person; \"Approved a request to …\" or \"Rejected a request to …\" on a person's decision; "
        "\"Tried to …\" when it failed, ran and did nothing, or policy refused it (outcome_detail says why); "
        "\"Would have …\" when only recorded",
        examples=["Lifted a freeze", "Tried to lift a freeze", "Would have proposed an SLO"],
    )
    outcome: AuditOutcome = Field(
        ..., description="How it ended: executed, denied, pending, failed, or skipped (only recorded: record-only)",
    )
    outcome_detail: str | None = Field(
        None, description="More on the outcome", examples=["Waiting for approval", "Rejected by sam"],
    )
    service: str | None = Field(None, description="The service it concerns", examples=["checkout"])
    operation: str | None = Field(None, description="The operation it concerns", examples=["POST /payments"])
    description: str = Field(..., description="Human-readable description")
    routine: bool = Field(
        False, description="Periodic reports and other bookkeeping, hidden unless include_routine=true",
    )
    approved_by: str | None = Field(None, description="Who approved it, when a person did")
    # Fields from before the audit log was readable, kept for existing callers.
    agent_id: str = Field(..., description="Agent the action belongs to", examples=["slo-agent"])
    input_data: dict = Field(default_factory=dict, description="Input parameters")
    output_data: dict = Field(default_factory=dict, description="Output/result data")
    status: str = Field(..., description="Status as recorded", examples=["executed", "approved", "rejected", "failed"])
    duration_ms: float | None = Field(None, description="Action duration in milliseconds", examples=[150.0])
    cycle_id: str | None = Field(
        None, description="The agent cycle that wrote it, shared by that cycle's audit, approval and LLM usage rows; "
        "null for a person's own action and rows from before cycles had ids",
        examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"],
    )


class AuditPaginationMeta(PaginationMeta):
    """Paging for the audit log: pass ``next_cursor`` back as ``cursor`` for the next page,
    with the same ``order``."""

    next_cursor: str | None = Field(None, description="Cursor for the next page; null on the last page")


class AuditListResponse(BaseModel):
    """One page of the audit log, newest first, or oldest first with order=oldest."""

    data: list[AuditEntryResponse]
    meta: AuditPaginationMeta
    error: None = Field(None, description="Error message, null on success")


class AuditSummaryResponse(BaseModel):
    """What the agents and people did in a range, counted by actor and action label."""

    data: list[ActivityGroup]
    meta: AuditSummaryMeta
    error: None = Field(None, description="Error message, null on success")


# ---------------------------------------------------------------------------
# Notification responses
# ---------------------------------------------------------------------------


class NotificationChannelResponse(BaseModel):
    """A configured notification channel."""

    id: str = Field(..., description="Channel ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    channel_type: str = Field(..., description="Channel type", examples=["slack", "email", "webhook", "pagerduty", "in_app"])
    enabled: bool = Field(True, description="Whether channel is active")
    config_display: dict = Field(
        default_factory=dict,
        description="Channel config with every secret masked: http(s) URLs as the registrable part "
        "of the host plus the last 4 characters when the path, query and fragment have 12 or more "
        "(example.com/…a1b2; shared hosts such as hooks.slack.com whole; … when the host could be "
        "the secret: not an IP address, localhost or a DNS name ending in a known top-level "
        "domain), anything else with a scheme and values under password-like keys as …, tokens and keys "
        "as …a1b2 or …, never with whitespace. Send a masked value back "
        "unchanged to keep the stored secret. For email, a missing or null smtp_host or "
        "smtp_port means the dispatcher's default, localhost:587, so removing one that isn't "
        "the default is a destination change, as is turning use_tls or verify_ssl off, and needs "
        "the secrets typed again. A Slack channel's url is shown and saved as webhook_url. A PagerDuty "
        "channel shows its routing_key as …a1b2 and its region (us or eu) in clear.",
    )
    config: dict = Field(
        default_factory=dict,
        description="Deprecated: the same masked map as config_display. Stored secrets are never returned.",
    )
    last_test_status: Literal["delivered", "failed"] | None = Field(
        None, description="How the last Test went: delivered or failed; null before the first Test.",
    )
    last_test_at: OptionalTimestamp = Field(
        None, description="When the last Test ran (ISO-8601, UTC); null before the first Test.",
    )
    created_at: Timestamp = Field(..., description="ISO-8601 creation timestamp")


class NotificationRecordResponse(BaseModel):
    """A notification delivery record."""

    id: str = Field(..., description="Record ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    channel_type: str = Field(..., description="Channel type", examples=["slack"])
    recipient: str = Field(..., description="Notification recipient", examples=["#alerts"])
    subject: str = Field(..., description="Notification subject")
    body: str = Field(..., description="Notification body")
    status: str = Field("sent", description="Delivery status", examples=["sent", "failed", "pending"])
    created_at: Timestamp = Field(..., description="ISO-8601 timestamp")
    note: str | None = Field(None, description="What a sent record leaves unsaid: an address left out, for one")


class NotificationChannelListResponse(PaginatedApiResponse[NotificationChannelResponse]):
    """Paginated list of notification channels."""
    pass


class NotificationChannelEnvelope(ApiResponse[NotificationChannelResponse]):
    """Single channel response."""
    pass


class NotificationListResponse(PaginatedApiResponse[NotificationRecordResponse]):
    """Paginated list of notification records."""
    pass


# ---------------------------------------------------------------------------
# Metrics responses
# ---------------------------------------------------------------------------


class MetricsCurrentResponse(BaseModel):
    """Current snapshot metrics for a service/operation."""

    latency_p50_ms: float = Field(0.0, examples=[45.0])
    latency_p99_ms: float = Field(0.0, examples=[230.0])
    error_rate: float = Field(0.0, examples=[0.002])
    throughput_rpm: float = Field(0.0, examples=[1200.0])


class TimeseriesPoint(BaseModel):
    """A single point in a time-series."""

    timestamp: Timestamp = Field(..., description="ISO-8601 timestamp")
    value: float = Field(..., description="Metric value")


class RollupResponse(BaseModel):
    """Result of a rollup trigger."""

    resolution: str = Field(..., description="Rollup resolution", examples=["1m", "5m", "1h", "1d"])
    buckets_written: int = Field(..., description="Number of buckets created", examples=[12])


class DashboardSummary(BaseModel):
    """Aggregated stats for a service dashboard."""

    service_name: str = Field(..., examples=["payment-service"])
    operations: list[dict] = Field(default_factory=list, description="Per-operation summaries")


# ---------------------------------------------------------------------------
# Task responses
# ---------------------------------------------------------------------------


class TaskResponse(BaseModel):
    """A background task record."""

    id: str = Field(..., description="Task ID", examples=["01J5K3M7N8P9Q0R1S2T3U4V5W6"])
    task_type: str = Field(..., description="Task type", examples=["metrics_rollup", "health_check"])
    status: Any = Field(..., description="Task status", examples=["pending", "running", "completed", "failed", "cancelled"])
    params: dict = Field(default_factory=dict, description="Task parameters")
    result: dict | None = Field(None, description="Task result on completion")
    error: str | None = Field(None, description="Error message on failure")
    created_at: Timestamp = Field(..., description="ISO-8601 creation timestamp")
    started_at: OptionalTimestamp = Field(None, description="ISO-8601 start timestamp")
    completed_at: OptionalTimestamp = Field(None, description="ISO-8601 completion timestamp")
    progress: float = Field(0.0, description="Progress (0.0 to 1.0)", examples=[0.5])


class TaskListEnvelope(ApiResponse[list[TaskResponse]]):
    """List of tasks."""
    pass


class TaskDetailEnvelope(ApiResponse[TaskResponse]):
    """Single task detail."""
    pass


# ---------------------------------------------------------------------------
# Chat responses
# ---------------------------------------------------------------------------


class ChatMessageResponse(BaseModel):
    """AI chat assistant response."""

    reply: str = Field(..., description="Assistant's reply")
    sources: list[str] = Field(default_factory=list, description="Data sources consulted", examples=[["services", "slos"]])
    agent_id: str | None = Field(None, description="Relevant agent ID", examples=["slo-agent"])


class ChatEnvelope(ApiResponse[ChatMessageResponse]):
    """Chat response envelope."""
    pass


# ---------------------------------------------------------------------------
# Health check response
# ---------------------------------------------------------------------------


class AgentsSummary(BaseModel):
    """Summary of registered agents."""

    total: int = Field(..., description="Total registered agents", examples=[3])
    running: int = Field(..., description="Currently running agents", examples=[1])


class HealthCheckResponse(BaseModel):
    """Platform health check response."""

    status: str = Field(..., description="Overall platform status", examples=["ok", "degraded"])
    database: str = Field(..., description="Database connectivity", examples=["connected", "unavailable"])
    agents: AgentsSummary
    uptime_seconds: float = Field(..., description="Platform uptime in seconds", examples=[3600.0])
