"""SLO budgets and burn alerts, measured from the SLI series.

    measure_slos(tenant, slos, now)
        read_slos ──▶ SloReading per SLO (reads.py)
        window_budget ──▶ SloBudget (has_data False when nothing was served;
                          covered_from set when the store's history is shorter
                          than the window; warming_up under 24 h since the SLO key's own
                          first request, the service's first sighting or the store's start,
                          never from retention; sli, p99_ms, exhaustion_hours)
        window_alerts ──▶ multiwindow burn alerts, most severe first: a row fires when its
                          long window is fully held (by the store, and by the key's own
                          traffic), both windows burn over the threshold and they hold
                          enough failed requests, warming up or not; the fastest row can
                          fire on a real outage after 15 minutes (windows.may_fire_early);
                          the rows, firing_alert and the SLO agent's alerts all agree
        slo_status ─────▶ budget.status + status_reason + firing_alert: one word
                          for every screen (status.py); the saved row keeps
                          status_since while the status holds
        burn_window_table ▶ budget.burn_windows: every row of the alert table, from
                          the same rows the alerts come from (availability SLOs)

Shared by the SLO agent (which saves the budgets each run), the Error Budget
agent and the SLO API, so all three agree on one budget. One SLO that can't be
read or computed is logged and has no entry, so its last saved budget stays and
the caller marks it stale; a failure of every SLO is the store's, and stops the run.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import BurnWindow, SloBudget, SloDefinition, SloType
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.reads import CURRENT, SloReading, read_slos
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.slo.windows import (
    MIN_LONG_ERRORS,
    MIN_LONG_LATENCY_REQUESTS,
    MIN_SHORT_LATENCY_REQUESTS,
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
    may_fire_early,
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
# Budget left under this, spent by too few failures to act on: drives no zone or freeze.
THIN_BUDGET = 0.5


def window_budget(slo: SloDefinition, reading: SloReading) -> SloBudget:
    """An SLO's budget from the SLI series (runtime PR b2).

    Availability: errors over the SLO window (correction windows removed) ÷
    (requests × (1 − target)); the burn rate shown is the last hour's, None
    without requests in that hour. Latency keeps today's rule, p99 against the
    target, from the last hour's p99; in a quiet hour the budget keeps the p99 of the
    most recent hour with requests and says when (``p99_at``), and the burn rate is None,
    as for availability. No requests in the availability window, or in the last 72 hours
    for latency, means no budget to report: ``has_data`` False, and nothing downstream
    may alert on it.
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
            low_traffic=(
                0.0 < reading.slo_window.errors < MIN_LONG_ERRORS and remaining < THIN_BUDGET
            ),
        )

    current_p99 = reading.p99_by_window.get(CURRENT)
    p99 = current_p99 if current_p99 is not None else reading.recent_p99
    rate = latency_burn(p99, slo.target)
    if p99 is None or rate is None:
        return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False)
    current = latency_burn(current_p99, slo.target)
    remaining = latency_budget_remaining(rate)
    return SloBudget(
        slo_id=slo.id,
        budget_remaining=round(remaining, 4),
        burn_rate=round(current, 4) if current is not None else None,
        p99_ms=round(p99, 2),
        p99_at=reading.recent_p99_at if current_p99 is None else None,
        low_traffic=current_p99 is not None and remaining < 1.0 and reading.current.total < MIN_LONG_LATENCY_REQUESTS,
    )


def warm_up_start(
    first_seen: datetime | None, store_start: datetime | None, first_request: datetime | None = None,
) -> datetime | None:
    """When an SLO's history begins, for warming up: the latest of the service's first sighting,
    the store's start and, when known, the SLO key's own first request. Never retention: a
    store that keeps a day of telemetry would keep a long-lived service warming up forever."""
    starts = [to_utc(t) for t in (first_seen, store_start, first_request) if t is not None]
    return max(starts) if starts else None


def _read_reached(reading: SloReading, window: timedelta, now: datetime) -> bool:
    """Whether the store's read of this window reached the window's start."""
    read_from = reading.window_starts.get(window)
    return read_from is None or read_from <= floor_to(now - window, MINUTE)


def covered_windows(reading: SloReading, first_seen: datetime | None, now: datetime) -> set[timedelta]:
    """The alert windows fully held: the store's read reached the window's start, and the SLO
    key's own traffic and the service already existed then. Minutes of a new operation aren't
    an hour's burn, however old its service. A key with no first request known isn't covered."""
    seen = to_utc(first_seen) if first_seen is not None else None
    first = reading.first_request
    covered = set()
    for window in {*reading.by_window, *reading.p99_by_window}:
        start = now - window
        if (
            _read_reached(reading, window, now)
            and first is not None and to_utc(first) <= start
            and (seen is None or seen <= start)
        ):
            covered.add(window)
    return covered


