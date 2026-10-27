"""SLO budgets and burn alerts, measured from the SLI series.

    measure_slos(tenant, slos, now)
        read_slos ──▶ SloReading per SLO (reads.py)
        window_budget ──▶ SloBudget (has_data False when nothing was served;
                          covered_from set when the store's history is shorter
                          than the window; warming_up under 24 h of history)
        window_alerts ──▶ multiwindow burn alerts, most severe first

Shared by the SLO agent (which saves the budgets each run), the Error Budget
agent and the SLO API, so all three agree on one budget.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.reads import CURRENT, SloReading, read_slos
from agenttel_server.platform.slo.windows import (
    alert_windows,
    budget_minutes_remaining,
    budget_remaining,
    burn_alerts,
    burn_rate,
    hours_until_exhausted,
    latency_budget_remaining,
    needed_windows,
)

ALERT_WINDOWS = alert_windows(BURN_RATE_ALERT_WINDOWS)
# Under this much history a budget is "warming up" (#199): over minutes of data it
# swings, so it's shown but drives no zones, warnings or freezes.
WARMUP = timedelta(hours=24)


def window_budget(slo: SloDefinition, reading: SloReading) -> SloBudget:
    """An SLO's budget from the SLI series (runtime PR b2).

    Availability: errors over the SLO window (correction windows removed) ÷
    (requests × (1 − target)); the burn rate shown is the last hour's. Latency
    keeps today's rule, p99 against the target, from the last hour's p99.
    No requests in the window means no budget to report: ``has_data`` False,
    and nothing downstream may alert on it.
    """
    if slo.slo_type == SloType.AVAILABILITY:
        remaining = budget_remaining(reading.slo_window, slo.target)
        if remaining is None:
            return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=0.0, has_data=False)
        current = burn_rate(reading.current, slo.target)
        minutes = budget_minutes_remaining(remaining, slo.target, slo.window_days) or 0.0
        return SloBudget(
            slo_id=slo.id,
            budget_remaining=round(remaining, 4),
            burn_rate=round(current or 0.0, 4),
            budget_minutes_remaining=round(minutes, 2),
            covered_from=reading.covered_from,
        )

    p99 = reading.p99_by_window.get(CURRENT)
    if p99 is None or slo.target <= 0:
        return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=0.0, has_data=False)
    rate = p99 / slo.target
    remaining = latency_budget_remaining(rate)
    return SloBudget(slo_id=slo.id, budget_remaining=round(remaining, 4), burn_rate=round(rate, 4))


def _history_start(slo: SloDefinition, reading: SloReading, first_seen: datetime | None, now: datetime) -> datetime:
    """When the SLO's history begins: the later of the store's coverage and the
    service's first sighting (a new service on an old install warms up too)."""
    start = reading.covered_from or now - timedelta(days=slo.window_days)
    if first_seen is not None:
        seen = first_seen if first_seen.tzinfo else first_seen.replace(tzinfo=timezone.utc)
        start = max(start, seen)
    return start


def window_alerts(slo: SloDefinition, reading: SloReading, budget: SloBudget) -> list[dict]:
    """Multiwindow burn alerts for an SLO from its reading, most severe first."""
    if not budget.has_data:
        return []
    table = ALERT_WINDOWS
    if slo.slo_type == SloType.AVAILABILITY:
        fired = burn_alerts(reading.by_window, slo.target, table)
    else:
        # Latency: a window's burn is its p99 against the target.
        fired = []
        for row in table:
            long_p99 = reading.p99_by_window.get(row.long)
            short_p99 = reading.p99_by_window.get(row.short)
            if long_p99 is None or short_p99 is None or slo.target <= 0:
                continue
            long_burn, short_burn = long_p99 / slo.target, short_p99 / slo.target
            if long_burn >= row.threshold and short_burn >= row.threshold:
                fired.append({
                    "severity": row.severity, "threshold": row.threshold,
                    "long_window_hours": row.long.total_seconds() / 3600,
                    "short_window_minutes": row.short.total_seconds() / 60,
                    "long_burn_rate": long_burn, "short_burn_rate": short_burn,
                })
    for alert in fired:
        hours = hours_until_exhausted(budget.budget_remaining, float(alert["long_burn_rate"]), slo.window_days)
        alert["projected_exhaustion_hours"] = round(hours, 1) if hours is not None else None
    return fired


@dataclass
class SloStatus:
    """An SLO's budget and burn alerts as of one read."""

    budget: SloBudget
    alerts: list[dict]
    corrections_removed: int = 0

    @property
    def covered_from(self) -> datetime | None:
        """See ``SloBudget.covered_from``."""
        return self.budget.covered_from


async def measure_slos(
    tenant_id: str, slos: list[SloDefinition], now: datetime | None = None,
) -> dict[str, SloStatus]:
    """Budget and burn alerts for every SLO, from the telemetry store.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer:
    callers keep the last saved budgets rather than report zero traffic.
    """
    from agenttel_server.platform.storage import storage

    now = now or datetime.now(timezone.utc)
    readings = await read_slos(tenant_id, slos, now, needed_windows(ALERT_WINDOWS))
    first_seen = {s.name: s.first_seen for s in await storage.list_services()}
    statuses: dict[str, SloStatus] = {}
    for slo in slos:
        reading = readings[slo.id]
        budget = window_budget(slo, reading)
        if budget.has_data and _history_start(slo, reading, first_seen.get(slo.service_name), now) > now - WARMUP:
            budget = budget.model_copy(update={"warming_up": True})
        statuses[slo.id] = SloStatus(
            budget=budget,
            alerts=window_alerts(slo, reading, budget),
            corrections_removed=reading.corrections_removed,
        )
    return statuses
