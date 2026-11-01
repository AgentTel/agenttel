"""SLO models."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from agenttel_server.models.approval import ApprovalRequest


class SloType(str, Enum):
    AVAILABILITY = "availability"
    LATENCY = "latency"


# Why what was waiting on an SLO closed when it was removed: approvals and proposals.
SLO_REMOVED_REASON = "SLO removed"


def slo_subject(service: str, operation: str | None, slo_type: str) -> tuple[str, str, str]:
    """What an SLO is about, for comparing an SLO with a proposal: a service-wide one has no
    operation on one side and an empty one on the other."""
    return (service, operation or "", slo_type)


class SloDefinition(BaseModel):
    """An SLO definition."""

    id: str
    name: str
    service_name: str
    operation_name: str | None = None  # None = service-wide
    slo_type: SloType
    target: float  # e.g. 0.999 for 99.9%
    window_days: int = 30
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # DB-driven on every save_slo (via NOW() in the upsert). None until persisted.
    updated_at: datetime | None = None
    created_by: str = "manual"  # "manual" or agent id


class RemovedSlo(SloDefinition):
    """An SLO a person removed. Its row and history stay; only get_removed_slo, list_removed_slos
    and remove_slo return one. Every other read of SLOs leaves it out."""

    removed_at: datetime
    removed_by: str

    @property
    def subject(self) -> tuple[str, str, str]:
        return slo_subject(self.service_name, self.operation_name, self.slo_type.value)


class SloRemoval(BaseModel):
    """What removing an SLO did, all in one transaction."""

    slo: RemovedSlo
    expired_approvals: list[ApprovalRequest] = Field(default_factory=list)
    expired_proposals: list[str] = Field(default_factory=list)


class BurnWindow(BaseModel):
    """One row of the multiwindow burn table, as the alerts read it (platform/slo/windows.py)."""

    severity: str
    long_window_hours: float
    short_window_minutes: float
    threshold: float  # the burn rate both windows must reach
    # The share of this SLO's budget a burn at the threshold spends over the long window.
    budget_consumed_pct: float
    # None when the window had no requests: no data, not a burn of zero.
    long_burn_rate: float | None
    short_burn_rate: float | None
    firing: bool
    # Whether the long window is fully held: by the store, and since the SLO's own first
    # request. A row that isn't shows its rates over what's held and can't fire, but for the
    # fastest row on a real outage: 15 minutes held, 100 requests, its budget share spent.
    covered: bool = True
    # Whether its windows hold enough failed requests to act on (at least 5 in the long window,
    # 2 in the short). A row without them shows its rates and can't fire.
    enough_traffic: bool = True


class SloBudget(BaseModel):
    """Current SLO budget state."""

    slo_id: str
    budget_remaining: float  # 0.0 to 1.0
    # The last hour's burn: 1.0 = nominal, >1 = burning fast. None without requests in that
    # hour (or in the window, has_data False): no rate to report, never a rate of zero.
    burn_rate: float | None = None
    budget_minutes_remaining: float = 0.0
    computed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # False when the SLO window had no requests: then there is no budget to
    # report (budget_remaining stays 1.0, burn_rate None) and nothing may alert.
    has_data: bool = True
    # Set when the telemetry store holds less history than the SLO window
    # (shorter retention, or a store started inside the window): the budget
    # covers this time to now, not the whole window. None: the whole window.
    covered_from: datetime | None = None
    # True while the SLO has under 24 hours of history (from the latest of the store's start,
    # the service's first sighting and the SLO's own first request, never retention): the
    # budget is measured and shown, but drives no zone changes, budget warnings or freezes
    # (#199). Burn alerts don't wait for it: a row fires once its own long window is fully held.
    warming_up: bool = False
    # When warming up ends (history start + 24 h), for "warnings start at 14:20 tomorrow".
    warming_up_until: datetime | None = None
    # One status for every screen (platform/slo/status.py): healthy, at_risk, breached, stale,
    # warming_up or no_data, with why (within_target, alert_firing, low_budget, budget_spent,
    # warming_up, no_requests, not_measured). status_since is when it last changed:
    # the saved row keeps it while the status holds. None until measured.
    status: str | None = None
    status_reason: str | None = None
    status_since: datetime | None = None
    # The most severe firing multiwindow burn alert, or None.
    firing_alert: dict[str, object] | None = None
    # Every row of the burn table as of this measurement, so a row's firing always agrees
    # with firing_alert. Availability SLOs only; None for latency and until measured.
    # Rates and firing have correction windows removed.
    burn_windows: list[BurnWindow] | None = None
    # Availability over the measured window (availability SLOs), the last hour's p99 or in a
    # quiet hour the most recent one read (latency SLOs), and hours until the budget runs
    # out at the last hour's burn.
    # None, never 0, when there's nothing to measure.
    sli: float | None = None
    p99_ms: float | None = None
    exhaustion_hours: float | None = None
    # Latency SLOs in a quiet hour: when the hour p99_ms comes from began. None while it's
    # the last hour's.
    p99_at: datetime | None = None
    # A low budget spent by too few requests to act on (under 5 failures, or a latency SLO's
    # hour of under 20 requests): shown, but it drives no zone, warning or freeze.
    low_traffic: bool = False
    # Set while the last measurement failed, from when: these are older figures, as of
    # computed_at, and a status that was healthy or warming_up reads stale meanwhile.
    stale_since: datetime | None = None

    @property
    def drives_zones(self) -> bool:
        """Whether this budget can set a zone, warn or freeze: it has data, has its first day
        of history, enough requests behind it, and isn't a p99 from before the last hour."""
        quiet_p99 = self.p99_ms is not None and self.burn_rate is None
        return self.has_data and not self.warming_up and not self.low_traffic and not quiet_p99


