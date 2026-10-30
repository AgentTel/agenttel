"""SLO budgets and burn alerts, measured from the SLI series.

    measure_slos(tenant, slos, now)
        read_slos ──▶ SloReading per SLO (reads.py)
        window_budget ──▶ SloBudget (has_data False when nothing was served;
                          covered_from set when the store's history is shorter
                          than the window; warming_up under 24 h since the service's
                          first sighting or the store's start, never from retention;
                          sli, p99_ms, exhaustion_hours)
        window_alerts ──▶ multiwindow burn alerts, most severe first: a row fires when its
                          long window is fully held and both windows burn over the threshold,
                          warming up or not; the rows, firing_alert and the SLO agent's
                          alerts all agree
        slo_status ─────▶ budget.status + status_reason + firing_alert: one word
                          for every screen (status.py); the saved row keeps
                          status_since while the status holds
        burn_window_table ▶ budget.burn_windows: every row of the alert table, from
                          the same rows the alerts come from (availability SLOs)

Shared by the SLO agent (which saves the budgets each run), the Error Budget
agent and the SLO API, so all three agree on one budget. One SLO that can't be
read or computed is logged and has no entry, so its last saved budget stays; a
failure of every SLO is the store's, and stops the run.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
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
    latency_burn,
    needed_windows,
    shown_burn,
)
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to, to_utc

logger = logging.getLogger(__name__)

ALERT_WINDOWS = alert_windows(BURN_RATE_ALERT_WINDOWS)
# Under this much history a budget is "warming up" (#199): over minutes of data it
# swings, so it's shown but drives no zones, warnings or freezes. Burn alerts have their
# own guard: a row fires only when its long window is fully held.
WARMUP = timedelta(hours=24)


def window_budget(slo: SloDefinition, reading: SloReading) -> SloBudget:
    """An SLO's budget from the SLI series (runtime PR b2).

    Availability: errors over the SLO window (correction windows removed) ÷
    (requests × (1 − target)); the burn rate shown is the last hour's, None
    without requests in that hour. Latency keeps today's rule, p99 against the
    target, from the last hour's p99; in a quiet hour the budget keeps the most
    recent p99 read and the burn rate is None, as for availability. No requests in
    the window means no budget to report: ``has_data`` False, and nothing
    downstream may alert on it.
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

    p99 = _recent_p99(slo, reading)
    rate = latency_burn(p99, slo.target)
    if p99 is None or rate is None:
        return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False)
    current = latency_burn(reading.p99_by_window.get(CURRENT), slo.target)
    return SloBudget(
        slo_id=slo.id,
        budget_remaining=round(latency_budget_remaining(rate), 4),
        burn_rate=round(current, 4) if current is not None else None,
        p99_ms=round(p99, 2),
    )


def _recent_p99(slo: SloDefinition, reading: SloReading) -> float | None:
    """The most recent p99 read for a latency SLO: the last hour's, or in a quiet hour the
    shortest longer window's that has requests, up to the SLO's own. None without requests
    in the SLO window, or for a saved window that can't be read."""
    window = slo_window(slo)
    if window is None:
        return None
    readable = (w for w in sorted(reading.p99_by_window) if CURRENT <= w <= window)
    return next((p99 for w in readable if (p99 := reading.p99_by_window[w]) is not None), None)


def warm_up_start(first_seen: datetime | None, store_start: datetime | None) -> datetime | None:
    """When an SLO's history begins, for warming up: the later of the service's first sighting
    and the store's start. Never retention: a store that keeps a day of telemetry would
    keep a long-lived service warming up forever."""
    starts = [to_utc(t) for t in (first_seen, store_start) if t is not None]
    return max(starts) if starts else None


def covered_windows(reading: SloReading, first_seen: datetime | None, now: datetime) -> set[timedelta]:
    """The alert windows fully held: the store's read reached the window's start, and the
    service already existed then. Minutes of a new service aren't an hour's burn."""
    seen = to_utc(first_seen) if first_seen is not None else None
    covered = set()
    for window in {*reading.by_window, *reading.p99_by_window}:
        start = now - window
        read_from = reading.window_starts.get(window)
        if (read_from is None or read_from <= floor_to(start, MINUTE)) and (seen is None or seen <= start):
            covered.add(window)
    return covered


def window_alerts(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
) -> list[dict]:
    """Multiwindow burn alerts for an SLO from its reading, most severe first: the rows whose
    long window is in ``covered`` (None: all of them) and whose two windows burn over the
    threshold, warming up or not."""
    if not budget.has_data:
        return []
    table = ALERT_WINDOWS
    if slo.slo_type == SloType.AVAILABILITY:
        fired = burn_alerts(reading.by_window, slo.target, table, covered)
    else:
        # Latency: a window's burn is its p99 against the target.
        fired = []
        for row in table:
            long_burn = latency_burn(reading.p99_by_window.get(row.long), slo.target)
            short_burn = latency_burn(reading.p99_by_window.get(row.short), slo.target)
            if long_burn is None or short_burn is None or (covered is not None and row.long not in covered):
                continue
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


