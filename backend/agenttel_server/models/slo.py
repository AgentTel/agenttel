"""SLO models."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import Enum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field

from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.telemetry_store import SliSet

# The share of its requests a latency SLO promises under its threshold, unless it says otherwise.
DEFAULT_LATENCY_OBJECTIVE = 0.99
UNREADABLE_STATEMENT = "Unreadable target"


class SloType(str, Enum):
    AVAILABILITY = "availability"
    LATENCY = "latency"


# Why what was waiting on an SLO closed when it was removed: approvals and proposals.
SLO_REMOVED_REASON = "SLO removed"


def slo_subject(service: str, operation: str | None, slo_type: str) -> tuple[str, str, str]:
    """What an SLO is about, for comparing an SLO with a proposal: a service-wide one has no
    operation on one side and an empty one on the other."""
    return (service, operation or "", slo_type)


def format_ms(value: float) -> str:
    """A latency: whole ms from 10 ms, 0.1 ms from 1 ms, 0.01 ms below.

    The same steps as ``latency_target_ms``, rounded to nearest rather than up,
    so 658.63 reads "659 ms", 1.27 reads "1.3 ms" and 0.33 reads "0.33 ms". The
    space matches the UI's ``formatMs``, so the agent's text and the screens agree.
    """
    ms = float(value)
    if ms >= 10:
        return f"{ms:.0f} ms"
    if ms >= 1:
        return f"{ms:.1f} ms"
    if ms == 0:
        return "0 ms"
    if ms < 0.005:
        return "<0.01 ms"
    return f"{ms:.2f} ms"


def format_pct(fraction: float) -> str:
    """A fraction as a percentage with 2 decimals: 0.0012 reads "0.12%".

    Tiny non-zero values read "<0.01%" rather than "0.00%", and a value just
    under 1 keeps a third decimal (0.99999 reads "99.999%", not "100.00%").
    """
    pct = float(fraction) * 100
    if 0 < pct < 0.005:
        return "<0.01%"
    text = f"{pct:.2f}"
    if text == "100.00" and pct < 100:
        text = f"{pct:.3f}"
    return f"{text}%"


def format_objective(fraction: float) -> str:
    """An objective as people say it, with the digits it has: 0.99 reads "99%", 0.999 "99.9%"."""
    return f"{float(fraction) * 100:.10g}%"


def format_threshold(value: float) -> str:
    """A threshold as it was saved, not rounded like a measurement: 1.27 reads "1.27 ms", 12.5 reads
    "12.5 ms" and 0.003 reads "0.003 ms". At most 3 decimals, as the rules go down to 0.001 ms."""
    ms = float(value)
    text = f"{ms:.3f}".rstrip("0").rstrip(".")
    return f"{text} ms" if text != "0" or ms == 0 else "<0.001 ms"


def slo_objective(slo_type: SloType, target: float, latency_objective: float) -> float:
    """The share of requests an SLO promises: availability's target, or latency's own objective."""
    if slo_type == SloType.AVAILABILITY:
        return target
    if slo_type == SloType.LATENCY:
        return latency_objective
    raise ValueError(f"Unknown SLO type: {slo_type}")


def slo_threshold_ms(slo_type: SloType, target: float) -> float | None:
    """What a request has to beat, in ms: latency's target. Availability has none."""
    if slo_type == SloType.AVAILABILITY:
        return None
    if slo_type == SloType.LATENCY:
        return target
    raise ValueError(f"Unknown SLO type: {slo_type}")


def slo_statement(slo_type: SloType, target: float, objective: float) -> str:
    """An SLO's promise in words: "99.9% availability" or "99% of requests under 300 ms".
    A saved row can hold a target that isn't a number, which it doesn't repeat."""
    readable = math.isfinite(target) and math.isfinite(objective)
    if slo_type == SloType.AVAILABILITY:
        return f"{format_objective(objective)} availability" if readable else UNREADABLE_STATEMENT
    if slo_type == SloType.LATENCY:
        return f"{format_objective(objective)} of requests under {format_threshold(target)}" if readable else UNREADABLE_STATEMENT
    raise ValueError(f"Unknown SLO type: {slo_type}")


