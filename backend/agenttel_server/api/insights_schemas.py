"""Pydantic response models for agent insights endpoints.

These schemas define the EXACT shape of every agent insights API response,
ensuring the backend can never return data that doesn't match the frontend's
TypeScript interfaces.  Each model uses ``extra="allow"`` so that unexpected
fields from agent memory don't cause validation failures — they are simply
passed through.  Every field that the frontend reads has a declared type and a
sensible default so Pydantic fills in any missing values automatically.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict

from agenttel_server.models.slo import RecheckCadence

# ---------------------------------------------------------------------------
# Base model — all insights models inherit this
# ---------------------------------------------------------------------------


class _Base(BaseModel):
    """Common base: allow extra fields from agent memory without crashing."""

    model_config = ConfigDict(extra="allow")


# ===========================================================================
# SLO Agent
# ===========================================================================


class SloProposalEntry(_Base):
    """A pending SLO proposal surfaced in the insights response."""

    id: str = ""
    agent_id: str = ""
    service_name: str = ""
    operation_name: str = ""
    slo_type: str = "availability"
    proposed_target: float = 0.0
    objective: float = 0.0
    threshold_ms: float | None = None  # latency's target; None for availability
    statement: str = ""
    statement_short: str = ""
    bad_noun: str = ""
    observed_baseline: float = 0.0
    observed_share: float | None = None  # the share the target counts as good over the baseline
    observed_share_from: str | None = None
    observed_share_days: int | None = None
    observed_budget_left: float | None = None
    reasoning: str = ""
    status: str = "pending"
    headroom_pct: float = 0.0
    created_at: str = ""
    # How often the agent re-checks it (api/slos.py proposal_data). No default: either word would be a guess.
    recheck_every: RecheckCadence


class BurnAlertEntry(_Base):
    """A burn-rate alert for a specific SLO."""

    slo_id: str = ""
    slo_name: str = ""
    service: str = ""
    operation: str = ""
    severity: str = "medium"
    burn_rate: float | None = None  # the last hour's; None without requests in it
    budget_remaining: float = 0.0
    alert_window: dict = {}
    projected_exhaustion_hours: float | None = None  # None: no run-out. 0 reads as spent
    fired_at: str = ""


class BurnSparklinePoint(_Base):
    """A single data point in a burn-rate sparkline."""

    burn_rate: float | None = 0.0
    budget_remaining: float | None = None  # None: no requests in the window ending here, or too few to measure
    timestamp: str | None = ""


class BudgetHealthEntry(_Base):
    """Budget health for a single SLO."""

    slo_id: str = ""
    slo_name: str = ""
    service_name: str = ""
    operation_name: str = ""
    slo_type: str = ""
    target: float = 0.0
    objective: float = 0.0
    threshold_ms: float | None = None  # latency's target; None for availability
    statement: str = ""
    statement_short: str = ""
    budget_remaining: float | None = None  # None: not measured, or too few requests in the window to measure
    burn_rate: float | None = None  # the last hour's; None without requests in it
    budget_minutes_remaining: float = 0.0
    has_data: bool = True  # False: no requests in the SLO window, or too few to measure ("No data")
    covered_from: str | None = None  # the store's history starts inside the window: measured from here
    warming_up: bool = False  # under 24 h of history: shown, but no zones, warnings or freezes


class TargetRecommendationEntry(_Base):
    """A target recommendation or risk warning, as the SLO agent keeps it (``direction`` loosen for a warning).
    The SLO page shows the newest for its SLO as a note while it's open."""

    slo_id: str = ""
    service: str = ""
    operation: str = ""
    slo_type: str = ""
    old_target: float | None = None  # the target it was made against: a fraction, or a latency threshold in ms
    old_objective: float | None = None  # with it, the objective; None in one stored before it was kept
    new_target: float | None = None  # None: a warning past the cap suggests none
    direction: str = ""
    change_pct: float = 0.0
    # The notice's title and body as it was sent; None in one stored before they were kept.
    title: str | None = None
    body: str | None = None
    created_at: str = ""