def early_windows(slo: SloDefinition, reading: SloReading, covered: Collection[timedelta], now: datetime) -> set[timedelta]:
    """The fastest row, when its long window is only partly held and the outage is real
    (``may_fire_early``). Availability only: a p99 over part of a window has no budget spent."""
    row = ALERT_WINDOWS[0]
    if slo.slo_type != SloType.AVAILABILITY or row.long in covered or reading.first_request is None:
        return set()
    held_from = max(to_utc(reading.first_request), reading.window_starts.get(row.long, now - row.long))
    return {row.long} if may_fire_early(row, reading.by_window.get(row.long), slo.target, now - held_from) else set()


def window_alerts(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
) -> list[dict]:
    """Multiwindow burn alerts for an SLO from its reading, most severe first: the rows whose
    long window is in ``covered`` (None: all of them) or ``early``, whose two windows burn over
    the threshold and hold enough requests to act on, warming up or not."""
    if not budget.has_data:
        return []
    table = ALERT_WINDOWS
    if slo.slo_type == SloType.AVAILABILITY:
        fired = burn_alerts(reading.by_window, slo.target, table, covered, early)
    else:
        # Latency: a window's burn is its p99 against the target.
        fired = []
        for row in table:
            long_burn = latency_burn(reading.p99_by_window.get(row.long), slo.target)
            short_burn = latency_burn(reading.p99_by_window.get(row.short), slo.target)
            if long_burn is None or short_burn is None or (covered is not None and row.long not in covered):
                continue
            if not _enough_latency_requests(reading, row.long, row.short):
                continue
            if long_burn >= row.threshold and short_burn >= row.threshold:
                fired.append({
                    "severity": row.severity, "threshold": row.threshold,
                    "long_window_hours": row.long.total_seconds() / 3600,
                    "short_window_minutes": row.short.total_seconds() / 60,
                    "long_burn_rate": long_burn, "short_burn_rate": short_burn,
                    "covered": True,
                })
    for alert in fired:
        hours = hours_until_exhausted(budget.budget_remaining, float(alert["long_burn_rate"]), slo.window_days)
        alert["projected_exhaustion_hours"] = round(hours, 1) if hours is not None else None
    return fired


def _enough_latency_requests(reading: SloReading, long: timedelta, short: timedelta) -> bool:
    """Whether a latency row's windows hold enough requests for a p99 to mean anything."""
    long_counts, short_counts = reading.by_window.get(long), reading.by_window.get(short)
    return (
        long_counts is not None and short_counts is not None
        and long_counts.total >= MIN_LONG_LATENCY_REQUESTS and short_counts.total >= MIN_SHORT_LATENCY_REQUESTS
    )


def burn_window_table(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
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
            enough_traffic=row.enough_traffic,
        )
        for row in burn_rows(reading.by_window, slo.target, ALERT_WINDOWS, covered, early)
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
    """Every SLO's reading in one batch. If that fails for any reason but the store really being
    down (it answers its health check), SLO by SLO, so an error that belongs to one SLO, even
    one a store can only report as "can't answer", or a read too costly for the store, loses
    only that SLO's reading. If that fails for every SLO, the error isn't any one SLO's: it's
    the store's, and saying "no data" would overwrite real budgets."""
    windows = needed_windows(ALERT_WINDOWS)
    try:
        return await read_slos(tenant_id, slos, now, windows)
    except TelemetryStoreUnavailableError:
        if not await _store_answers():
            raise
        logger.warning("Reading %d SLOs together failed on a healthy store: reading them one by one", len(slos), exc_info=True)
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
            if not await _store_answers():
                raise
            logger.warning("SLO %s could not be read on a healthy store: its last budget stays", slo.id, exc_info=True)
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


async def _store_answers() -> bool:
    try:
        return (await telemetry_store.health()).ok
    except Exception:
        logger.warning("The telemetry store's health check failed", exc_info=True)
        return False


def _measured(
    slo: SloDefinition, reading: SloReading, first_seen: datetime | None, store_start: datetime | None, now: datetime,
) -> SloStatus:
    budget = window_budget(slo, reading)
    # A store holding under a day can't show a key's first day, so says nothing about it.
    own_start = reading.first_request if _read_reached(reading, WARMUP, now) else None
    history_start = warm_up_start(first_seen, store_start, own_start)
    if budget.has_data and history_start is not None and history_start > now - WARMUP:
        budget = budget.model_copy(update={"warming_up": True, "warming_up_until": history_start + WARMUP})
    # The same rows for every reader of the alerts: firing flags, firing_alert, the agent.
    covered = covered_windows(reading, first_seen, now)
    early = early_windows(slo, reading, covered, now)
    alerts = window_alerts(slo, reading, budget, covered, early)
    status = slo_status(budget, alerts)
    budget = budget.model_copy(update={
        "status": status,
        "status_reason": status_reason(status, budget, alerts),
        "status_since": budget.computed_at,
        "firing_alert": alerts[0] if alerts else None,
        "burn_windows": burn_window_table(slo, reading, budget, covered, early),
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