class ProposalRisk(str, Enum):
    """How likely a proposed target is to hold (platform/slo/proposals.py)."""

    ROOMY = "roomy"  # met in ≥ 99 % of past hours, half the budget left at the observed rate
    TIGHT = "tight"  # met in ≥ 95 % of past hours
    RISKY = "risky"  # otherwise, or under 24 hours of data


class SloProposal(BaseModel):
    """An SLO proposed by an agent, awaiting approval. One proposal is one target
    (availability or latency) for one operation."""

    id: str
    agent_id: str
    service_name: str
    operation_name: str
    slo_type: SloType
    proposed_target: float
    reasoning: str  # agent's explanation: the evidence, with rounded numbers
    observed_baseline: float  # what the agent measured
    headroom_pct: float  # buffer between baseline and target
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # DB-driven on every save_slo_proposal (NOW() in the upsert). None until persisted.
    updated_at: datetime | None = None
    # "pending", "approved", "rejected" (never re-proposed) or "snoozed"
    # (back to pending after snoozed_until, "Not now" in the Proposals tab).
    status: str = "pending"
    snoozed_until: datetime | None = None
    # What the proposal rests on, refreshed by the agent's daily re-check.
    provisional: bool = True  # under 24 hours of data (and no baseline from the SDK)
    data_hours: float = 0.0  # hours of data behind the numbers
    rechecked_at: datetime | None = None  # the last daily re-check
    # The target before the last re-check, when it moved the target more than 5 %.
    previous_target: float | None = None
    risk: ProposalRisk = ProposalRisk.RISKY
    met_pct: float | None = None  # share of past hours within the target; None without a full hour
    # A person set the target (PATCH): re-checks refresh the evidence but keep it.
    target_edited: bool = False
    # Who last changed its status, and when: a person's username (accept, snooze,
    # dismiss, restore), or AGENT_DECIDER when the agent did (the daily re-check
    # bringing a snoozed proposal back). None until its status first changes.
    decided_by: str | None = None
    decided_at: datetime | None = None
    # The SLO its accept created (accept, accept-all); None otherwise.
    slo_id: str | None = None
    # Why it closed without a person deciding on it: status expired, "SLO removed".
    closed_reason: str | None = None


# decided_by on a proposal whose status the agent changed itself.
AGENT_DECIDER = "agent"


# ── T1: Composite SLO Models ──


class CompositeChildSli(BaseModel):
    slo_id: str
    weight: float = Field(..., gt=0, le=1)
    label: str = ""


class CompositeSloDef(BaseModel):
    id: str
    name: str = Field(..., min_length=3, max_length=200)
    service_name: str
    description: str = ""
    child_slis: list[CompositeChildSli] = Field(..., min_length=2, max_length=10)
    window_days: int = Field(30)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    created_by: str = "manual"


class ChildBudgetEntry(BaseModel):
    slo_id: str
    weight: float
    budget_remaining: float
    burn_rate: float | None  # None: no requests in the child's last hour


class CompositeBudget(BaseModel):
    composite_slo_id: str
    weighted_budget_remaining: float
    worst_child_budget: float
    child_budgets: list[ChildBudgetEntry]
    computed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# ── T2: Correction Window Models ──


class CorrectionWindow(BaseModel):
    id: str
    slo_id: str
    start: datetime
    end: datetime
    reason: str
    created_by: str = "manual"  # "manual" or "slo-agent"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CorrectionWindowCreate(BaseModel):
    # With a timezone: a bare local time can't be compared with stored UTC times.
    start: AwareDatetime
    end: AwareDatetime
    reason: str = Field(..., min_length=3, max_length=500)


