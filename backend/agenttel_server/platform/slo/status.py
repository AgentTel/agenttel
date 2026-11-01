"""One status vocabulary for SLOs and services, served by the API (UX pass, 27 Oct).

    healthy ── at_risk ── breached      plus warming_up and no_data (and a service's no_slo)

An SLO now:   no_data     no requests in the window
              warming_up  under 24 h of history (#199), unless a burn alert is firing
              breached    the budget is spent
              at_risk     a burn alert is firing, or under LOW_BUDGET of the budget is left
              healthy     otherwise
              stale       its last measurement failed and it read healthy or warming_up: not
                          known to be either (a known breach or risk keeps its word)
A slice of history, by its burn: up to 1x healthy, up to BREACHED_BURN at_risk, above it
breached; a latency slice by p99 against the target: over it at_risk, at twice it breached
(the latency budget is spent at 2x, as in measure.window_budget).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from agenttel_server.models.slo import SloBudget
from agenttel_server.platform.slo.windows import SliCounts, burn_rate, latency_burn

LOW_BUDGET = 0.20
BREACHED_BURN = 10.0
# Worst first: a service shows its worst SLO's status.
SEVERITY = ("breached", "at_risk", "stale", "healthy", "warming_up", "no_data")
# The statuses a failed measurement can't vouch for.
STALE_OVER = ("healthy", "warming_up")


def slo_status(budget: SloBudget, alerts: Sequence[object] = ()) -> str:
    """An SLO's status now, from its budget and its firing burn alerts."""
    if not budget.has_data:
        return "no_data"
    if budget.warming_up:
        # The budget's own zones wait for its history; an alert firing doesn't.
        return "at_risk" if alerts else "warming_up"
    if budget.budget_remaining <= 0:
        return "breached"
    if alerts or budget.budget_remaining < LOW_BUDGET:
        return "at_risk"
    return "healthy"


def slice_status(counts: SliCounts, target: float) -> str:
    """An availability SLO's status over one slice of history, from its burn rate."""
    rate = burn_rate(counts, target)
    if rate is None:
        return "no_data"
    if rate <= 1.0:
        return "healthy"
    return "at_risk" if rate <= BREACHED_BURN else "breached"


def latency_slice_status(p99_ms: float | None, target_ms: float) -> str:
    """A latency SLO's status over one slice of history, from its p99."""
    ratio = latency_burn(p99_ms, target_ms)
    if ratio is None:
        return "no_data"
    if ratio <= 1.0:
        return "healthy"
    return "at_risk" if ratio < 2.0 else "breached"


def worst(statuses: Iterable[str]) -> str | None:
    """The worst of some statuses (SEVERITY order), or None when there are none."""
    ranked = [s for s in statuses if s in SEVERITY]
    return min(ranked, key=SEVERITY.index) if ranked else None
