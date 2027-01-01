"""One status vocabulary for SLOs and services, served by the API.

    healthy ── at_risk ── breached      plus warming_up and no_data (and a service's no_slo)

An SLO now:   no_data     fewer than 5 requests in the window (none, or too few to measure)
              warming_up  under 24 h of history, unless a burn alert is firing
              breached    the budget is spent, by enough bad requests to act on
              at_risk     a burn alert is firing, its budget left is at or under the Error Budget
                          agent's yellow line (at_risk_line: 25% by default, a service's own where
                          it has one, its green line where that's lower), where the agent's zone
                          turns orange, or it's
                          spent by too few bad requests to call it breached (budget.low_traffic)
              healthy     otherwise
              stale       its last measurement failed and it read healthy or warming_up: not
                          known to be either (a known breach or risk keeps its word)
A slice of history, by its burn: up to 1x healthy, up to the cut-off at_risk, above it breached. The
cut-off is BREACHED_BURN, or half a full outage's burn where that's lower: at 90% an outage burns
at 10x at most. And as for the status now, a slice can't read breached on too few bad requests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence

from agenttel_server.models.slo import SloBudget
from agenttel_server.platform.slo.windows import MIN_LONG_BAD, SliCounts, burn_rate
from agenttel_server.platform.slo.zones import DEFAULT_LINES

BREACHED_BURN = 10.0
# Worst first: a service shows its worst SLO's status.
SEVERITY = ("breached", "at_risk", "stale", "healthy", "warming_up", "no_data")
# The statuses a failed measurement can't vouch for.
STALE_OVER = ("healthy", "warming_up")


def at_risk_line(budget: SloBudget) -> float:
    """The budget left at or under which an SLO is at risk: where its service's zone turns orange
    (zones.ZoneLines.at_risk_line) as of its measurement, or the default line on a budget measured without one."""
    return budget.at_risk_line if budget.at_risk_line is not None else DEFAULT_LINES.at_risk_line


def slo_status(budget: SloBudget, alerts: Sequence[object] = ()) -> str:
    """An SLO's status now, from its budget, the line it was measured against and its firing burn alerts."""
    if not budget.has_data:
        return "no_data"
    if budget.warming_up:
        # The budget's own zones wait for its history; an alert firing doesn't.
        return "at_risk" if alerts else "warming_up"
    if budget.budget_remaining <= 0:
        return "at_risk" if budget.low_traffic else "breached"
    if alerts or budget.budget_remaining <= at_risk_line(budget):
        return "at_risk"
    return "healthy"


def slice_status(counts: SliCounts, objective: float) -> str:
    """An SLO's status over one slice of history, from its burn rate."""
    rate = burn_rate(counts, objective)
    if rate is None:
        return "no_data"
    if rate <= 1.0:
        return "healthy"
    if rate <= min(BREACHED_BURN, 0.5 / (1.0 - objective)) or counts.bad < MIN_LONG_BAD:
        return "at_risk"
    return "breached"


def burn_severity(firing_alert: Mapping[str, object] | None, burn: float | None) -> str:
    """How a tool should rate a budget's burn. Only a firing row goes over medium: it has held windows
    and enough bad requests behind it, and one slow request in a quiet hour can burn at any rate."""
    if firing_alert:
        severity = str(firing_alert.get("severity", "medium"))
        return severity if severity in ("critical", "high") else "medium"
    return "medium" if burn is not None and burn > 1.0 else "info"


def worst(statuses: Iterable[str]) -> str | None:
    """The worst of some statuses (SEVERITY order), or None when there are none."""
    ranked = [s for s in statuses if s in SEVERITY]
    return min(ranked, key=SEVERITY.index) if ranked else None
