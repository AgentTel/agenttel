"""SLO budgets and burn alerts, measured from the SLI series.

    measure_slos(tenant, slos, now)
        read_slos ──▶ SloReading per SLO (reads.py)
        window_budget ──▶ SloBudget (has_data False when nothing was served;
                          covered_from set when the store's history is shorter
                          than the window; warming_up under 24 h of history;
                          sli, p99_ms, exhaustion_hours)
        window_alerts ──▶ multiwindow burn alerts, most severe first; none while
                          warming up, so nothing fires: the rows, firing_alert and the
                          SLO agent's alerts all agree
        slo_status ─────▶ budget.status + status_reason + firing_alert: one word
                          for every screen (status.py); the saved row keeps
                          status_since while the status holds
        burn_window_table ▶ budget.burn_windows: every row of the alert table, from
                          the same rows the alerts come from (availability SLOs)

Shared by the SLO agent (which saves the budgets each run), the Error Budget
agent and the SLO API, so all three agree on one budget. One SLO that can't be
read or computed is logged and reads as "No data"; only the store being down
stops the whole run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import BurnWindow, SloBudget, SloDefinition, SloType
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.reads import CURRENT, SloReading, read_slos, slo_window
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.slo.windows import (
    alert_windows,
    budget_minutes_remaining,
    budget_remaining,
    burn_alerts,
    burn_rate,
    burn_rows,
    error_ratio,
    hours_until_exhausted,
    latency_budget_remaining,
    needed_windows,
    shown_burn,
)
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)

logger = logging.getLogger(__name__)

ALERT_WINDOWS = alert_windows(BURN_RATE_ALERT_WINDOWS)
# Under this much history a budget is "warming up" (#199): over minutes of data it
# swings, so it's shown but drives no zones, warnings, freezes or burn alerts.
WARMUP = timedelta(hours=24)


def window_budget(slo: SloDefinition, reading: SloReading) -> SloBudget:
    """An SLO's budget from the SLI series (runtime PR b2).

    Availability: errors over the SLO window (correction windows removed) ÷
    (requests × (1 − target)); the burn rate shown is the last hour's, None
    without requests in that hour. Latency keeps today's rule, p99 against the
    target, from the last hour's p99. No requests in the window means no budget
    to report: ``has_data`` False, and nothing downstream may alert on it.
    """
    if slo.slo_type == SloType.AVAILABILITY:
        remaining = budget_remaining(reading.slo_window, slo.target)
        if remaining is None:
            return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False)
        current = burn_rate(reading.current, slo.target)
        minutes = budget_minutes_remaining(remaining, slo.target, slo.window_days) or 0.0
        errors = error_ratio(reading.slo_window)
        exhaustion = hours_until_exhausted(remaining, current, slo.window_days)
        return SloBudget(
            slo_id=slo.id,
            budget_remaining=round(remaining, 4),
            burn_rate=round(current, 4) if current is not None else None,
            budget_minutes_remaining=round(minutes, 2),
            covered_from=reading.covered_from,
            sli=round(1.0 - errors, 6) if errors is not None else None,
            exhaustion_hours=round(exhaustion, 1) if exhaustion is not None else None,
        )

    p99 = reading.p99_by_window.get(CURRENT)
    if p99 is None or slo.target <= 0:
        return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False)
    rate = p99 / slo.target
    remaining = latency_budget_remaining(rate)
    return SloBudget(
        slo_id=slo.id, budget_remaining=round(remaining, 4), burn_rate=round(rate, 4), p99_ms=round(p99, 2),
    )


def _history_start(slo: SloDefinition, reading: SloReading, first_seen: datetime | None, now: datetime) -> datetime:
    """When the SLO's history begins: the later of the store's coverage and the
    service's first sighting (a new service on an old install warms up too)."""
    start = reading.covered_from or now - (slo_window(slo) or timedelta(0))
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