# ── T3: Status History & Insights Models ──


class SloSeriesBucket(BaseModel):
    """One bucket of an SLO's chart series."""

    start: datetime
    total: float  # sum of span sampling weights
    errors: float
    sli: float | None  # availability in the bucket; None without requests, and for latency SLOs
    burn_rate: float | None  # error ratio ÷ allowed ratio, or p99 ÷ target; None without requests
    p99_ms: float | None  # from the store's histograms; None without requests


class SloSeries(BaseModel):
    """An SLO's chart series over a range (GET /api/slos/{id}/series)."""

    model_config = ConfigDict(populate_by_name=True)

    slo_id: str
    # What was counted: the first bucket's start, and the requested end rounded up to the
    # store's resolution (never past now). Whole hours for a range starting over 7 days ago.
    from_: datetime = Field(alias="from")
    to: datetime
    step_seconds: int
    # Set when the store's retention starts inside the range: it holds nothing before this
    # time, so older buckets are deleted history, not hours without requests.
    covered_from: datetime | None = None
    buckets: list[SloSeriesBucket]


class BudgetHistoryPoint(BaseModel):
    """An SLO's budget as of ``at``; None only when its window has no requests left to count
    ("No data"). ``partial``: the store doesn't hold all of this point's window, because of
    retention or its own start: the figure is over what's held, and a None is held history
    running out rather than a quiet window."""

    at: datetime
    budget_remaining: float | None
    partial: bool = False


class SloBudgetHistory(BaseModel):
    """An SLO's budget over its window (GET /api/slos/{id}/budget-history), oldest first."""

    slo_id: str
    window_days: int
    step_seconds: int
    # Set when the store holds less than some point needs: those points are ``partial``.
    # When today's window is cut short this is that budget's covered_from.
    covered_from: datetime | None = None
    points: list[BudgetHistoryPoint]


class StatusSegment(BaseModel):
    start: datetime
    end: datetime
    status: str  # "healthy", "at_risk", "breached", "no_data" (platform/slo/status.py)
    avg_sli: float | None = None


class StatusHistorySummary(BaseModel):
    healthy_pct: float
    at_risk_pct: float = 0.0
    breached_pct: float = 0.0
    no_data_pct: float
    # The part of the range before the store's coverage: deleted history, not time without requests.
    not_held_pct: float = 0.0
    # Old names for at_risk_pct and breached_pct, kept for one release.
    warning_pct: float = 0.0
    critical_pct: float = 0.0


class StatusHistoryResponse(BaseModel):
    slo_id: str
    period_start: datetime
    period_end: datetime
    # Set when the store holds only part of the range: older time is in no segment.
    covered_from: datetime | None = None
    segments: list[StatusSegment]
    summary: StatusHistorySummary


class TargetAdjustmentInsight(BaseModel):
    slo_id: str
    service: str
    operation: str
    slo_type: str
    current_target: float
    recommended_target: float
    direction: str  # "tighten" or "loosen"
    reasoning: str
    confidence: float
    evidence: dict[str, object]


class SeasonalPatternInsight(BaseModel):
    service: str
    operation: str
    has_daily_pattern: bool
    has_weekly_pattern: bool
    daily_peak_hours_utc: list[int] | None = None
    peak_error_rate_multiplier: float | None = None
    impact_description: str
    suggested_action: str
    reasoning: str


class GrowthTrendInsight(BaseModel):
    service: str
    operation: str
    is_growing: bool
    growth_rate_pct_monthly: float
    current_throughput_rpm: float
    projected_throughput_rpm_30d: float
    latency_trend_ms_per_week: float | None = None
    impact_description: str
    confidence: float


class BaselineShiftInsight(BaseModel):
    service: str
    operation: str
    metric: str
    previous_avg: float
    current_avg: float
    change_pct: float
    direction: str
    reasoning: str
    detected_at: datetime


class SloInsightsResponse(BaseModel):
    target_adjustments: list[TargetAdjustmentInsight]
    seasonal_patterns: list[SeasonalPatternInsight]
    growth_trends: list[GrowthTrendInsight]
    baseline_shifts: list[BaselineShiftInsight]


# ── T4: Target Update & Analyze Request Models ──


class SloTargetUpdate(BaseModel):
    # A fraction for availability, milliseconds for latency: the range depends on
    # the SLO's type, so PATCH /api/slos/{id} checks it as POST does.
    target: float = Field(..., gt=0, allow_inf_nan=False)
    reason: str = Field(..., min_length=5, max_length=500)
    window_days: int | None = Field(None)


class AnalyzeServiceRequest(BaseModel):
    service_name: str = Field(..., min_length=1, max_length=200)
