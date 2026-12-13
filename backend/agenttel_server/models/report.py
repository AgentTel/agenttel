"""The Report over a range, built from SLOs (GET /api/report; platform/report.py).

Times are UTC. ``from``/``to`` is the range [from, to); "now" fields are about the time
of the read, whatever the range.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, model_serializer

from agenttel_server.models.slo import SloType

# An SLO over the range: met or missed its target, or not counted (warming_up, no_data).
SloResult = Literal["met", "missed", "warming_up", "no_data"]
# One UTC day's status by the status bars' slice rule (never replaced by warming_up).
DayStatus = Literal["healthy", "at_risk", "breached", "no_data"]
NoteCode = Literal[
    "alert_firing",  # still warming up, and a burn alert is firing now; at = None
    "first_span_after_range",  # the service's first span is after `to`; at = first_seen
    "needs_operation",  # a latency SLO on a whole service can't be measured; at = None
    "no_requests_since",  # no requests in the range; at = the last request before `from`, or None
    "target_changed",  # at = the first edit; previous_target = the target at `from`
    "window_changed",  # only the window changed; at, previous_window_days
    "first_span",  # the service was first seen inside the range; at = first_seen
    "no_requests_after",  # the last request in the range was 24 h or more before `to`
    "created_in_range",  # at = created_at
]


class ReportNote(BaseModel):
    """Why an SLO's row reads as it does; the UI writes the words. When several apply,
    the first in NoteCode's order wins. previous_target and previous_window_days are
    present only for target_changed and window_changed (previous_target is missing for
    agent edits recorded before it was)."""

    code: NoteCode
    at: datetime | None
    previous_target: float | None = None
    previous_objective: float | None = None
    previous_window_days: int | None = None

    @model_serializer(mode="wrap")
    def _leave_out_absent(self, handler: SerializerFunctionWrapHandler) -> Any:
        data = handler(self)
        for key in ("previous_target", "previous_objective", "previous_window_days"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class ReportDay(BaseModel):
    """One UTC calendar day of an SLO: its real status, and whether it was in the SLO's
    first 24 h of history (shown and counted, drawn as warming up)."""

    status: DayStatus
    warming_up: bool


class ReportSlo(BaseModel):
    """One SLO over the range (its measured span: [max(from, covered_from), to)), plus
    its status now from the saved budget."""

    slo_id: str
    service: str
    operation: str | None  # None: a service-wide SLO
    type: SloType
    target: float  # today's: availability a fraction (0.999), latency ms
    objective: float  # the share of requests it promises
    threshold_ms: float | None  # latency's target; None for availability
    statement: str  # "99% of requests under 300 ms"
    statement_short: str  # "99% under 300 ms"
    window_days: int
    created_at: datetime
    result: SloResult
    requests: float  # over the measured span, correction windows removed
    errors: float | None  # availability only
    bad: float | None  # what counted against it, correction windows removed
    sli: float | None  # 1 - bad/requests, 6 decimals: availability, or the share under the threshold
    p99_ms: float | None  # latency only: over the range, from the merged histogram
    unmeasurable_reason: str | None = None  # needs_operation: a latency SLO saved on a whole service
    budget_used_in_range: float | None  # share of the window budget at `to`
    budget_left_now: float | None  # the saved budget over the SLO's window
    # Where that budget's history starts when it's inside the window, so the budget covers this time to now, as
    # GET /api/slos's budget_covered_from; None: the whole window, or no budget now
    budget_covered_from: datetime | None = None
    sli_now: float | None  # the saved budget's share of good requests over the SLO's window: as of now, not the range
    status_now: str | None  # healthy, at_risk, breached, warming_up, no_data; None: removed
    status_since: datetime | None
    status_reason: str | None
    burn_rate_now: float | None
    p99_ms_now: float | None  # latency only: the saved budget's last-hour p99
    warming_up_until: datetime | None
    quiet_since: datetime | None  # the last request, when it was 24 h or more ago
    days: list[ReportDay]  # aligned with Report.days
    note: ReportNote | None
    # Now: its operation served nothing for 24 h or more while spans its SLI leaves out went on, and the
    # end of the last hour it served, the last hour its SLI counted; None when the store can't say.
    stopped_serving: bool = False
    last_served: datetime | None = None
    # Set when the SLO was removed after `from`: its counts stop at the last whole hour before
    # this, and what's about now (budget_left_now, status_now, burn_rate_now, p99_ms_now,
    # quiet_since...) is null.
    removed_at: datetime | None = None


class SloResults(BaseModel):
    """A service's SLOs in the range by result (SLOs created before `to`)."""

    met: int = 0
    missed: int = 0
    warming_up: int = 0
    no_data: int = 0


class ReportService(BaseModel):
    """A service's row: its summary over the range, as GET /api/services serves it, minus
    the health score, plus first_seen, quiet_since and slo_results. Its status,
    status_since and slo_counts are about now, over all its SLOs."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    status: str
    status_since: datetime | None
    from_: datetime = Field(alias="from")
    to: datetime
    window: str | None
    requests_per_second: float | None
    error_rate: float | None
    p50_ms: float | None
    p99_ms: float | None
    slo_counts: dict[str, int]
    pending_proposals: int
    first_seen: datetime | None
    last_seen: datetime | None
    quiet_since: datetime | None
    slo_results: SloResults


class NotCounted(BaseModel):
    """An SLO left out of met and missed, and why."""

    slo_id: str
    reason: Literal["warming_up", "no_data"]


class ProposalSubject(BaseModel):
    """Pending SLO proposals for one service, operation and type."""

    service: str
    operation: str
    type: SloType
    count: int


class ProposalCohort(BaseModel):
    """SLO proposals made in the range, by their status now (made = the sum)."""

    made: int = 0
    accepted: int = 0
    waiting: int = 0
    snoozed: int = 0
    dismissed: int = 0


class ReportSummary(BaseModel):
    slos: int  # = met + missed + len(not_counted)
    met: int
    missed: int
    not_counted: list[NotCounted]
    services: int
    pending_proposals: int  # now: every proposal waiting
    pending_proposal_subjects: list[ProposalSubject]  # the same, by service, operation and type
    pending_approvals: int  # now: agent requests waiting
    proposals: ProposalCohort


class Report(BaseModel):
    """The Report over [from, to)."""

    model_config = ConfigDict(populate_by_name=True)

    from_: datetime = Field(alias="from")
    to: datetime
    # The store's history start when it falls inside the range, else None.
    covered_from: datetime | None
    days: list[str]  # the UTC calendar days the range touches, YYYY-MM-DD
    summary: ReportSummary
    slos: list[ReportSlo]
    services: list[ReportService]