def slo_statement_short(slo_type: SloType, target: float, objective: float) -> str:
    """The promise where a row has little room: "99.9%" or "99% under 725 ms"."""
    readable = math.isfinite(target) and math.isfinite(objective)
    if slo_type == SloType.AVAILABILITY:
        return format_objective(objective) if readable else UNREADABLE_STATEMENT
    if slo_type == SloType.LATENCY:
        return f"{format_objective(objective)} under {format_threshold(target)}" if readable else UNREADABLE_STATEMENT
    raise ValueError(f"Unknown SLO type: {slo_type}")


def slo_unmeasurable_reason(slo_type: SloType, operation_name: str | None) -> str | None:
    """Why this SLO can't be measured, as a status reason: a latency SLO is on an operation, and a
    row saved on a whole service, from before a new one was refused, reads as needing one."""
    if slo_type == SloType.AVAILABILITY:
        return None
    if slo_type == SloType.LATENCY:
        return None if (operation_name or "").strip() else "needs_operation"
    raise ValueError(f"Unknown SLO type: {slo_type}")


def slo_bad_noun(slo_type: SloType) -> str:
    """What counts against an SLO's budget, for a sentence: "too few failed requests"."""
    if slo_type == SloType.AVAILABILITY:
        return "failed requests"
    if slo_type == SloType.LATENCY:
        return "slow requests"
    raise ValueError(f"Unknown SLO type: {slo_type}")


def budget_left_rounded_down(share: float | None, objective: float) -> float | None:
    """The share of budget left on an observed share of good requests, down to a whole percent:
    10.4% and 9.6% read differently, as the risk rule does, and 49.6% can't read as half."""
    if share is None or not 0.0 < objective < 1.0 or not 0.0 <= share <= 1.0:
        return None
    left = max(0.0, 1.0 - (1.0 - share) / (1.0 - objective))
    return math.floor(left * 100 + 1e-6) / 100