class ServiceCoverageEntry(_Base):
    """Coverage data for a single service."""

    service_name: str = ""
    tier: str = "standard"
    operations: list[dict] = []
    coverage_pct: float = 0.0


class SloAgentInsights(_Base):
    """Full SLO Agent insights — mirrors frontend ``SloAgentInsights``."""

    agent: dict = {}
    summary: dict = {}
    coverage: list[ServiceCoverageEntry] = []
    proposals: list[SloProposalEntry] = []
    budgets: list[BudgetHealthEntry] = []
    benchmarks: Any = {}
    alerts: list[BurnAlertEntry] = []
    burn_sparklines: dict[str, list[BurnSparklinePoint]] = {}
    recommendations: list[TargetRecommendationEntry] = []
    incident_correlations: list[dict] = []
    latest_report: dict | None = None
    report_history: list[dict] = []


# ===========================================================================
# Error Budget Agent
# ===========================================================================


class ServiceBudgetEntry(_Base):
    """Budget status for a single service."""

    service: str = ""
    slo_count: int = 0
    min_budget_remaining: float = 100.0
    avg_budget_remaining: float = 100.0
    max_burn_rate: float | None = None  # None when none of its SLOs had requests in the last hour
    zone: str = "green"
    is_frozen: bool = False
    # The agent's answer to "Can I deploy?" for this service (policy.deploy_headline): "Safe to deploy checkout"
    headline: str = ""
    freeze_lifts_by_itself: bool | None = None  # None: not frozen. False: only a person lifts it
    covered_from: str | None = None  # the latest of its SLOs' covered_from: measured from here


class ActiveFreezeEntry(_Base):
    """An active freeze, whether or not its service has a row in ``service_budgets``."""

    service: str = ""
    reason: str = ""
    started_at: str | None = None
    started_by: str = ""
    lifts_by_itself: bool = True  # False: someone else started it, an SLO was removed, none are left, or what one counts changed
    # True: what its SLOs count changed, so the agent asks a person before lifting it, until an answer stands
    asks_before_lifting: bool = False
    has_budget: bool = True  # False: no row in service_budgets, so nothing there to lift it from


class WarmingUpHoldEntry(_Base):
    """A service whose deploys a budget still warming up holds, where that is its answer to "Can I deploy?"."""

    service: str = ""
    slo_id: str = ""  # the SLO whose budget holds them
    headline: str = ""  # policy.deploy_headline for red: "Hold deploys to checkout"
    min_budget_remaining: float = 0.0  # that SLO's budget left, as a percentage (0-100)
    # A spent budget with no alert firing, else null: when its last alert cleared, how many more good requests
    # bring it back above 0%, and in how many hours at its rate so far (null when that can't be said)
    alert_cleared_at: str | None = None
    requests_to_recover: int | None = None
    hours_to_recover: float | None = None


class ErrorBudgetSummary(_Base):
    """Summary section of the Error Budget Agent insights."""

    total_services: int = 0
    zone_counts: dict[str, int] = {}
    frozen_services: int = 0
    services_at_risk: int = 0
    total_actions: int = 0


class ZoneTransition(_Base):
    """A zone transition for a service."""

    service: str = ""
    from_zone: str = ""
    to_zone: str = ""
    burn_rate: float | None = None
    budget_remaining: float = 0.0
    timestamp: str | None = None


class ErrorBudgetAgentInsights(_Base):
    """Full Error Budget Agent insights — mirrors frontend ``ErrorBudgetAgentInsights``."""

    agent: dict = {}
    summary: ErrorBudgetSummary = ErrorBudgetSummary()
    service_budgets: list[ServiceBudgetEntry] = []
    warming_up_services: list[str] = []  # under 24 h of history: no zone yet
    warming_up_holds: list[WarmingUpHoldEntry] = []  # services a budget still warming up holds deploys to
    active_freezes: list[ActiveFreezeEntry] = []
    recent_actions: list[dict] = []
    budget_snapshots: list[dict] = []
    burn_rate_trends: dict[str, list] = {}
    freeze_history: dict[str, list] = {}
    deploy_correlations: list[dict] = []
    incident_correlations: list[dict] = []
    zone_transitions: list[ZoneTransition] = []