def burn_window_table(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
) -> list[BurnWindow] | None:
    """Every row of the alert table for an availability SLO, None for a latency SLO or
    no data. A row fires when the alert does: these are the rows ``window_alerts`` reads.
    A rate just under the threshold reads as under it."""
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
            firing=row.firing,
            covered=row.covered,
        )
        for row in burn_rows(reading.by_window, slo.target, ALERT_WINDOWS, covered)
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
    """Budget and burn alerts for the SLOs that could be measured, from the telemetry store.

    One that can't be read or computed is logged and has no entry, so it can't stop the
    others and callers keep its last saved budget. Raises ``TelemetryStoreUnavailableError``
    (or ``TelemetryQueryLimitError``) when no SLO can be read: callers keep the last saved
    budgets rather than report zero traffic.
    """
    from agenttel_server.platform.storage import storage

    now = now or datetime.now(timezone.utc)
    readings = await _readings(tenant_id, slos, now)
    first_seen = {s.name: s.first_seen for s in await storage.list_services()}
    store_start = getattr(telemetry_store, "started_at", None)
    statuses: dict[str, SloStatus] = {}
    for slo in slos:
        reading = readings.get(slo.id)
        if reading is None:  # _readings logged why
            continue
        try:
            statuses[slo.id] = _measured(slo, reading, first_seen.get(slo.service_name), store_start, now)
        except Exception:
            logger.warning("SLO %s could not be measured: its last budget stays", slo.id, exc_info=True)
    return statuses


async def _readings(tenant_id: str, slos: list[SloDefinition], now: datetime) -> dict[str, SloReading]:
    """Every SLO's reading in one batch. If that fails for any reason but the store being down,
    SLO by SLO, so an error that belongs to one SLO, or a read too costly for the store,
    loses only that SLO's reading. If that fails for every SLO, the error isn't any one
    SLO's: it's the store's, and saying "no data" would overwrite real budgets."""
    windows = needed_windows(ALERT_WINDOWS)
    try:
        return await read_slos(tenant_id, slos, now, windows)
    except TelemetryStoreUnavailableError:
        raise
    except TelemetryQueryLimitError:
        logger.warning("Reading %d SLOs together cost too much: reading them one by one", len(slos), exc_info=True)
    except Exception:
        logger.warning("Reading %d SLOs together failed: reading them one by one", len(slos), exc_info=True)
    readings: dict[str, SloReading] = {}
    over_limit = 0
    for slo in slos:
        try:
            readings.update(await read_slos(tenant_id, [slo], now, windows))
        except TelemetryStoreUnavailableError:
            raise
        except TelemetryQueryLimitError:
            over_limit += 1
            logger.warning("SLO %s costs too much to read: its last budget stays", slo.id, exc_info=True)
        except Exception:
            logger.warning("SLO %s could not be read: its last budget stays", slo.id, exc_info=True)
    if slos and not readings:
        if over_limit == len(slos):
            raise TelemetryQueryLimitError(f"All {len(slos)} SLOs cost too much to read")
        raise TelemetryStoreUnavailableError(f"None of {len(slos)} SLOs could be read")
    return readings


def _measured(
    slo: SloDefinition, reading: SloReading, first_seen: datetime | None, store_start: datetime | None, now: datetime,
) -> SloStatus:
    budget = window_budget(slo, reading)
    history_start = warm_up_start(first_seen, store_start)
    if budget.has_data and history_start is not None and history_start > now - WARMUP:
        budget = budget.model_copy(update={"warming_up": True, "warming_up_until": history_start + WARMUP})
    # The same rows for every reader of the alerts: firing flags, firing_alert, the agent.
    covered = covered_windows(reading, first_seen, now)
    alerts = window_alerts(slo, reading, budget, covered)
    status = slo_status(budget, alerts)
    budget = budget.model_copy(update={
        "status": status,
        "status_reason": status_reason(status, budget, alerts),
        "status_since": budget.computed_at,
        "firing_alert": alerts[0] if alerts else None,
        "burn_windows": burn_window_table(slo, reading, budget, covered),
    })
    return SloStatus(budget=budget, alerts=alerts, corrections_removed=reading.corrections_removed)


def status_reason(status: str, budget: SloBudget, alerts: list[dict]) -> str:
    """Why an SLO has its status, for the answer row's sentence."""
    return {
        "no_data": "no_requests",
        "warming_up": "warming_up",
        "breached": "budget_spent",
        "at_risk": "alert_firing" if alerts else "low_budget",
    }.get(status, "within_target")