class SloDefinition(BaseModel):
    """An SLO definition. ``objective``, ``threshold_ms``, ``statement``, ``statement_short`` and
    ``bad_noun`` follow from the stored fields, so they stay right after an edit, and are ignored when read back
    (``SloDefinition(**dump)``). To change a copy use ``definition.with_definition``:
    ``model_copy`` ignores a computed field without saying so.
    """

    id: str
    name: str
    service_name: str
    operation_name: str | None = None  # None = service-wide
    slo_type: SloType
    target: float  # a fraction for availability (0.999 for 99.9%), milliseconds for latency
    window_days: int = 30
    # Latency SLOs only: the share of requests to be under the target.
    latency_objective: float = DEFAULT_LATENCY_OBJECTIVE
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # DB-driven on every save_slo (via NOW() in the upsert). None until persisted.
    updated_at: datetime | None = None
    created_by: str = "manual"  # "manual" or agent id

    @computed_field  # type: ignore[prop-decorator]
    @property
    def objective(self) -> float:
        return slo_objective(self.slo_type, self.target, self.latency_objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def threshold_ms(self) -> float | None:
        return slo_threshold_ms(self.slo_type, self.target)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def statement(self) -> str:
        return slo_statement(self.slo_type, self.target, self.objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def statement_short(self) -> str:
        return slo_statement_short(self.slo_type, self.target, self.objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def bad_noun(self) -> str:
        return slo_bad_noun(self.slo_type)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def unmeasurable_reason(self) -> str | None:
        return slo_unmeasurable_reason(self.slo_type, self.operation_name)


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
    # Whether its windows hold enough bad requests to act on (at least 5 in the long window,
    # 2 in the short). A row without them shows its rates and can't fire.
    enough_traffic: bool = True
    # Whether any traffic can reach this row's threshold at this SLO's objective: a full outage
    # burns at 1 ÷ (1 − objective), so at 90% the 14.4x row can never fire.
    can_fire: bool = True


class SloBudget(BaseModel):
    """Current SLO budget state."""

    slo_id: str
    budget_remaining: float  # 0.0 to 1.0
    # The last hour's burn: 1.0 = nominal, >1 = burning fast. None without requests in that
    # hour (or in the window, has_data False): no rate to report, never a rate of zero.
    burn_rate: float | None = None
    budget_minutes_remaining: float = 0.0
    computed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # False when the SLO window had fewer than 5 requests, none included (windows.enough_requests):
    # then there is no budget to report (budget_remaining stays 1.0, burn_rate None) and nothing may alert.
    has_data: bool = True
    # Set when the telemetry store holds less history than the SLO window
    # (shorter retention, or a store started inside the window): the budget
    # covers this time to now, not the whole window. None: the whole window.
    covered_from: datetime | None = None
    # True while the SLO has under 24 hours of its own history (from its key's first request,
    # never before the store began: the point covered_from has; never retention): the
    # budget is measured and shown, but drives no zone changes, budget warnings or freezes.
    # Burn alerts don't wait for it: a row fires once its own long window is fully held.
    warming_up: bool = False
    # When warming up ends (history start + 24 h), for "warnings start at 14:20 tomorrow".
    warming_up_until: datetime | None = None
    # One status for every screen (platform/slo/status.py): healthy, at_risk, breached, stale,
    # warming_up or no_data, with why (within_target, alert_firing, low_budget, budget_spent,
    # low_traffic, warming_up, no_requests, too_few_requests, stopped_serving, needs_operation, not_measured). status_since is when it last changed:
    # the saved row keeps it while the status holds. None until measured.
    status: str | None = None
    status_reason: str | None = None
    status_since: datetime | None = None
    # The budget left at or under which it reads at_risk: where the Error Budget agent's zone turns orange
    # for its service as of this measurement, its yellow line (platform/slo/zones.py), so its status and the
    # agent's zone go by one ladder. None on a budget measured before the line was kept, or measured without
    # it: the default.
    at_risk_line: float | None = None
    # The most severe firing multiwindow burn alert, or None.
    firing_alert: dict[str, object] | None = None
    # When a burn alert last stopped firing on this SLO: the measurement that first found none. The saved
    # row keeps it; None while one fires, and before any has.
    alert_cleared_at: datetime | None = None
    # Every row of the burn table as of this measurement, so a row's firing always agrees
    # with firing_alert. None until measured. Rates and firing have correction windows removed.
    burn_windows: list[BurnWindow] | None = None
    # The share of good requests over the measured window: availability, or the share under the
    # threshold. None, never 0, when there's nothing to measure. Hours until the budget runs out:
    # 0 once spent, then only while a burn row is firing, at that row's rate (measure._with_forecasts).
    sli: float | None = None
    # The window's requests and bad requests, and how many bad ones the objective allows: the
    # budget as counts. Correction windows removed. None until measured.
    bad: float | None = None
    total: float | None = None
    allowed_bad: float | None = None
    # Latency SLOs: the last hour's p99. To read, not to judge by: it decides nothing.
    p99_ms: float | None = None
    exhaustion_hours: float | None = None
    # A low budget spent by too few bad requests to act on (under 5): reads at_risk rather than
    # breached, and drives no zone, warning or freeze.
    low_traffic: bool = False
    # Set while the last measurement failed, from when: these are older figures, as of
    # computed_at, and a status that was healthy or warming_up reads stale meanwhile.
    stale_since: datetime | None = None
    # Which set its SLI counted: what the key serves, as it had a deciding span in the last
    # entry_lookback_days days, or every span. None on a budget saved before that rule, which counted
    # every span (``counted_set``). A freeze the Error Budget agent raises records it (DeployFreeze.sli_sets).
    sli_set: SliSet | None = None
    entry_lookback_days: int | None = None
    # The last hour counted nothing (burn_rate None) while spans its rule leaves out went on: it served
    # none in that hour, and what says so says "served".
    served_none_last_hour: bool = False

    @property
    def counted_set(self) -> SliSet:
        """The set this budget counted: a budget saved before the entry-span rule counted every span."""
        return self.sli_set or SliSet.ALL

    @property
    def drives_zones(self) -> bool:
        """Whether this budget can set a zone, warn or freeze: it has data, has its first day
        of history and enough bad requests behind it."""
        return self.has_data and not self.warming_up and not self.low_traffic


class ProposalRisk(str, Enum):
    """How likely a proposed target is to hold (platform/slo/proposals.py)."""

    ROOMY = "roomy"  # met in ≥ 99 % of past hours, half the budget left at the observed rate
    TIGHT = "tight"  # met in ≥ 95 % of past hours
    RISKY = "risky"  # otherwise, or 10 % of the budget left or less at any age
    PROVISIONAL = "provisional"  # under 24 hours of data, with more than 10 % of the budget left or none to read


class RecheckCadence(str, Enum):
    """How often the SLO agent re-checks a proposal while it waits for a person (agents/slo/recheck.py)."""

    HOURLY = "hourly"  # availability on under 24 hours of data, its target the agent's
    DAILY = "daily"  # everything else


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
    # Made on under 24 hours of data and no baseline (the server's or the SDK's); a card that loses it
    # doesn't get it back
    provisional: bool = True
    data_hours: float = 0.0  # hours of data behind the numbers
    rechecked_at: datetime | None = None  # the last daily re-check
    # The target before the last re-check, when it moved the target more than 5 %.
    previous_target: float | None = None
    risk: ProposalRisk = ProposalRisk.RISKY
    met_pct: float | None = None  # share of past hours within the target; None without a full hour
    # A person set the target (PATCH): re-checks refresh the evidence but keep it.
    target_edited: bool = False
    # A target the model proposed: the agent's own target for the same operation and type on the data
    # the card was made from, as its re-check works one out. The re-check keeps the model's target, and
    # its reasoning, while the agent's own on today's data hasn't moved more than 5 % from this
    # (``target_moved``) and the rules a new card's target meets would leave the model's as it is: until
    # the data move. None on the agent's own cards, and once a re-check gives a card the agent's own
    # target. Internal: the proposals API doesn't serve it (``exclude``).
    agent_target: float | None = Field(default=None, exclude=True)
    # Who wrote its reasoning: the agent's rules, or the model where its proposal stood (models/explanation.py).
    # A re-check that gives it the agent's own reasoning makes it the rules'. None: saved before this was kept.
    worded_by: WordedBy | None = None
    # Who last changed its status, and when: a person's username (accept, snooze,
    # dismiss, restore), or AGENT_DECIDER when the agent did (the daily re-check
    # bringing a snoozed proposal back). None until its status first changes.
    decided_by: str | None = None
    decided_at: datetime | None = None
    # The SLO its accept created (accept, accept-all); None otherwise.
    slo_id: str | None = None
    # Latency proposals only: the share of requests to be under the target, as on an SLO.
    latency_objective: float = DEFAULT_LATENCY_OBJECTIVE
    # The share of requests the proposed target counts as good (not failed, or under the threshold)
    # over the last observed_share_days days, counted from observed_share_from, which is later when
    # less is held. No SLO's correction windows are removed: the SLO an accept creates has none.
    # Refreshed by the daily re-check. None until read, and without requests.
    observed_share: float | None = None
    observed_share_from: datetime | None = None
    observed_share_days: int | None = None
    # Why it closed without a person deciding on it: status expired, "SLO removed".
    closed_reason: str | None = None

    # The budget left on what was observed, rounded down to a whole percent, as its reason says it.
    # Its observed share; availability has its baseline until it has one. None with neither.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def observed_budget_left(self) -> float | None:
        # A baseline of 0 is one nobody measured; a share of 0 is a threshold under every request.
        share = self.observed_share
        if share is None and self.slo_type == SloType.AVAILABILITY:
            share = self.observed_baseline or None
        return budget_left_rounded_down(share, self.objective)

    # What its accept would promise, as SloDefinition has them.
    @computed_field  # type: ignore[prop-decorator]
    @property
    def objective(self) -> float:
        return slo_objective(self.slo_type, self.proposed_target, self.latency_objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def threshold_ms(self) -> float | None:
        return slo_threshold_ms(self.slo_type, self.proposed_target)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def statement(self) -> str:
        return slo_statement(self.slo_type, self.proposed_target, self.objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def statement_short(self) -> str:
        return slo_statement_short(self.slo_type, self.proposed_target, self.objective)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def bad_noun(self) -> str:
        return slo_bad_noun(self.slo_type)


# decided_by on a proposal whose status the agent changed itself.
AGENT_DECIDER = "agent"


# ── Composite SLO Models ──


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


# ── Correction Window Models ──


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


# ── Status History & Insights Models ──


class SloSeriesBucket(BaseModel):
    """One bucket of an SLO's chart series."""

    start: datetime
    total: float  # sum of span sampling weights
    errors: float  # failed requests, whatever the SLO counts as bad
    bad: float  # what counts against this SLO: failed requests, or those over the threshold
    sli: float | None  # the share of good requests in the bucket; None without requests
    burn_rate: float | None  # bad ratio ÷ allowed ratio; None without requests
    p99_ms: float | None  # from the store's histograms, to read; None without requests


class SloSeries(BaseModel):
    """An SLO's chart series over a range (GET /api/slos/{id}/series)."""

    model_config = ConfigDict(populate_by_name=True)

    slo_id: str
    # What was counted: the requested start rounded down, and the requested end rounded up, to the
    # store's resolution (never past now). Whole hours for a range starting over 7 days ago. The first
    # bucket's start can be before from_: it counts from from_ on.
    from_: datetime = Field(alias="from")
    to: datetime
    step_seconds: int
    # The plan the read made, which a drill-down sends back to count what these buckets counted:
    # the resolution spans were floored to (60, or 3600 for a range starting over 7 days ago) and
    # the now it planned against.
    resolution_seconds: int
    as_of: datetime
    # How long a closed bucket can still take late spans (platform/drill.py's SETTLE): one that closed
    # less than this before as_of is settling, as a drill-down on it says, and a chart reads one with no
    # requests as not yet known, never as a gap.
    settle_seconds: int
    # When the SLO was last saved, as this read saw it: what's bad is today's definition, so a
    # later one means the buckets were counted by another.
    slo_updated_at: datetime | None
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
    # The plan the past points were read with, which a drill-down sends back: the store's
    # resolution, and the now the read planned against, which is the last point's ``at``.
    resolution_seconds: int
    as_of: datetime
    # Set when the store holds less than some point needs: those points are ``partial``.
    # When today's window is cut short this is that budget's covered_from.
    covered_from: datetime | None = None
    points: list[BudgetHistoryPoint]


class BudgetCounts(BaseModel):
    """Requests and bad requests over part of an SLO's window (sums of span sampling weights)."""

    total: float
    bad: float


class BudgetStepEntered(BudgetCounts):
    """What a burndown step brought into the window, correction windows kept, and how much of it they
    take out of the budget."""

    corrected_out: BudgetCounts


class BudgetStepPoint(BaseModel):
    """A burndown point with the window behind it: its counts, correction windows removed, and the bad
    requests they allow, total × (1 − objective)."""

    at: datetime
    budget_remaining: float | None  # as the budget history has it; None: no requests left to count
    total: float
    bad: float
    allowed_bad: float
    partial: bool  # the store doesn't hold all of the window: the counts are over what's held


class SloBudgetStep(BaseModel):
    """How the burndown came to its point at ``at`` (GET /api/slos/{id}/budget-step), from the budget
    history's reads made again as of its ``as_of``. For a past point, total and bad alike:
    after = before + (step − step.corrected_out) − leaving."""

    at: datetime
    as_of: datetime  # the budget history's
    window_days: int
    step_seconds: int
    last: bool  # the point as of now, GET /budget's figure
    before: BudgetStepPoint | None  # None for the first point
    after: BudgetStepPoint
    step: BudgetStepEntered  # over [at − step, at); the last point's from the point before it to as_of
    leaving: BudgetCounts | None  # over [at − step − W, at − W), clipped to what's held; None for the last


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
    # The plan the slices were read with: the now it planned against, the step the store used
    # and the resolution spans were floored to.
    as_of: datetime
    step_seconds: int
    resolution_seconds: int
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


# ── Target Update & Analyze Request Models ──


class SloTargetUpdate(BaseModel):
    # A fraction for availability, milliseconds for latency: the range depends on
    # the SLO's type, so PATCH /api/slos/{id} checks it as POST does.
    target: float = Field(..., gt=0, allow_inf_nan=False)
    reason: str = Field(..., min_length=5, max_length=500)
    window_days: int | None = Field(None)
    # A latency SLO's objective. None keeps what's saved; an availability SLO is a 422.
    objective: float | None = Field(None, allow_inf_nan=False)


class SloPreview(BaseModel):
    """What an unsaved definition would measure now (POST /api/slos/preview)."""

    objective: float
    threshold_ms: float | None
    statement: str
    statement_short: str
    has_data: bool
    # None without requests in the window: no budget to show, never a full one.
    budget_remaining: float | None
    status: str | None
    status_reason: str | None
    warming_up: bool = False
    low_traffic: bool = False
    sli: float | None = None
    bad: float | None = None
    total: float | None = None
    allowed_bad: float | None = None
    burn_rate: float | None = None
    exhaustion_hours: float | None = None
    covered_from: datetime | None = None
    # When warming up ends, as on the budget: "warnings start at 14:20 tomorrow".
    warming_up_until: datetime | None = None
    # The burn table's rows that would fire, most severe first.
    firing_rows: list[BurnWindow] = Field(default_factory=list)


class AnalyzeServiceRequest(BaseModel):
    service_name: str = Field(..., min_length=1, max_length=200)