def burn_window_table(slo: SloDefinition, reading: SloReading, budget: SloBudget) -> list[BurnWindow] | None:
    """Every row of the alert table for an availability SLO, None for a latency SLO or
    no data. A row fires when the alert does: these are the rows ``window_alerts`` reads,
    and nothing fires while warming up. A rate just under the threshold reads as under it."""
    if slo.slo_type != SloType.AVAILABILITY or not budget.has_data:
        return None
    window = timedelta(days=slo.window_days)
    return [
        BurnWindow(
            severity=row.window.severity,
            long_window_hours=row.window.long.total_seconds() / 3600,
            short_window_minutes=row.window.short.total_seconds() / 60,
            threshold=row.window.threshold,
            # At 30 days this is the table's own 2, 5, 10 and 10 %; a shorter window spends more.
            budget_consumed_pct=round(row.window.threshold * (row.window.long / window) * 100, 2),
            long_burn_rate=shown_burn(row.long_burn, row.window.threshold),
            short_burn_rate=shown_burn(row.short_burn, row.window.threshold),
            firing=row.firing and not budget.warming_up,
        )
        for row in burn_rows(reading.by_window, slo.target, ALERT_WINDOWS)
    ]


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

    Every SLO gets an entry. One that can't be read or computed is logged and reads as "No
    data", so it can't stop the others. Raises ``TelemetryStoreUnavailableError`` when the
    store can't answer: callers keep the last saved budgets rather than report zero traffic.
    """
    from agenttel_server.platform.storage import storage

    now = now or datetime.now(timezone.utc)
    readings = await _readings(tenant_id, slos, now)
    first_seen = {s.name: s.first_seen for s in await storage.list_services()}
    statuses: dict[str, SloStatus] = {}
    for slo in slos:
        reading = readings.get(slo.id)
        if reading is None:  # _readings logged why
            statuses[slo.id] = _unmeasured(slo)
            continue
        try:
            statuses[slo.id] = _measured(slo, reading, first_seen.get(slo.service_name), now)
        except Exception:
            logger.warning("SLO %s could not be measured: reads as no data", slo.id, exc_info=True)
            statuses[slo.id] = _unmeasured(slo)
    return statuses


async def _readings(tenant_id: str, slos: list[SloDefinition], now: datetime) -> dict[str, SloReading]:
    """Every SLO's reading in one batch. If that fails for any reason but the store, SLO by
    SLO, so that one bad SLO loses only its own reading."""
    windows = needed_windows(ALERT_WINDOWS)
    try:
        return await read_slos(tenant_id, slos, now, windows)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        raise
    except Exception:
        logger.warning("Reading %d SLOs together failed: reading them one by one", len(slos), exc_info=True)
    readings: dict[str, SloReading] = {}
    for slo in slos:
        try:
            readings.update(await read_slos(tenant_id, [slo], now, windows))
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            raise
        except Exception:
            logger.warning("SLO %s could not be read: reads as no data", slo.id, exc_info=True)
    return readings


def _measured(slo: SloDefinition, reading: SloReading, first_seen: datetime | None, now: datetime) -> SloStatus:
    budget = window_budget(slo, reading)
    history_start = _history_start(slo, reading, first_seen, now)
    if budget.has_data and history_start > now - WARMUP:
        budget = budget.model_copy(update={"warming_up": True, "warming_up_until": history_start + WARMUP})
    # Nothing fires while warming up: the same rule for every reader of the alerts.
    alerts = [] if budget.warming_up else window_alerts(slo, reading, budget)
    status = slo_status(budget, alerts)
    budget = budget.model_copy(update={
        "status": status,
        "status_reason": status_reason(status, budget, alerts),
        "status_since": budget.computed_at,
        "firing_alert": alerts[0] if alerts else None,
        "burn_windows": burn_window_table(slo, reading, budget),
    })
    return SloStatus(budget=budget, alerts=alerts, corrections_removed=reading.corrections_removed)


def _unmeasured(slo: SloDefinition) -> SloStatus:
    budget = SloBudget(slo_id=slo.id, budget_remaining=1.0, has_data=False)
    status = slo_status(budget)
    return SloStatus(
        budget=budget.model_copy(update={"status": status, "status_reason": status_reason(status, budget, [])}),
        alerts=[],
    )


def status_reason(status: str, budget: SloBudget, alerts: list[dict]) -> str:
    """Why an SLO has its status, for the answer row's sentence."""
    return {
        "no_data": "no_requests",
        "warming_up": "warming_up",
        "breached": "budget_spent",
        "at_risk": "alert_firing" if alerts else "low_budget",
    }.get(status, "within_target")
