"""SLO budgets and burn alerts, measured from the SLI series.

    measure_slos(tenant, slos, now)
        read_slos ──▶ SloReading per SLO (reads.py)
        window_budget ──▶ SloBudget (has_data False under 5 requests, none included
                          (windows.enough_requests);
                          covered_from set when the store's history is shorter
                          than the window; warming_up under 24 h since its own start (the
                          SLO key's first request, never before the store began: the point
                          covered_from has, never its service's first sighting, never
                          retention); sli, bad, total, allowed_bad,
                          and a latency SLO's last-hour p99 to read)
        window_alerts ──▶ multiwindow burn alerts, most severe first: a row fires when its
                          long window is fully held (by the store, and by the key's own
                          traffic), both windows burn over the threshold and they hold
                          enough bad requests, warming up or not; the fastest row can
                          fire on a real outage after 15 minutes (windows.may_fire_early);
                          the rows, firing_alert and the SLO agent's alerts all agree
        _with_forecasts ▶ budget.exhaustion_hours: 0 once spent, and only while a row fires,
                          by walking the SLO's hourly counts forward at that row's burn and
                          volume (windows.WindowWalk). One read, batched, for firing SLOs only
        slo_status ─────▶ budget.status + status_reason + firing_alert: one word
                          for every screen (status.py), at_risk at or under the
                          line where the Error Budget agent's zone turns orange
                          for the SLO's service (its yellow line), read once per
                          call (zones.zone_book) and kept as
                          budget.at_risk_line; the saved row keeps
                          status_since while the status holds. No data with nothing
                          counted before corrections and spans its rule left out is
                          stopped_serving, not no_requests; some but under 5, too_few_requests
        burn_window_table ▶ budget.burn_windows: every row of the alert table, from
                          the same rows the alerts come from; burn_quiet reads them for
                          whether a severity's burn stopped, rather than went unmeasured

Every kind of SLO goes through this one path: what's bad comes from ``definition.sli_counts``,
and everything here reads ``slo.objective``, never a target that can be milliseconds.

Shared by the SLO agent (which saves the budgets each run), the Error Budget
agent and the SLO API, so all three agree on one budget. One SLO that can't be
read or computed is logged and has no entry, so its last saved budget stays and
the caller marks it stale; a failure of every SLO is the store's, and stops the run.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import BurnWindow, SloBudget, SloDefinition
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.reads import (
    FIRST_REQUEST_LOOKBACK,
    SloReading,
    first_requests,
    hourly_counts,
    own_start,
    read_slos,
    recent_volume,
    slo_key,
)
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.slo.windows import (
    MIN_LONG_BAD,
    Counts,
    SliCounts,
    WindowWalk,
    alert_windows,
    allowed_bad,
    bad_ratio,
    budget_minutes_remaining,
    budget_remaining,
    burn_alerts,
    burn_rate,
    burn_rows,
    can_fire,
    enough_requests,
    even_window,
    may_fire_early,
    needed_windows,
    shown_burn,
)
from agenttel_server.platform.slo.zones import ZoneLines, zone_book
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to, to_utc

logger = logging.getLogger(__name__)

ALERT_WINDOWS = alert_windows(BURN_RATE_ALERT_WINDOWS)
# Under this much of an SLO's own history a budget is "warming up": over minutes of data it
# swings, so it's shown but drives no zones, warnings or freezes. Burn alerts have their
# own guard: a row fires only when its long window is fully held.
WARMUP = timedelta(hours=24)
# Budget left under this, spent by too few bad requests to act on: drives no zone or freeze.
THIN_BUDGET = 0.5


def window_budget(slo: SloDefinition, reading: SloReading) -> SloBudget:
    """An SLO's budget from the SLI series: its bad requests over the SLO window
    (correction windows removed) ÷ (requests × (1 − objective)). The burn rate shown is the last
    hour's, None without requests in that hour. Fewer than MIN_REQUESTS requests in the window, none
    included, means no budget to report (``windows.enough_requests``): ``has_data`` False, and nothing
    downstream may alert on it.
    """
    objective = slo.objective
    window = reading.slo_window
    remaining = budget_remaining(window, objective) if enough_requests(window) else None
    # What its SLI counted, which a freeze resting on this budget records.
    counted = {
        "sli_set": reading.sli_set, "entry_lookback_days": reading.entry_lookback_days,
        "served_none_last_hour": reading.served_none_last_hour,
    }
    if remaining is None:
        return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False, **counted)
    current = burn_rate(reading.current, objective)
    minutes = budget_minutes_remaining(remaining, objective, slo.window_days) or 0.0
    bad = bad_ratio(window)
    return SloBudget(
        slo_id=slo.id,
        budget_remaining=round(remaining, 4),
        burn_rate=round(current, 4) if current is not None else None,
        budget_minutes_remaining=round(minutes, 2),
        covered_from=reading.covered_from,
        sli=round(1.0 - bad, 6) if bad is not None else None,
        bad=round(window.bad, 3),
        total=round(window.total, 3),
        allowed_bad=round(allowed_bad(window.total, objective), 3),
        p99_ms=round(reading.current_p99, 2) if reading.current_p99 is not None else None,
        low_traffic=0.0 < window.bad < MIN_LONG_BAD and remaining < THIN_BUDGET,
        **counted,
    )


def warm_up_start(
    first_request: datetime | None, store_start: datetime | None, cut: datetime | None,
) -> datetime | None:
    """When an SLO's warm-up starts: its own start (``reads.own_start``, the point its covered_from
    has), unless the store can't say that's when it began. ``cut``: where what the store can say of a
    key's past stops (``history_cut``); a first request within a day after it can't be told from an
    older key's, so nothing warms up. Never retention: a store keeping a day would keep a long-lived
    SLO warming up forever. A store's own start isn't a cut, as nothing came before it. An operation
    that stopped and came back keeps its first request, so it doesn't warm up again."""
    start = own_start(first_request, store_start)
    if start is None or cut is None or (store_start is not None and to_utc(store_start) >= cut):
        return start
    return start if start - WARMUP >= cut else None


async def history_cut(now: datetime) -> datetime:
    """Where what the store can say of a key's past stops, looking back from ``now``: how far back its
    first request is looked for, or later, where retention cuts the SLI series."""
    horizon = await telemetry_store.sli_retention_horizon(now=now)
    lookback = now - FIRST_REQUEST_LOOKBACK
    return max(lookback, to_utc(horizon)) if horizon is not None else lookback


async def warm_up_starts(tenant_id: str, slos: list[SloDefinition], now: datetime) -> dict[str, datetime | None]:
    """Each SLO's ``warm_up_start``, from one batched read of its key's first request: for what reads a
    range rather than a budget (the Report, a service's status bar), so they warm up as the budget does."""
    keys = list(dict.fromkeys(slo_key(slo) for slo in slos))
    if not keys:
        return {}
    found = await first_requests(tenant_id, keys, now)
    cut = await history_cut(now)
    store_start = getattr(telemetry_store, "started_at", None)
    return {slo.id: warm_up_start(found.get(slo_key(slo)), store_start, cut) for slo in slos}


def _read_reached(reading: SloReading, window: timedelta, now: datetime) -> bool:
    """Whether the store's read of this window reached the window's start."""
    read_from = reading.window_starts.get(window)
    return read_from is None or read_from <= floor_to(now - window, MINUTE)


def covered_windows(reading: SloReading, now: datetime) -> set[timedelta]:
    """The alert windows fully held: the store's read reached the window's start, and the SLO
    key's own traffic already existed then. Minutes of a new operation aren't an hour's burn,
    however old its service. A key with no first request known isn't covered."""
    first = reading.first_request
    covered = set()
    for window in reading.by_window:
        start = now - window
        if _read_reached(reading, window, now) and first is not None and to_utc(first) <= start:
            covered.add(window)
    return covered


def early_windows(slo: SloDefinition, reading: SloReading, covered: Collection[timedelta], now: datetime) -> set[timedelta]:
    """The fastest row, when its long window is only partly held and the outage is real
    (``may_fire_early``)."""
    row = ALERT_WINDOWS[0]
    if row.long in covered or reading.first_request is None:
        return set()
    held_from = max(to_utc(reading.first_request), reading.window_starts.get(row.long, now - row.long))
    return {row.long} if may_fire_early(row, reading.by_window.get(row.long), slo.objective, now - held_from) else set()


def window_alerts(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
) -> list[dict]:
    """Multiwindow burn alerts for an SLO from its reading, most severe first: the rows whose
    long window is in ``covered`` (None: all of them) or ``early``, whose two windows burn over
    the threshold and hold enough bad requests to act on, warming up or not."""
    if not budget.has_data:
        return []
    fired = burn_alerts(reading.by_window, slo.objective, ALERT_WINDOWS, covered, early)
    for alert in fired:
        alert["projected_exhaustion_hours"] = 0.0 if budget.budget_remaining <= 0 else None  # _with_forecasts
    return fired


def burn_window_table(
    slo: SloDefinition, reading: SloReading, budget: SloBudget, covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
) -> list[BurnWindow] | None:
    """Every row of the alert table, None with no data. A row fires when the alert does: these
    are the rows ``window_alerts`` reads. A rate just under the threshold reads as under it."""
    if not budget.has_data:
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
            can_fire=can_fire(row.window.threshold, slo.objective),
        )
        for row in burn_rows(reading.by_window, slo.objective, ALERT_WINDOWS, covered, early)
    ]


def clear_wait(severity: str) -> timedelta:
    """How much measured quiet time an open burn alert of ``severity`` counts before it clears, and how long a
    clear decided for it that never ran waits before it's decided again: the severity's shortest short window in
    ALERT_WINDOWS (critical 5 min, high 30 min, medium 2 h, the shorter of its two rows). A severity not in the
    table waits the longest of those."""
    shortest: dict[str, timedelta] = {}
    for row in ALERT_WINDOWS:
        shortest[row.severity] = min(shortest.get(row.severity, row.short), row.short)
    return shortest.get(severity, max(shortest.values()))


def clears_within(severity: str, rows: Iterable[BurnWindow] | None = None, held: timedelta | None = None) -> timedelta:
    """The longest a burn alert of ``severity`` stays open once nothing burns any more, while requests keep
    coming at the same rate: until no row of its SLO fires and its own rows are quiet (``cleared_burn_alerts``), then its wait (``clear_wait``).
    A row fires until the failed requests have left its short window. ``rows`` are the SLO's ``burn_windows``:

        a row of the severity, or one that fires ──▶ its short window counts
        one over its threshold in both windows,  ──▶ its short window counts if its long one is all held, given the
        its long one not all held yet                history ``held``, while the failures are still in the short one
                                                     and the alert is still open
        any other ─────────────────────────────────▶ doesn't: with nothing burning at a steady rate of requests, it won't start

    Without ``rows``, every row counts."""
    wait = clear_wait(severity)
    if rows is None:
        return max(row.short for row in ALERT_WINDOWS) + wait
    quiet_in = max(
        [row.short for row in ALERT_WINDOWS if row.severity == severity] or [row.short for row in ALERT_WINDOWS]
    )
    later: list[tuple[timedelta, timedelta]] = []  # when a row starts to fire, and its short window
    for row in rows:
        short = timedelta(minutes=row.short_window_minutes)
        if row.firing:
            quiet_in = max(quiet_in, short)
        elif not row.covered and row.enough_traffic and _over_threshold(row):
            starts_in = timedelta(hours=row.long_window_hours) - held if held is not None else timedelta(0)
            if starts_in <= short:
                later.append((starts_in, short))
    for starts_in, short in sorted(later):
        if starts_in <= quiet_in + wait:
            quiet_in = max(quiet_in, short)
    return quiet_in + wait


def _over_threshold(row: BurnWindow) -> bool:
    """Whether both of a row's windows were measured at its threshold or over."""
    return (
        row.long_burn_rate is not None and row.short_burn_rate is not None
        and min(row.long_burn_rate, row.short_burn_rate) >= row.threshold
    )


def burn_quiet(rows: Iterable[BurnWindow] | None, severities: Collection[str]) -> bool | None:
    """Whether the rows of ``severities`` in ``budget.burn_windows`` read quiet: True when every one was measured
    in both its windows and burns under its threshold in at least one of them, or over it in both on too few bad
    requests to fire (``enough_traffic``); False when one was measured over its threshold in both on enough of them;
    None ("No data") when there are no rows at all, or a row of them has a window with no requests and none is over.
    No severities: True. A row measured over its threshold wins over one without requests: medium with one row
    burning and the other without requests is burning.

    On a quiet route one bad request in ten can burn at any rate. A row over its threshold on that alone was
    measured, and couldn't have fired, so it doesn't hold an alert open either."""
    if rows is None:
        return None
    no_data = False
    for row in rows:
        if row.severity not in severities:
            continue
        if row.long_burn_rate is None or row.short_burn_rate is None:
            no_data = True
            continue
        if min(row.long_burn_rate, row.short_burn_rate) >= row.threshold and row.enough_traffic:
            return False
    return None if no_data else True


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
    now = now or datetime.now(timezone.utc)
    readings = await _readings(tenant_id, slos, now)
    store_start = getattr(telemetry_store, "started_at", None)
    cut = await history_cut(now)
    # The Error Budget agent's lines, a service's own included: at_risk where its zone turns orange.
    book = await zone_book(tenant_id)
    statuses: dict[str, SloStatus] = {}
    for slo in slos:
        reading = readings.get(slo.id)
        if reading is None:  # _readings logged why
            continue
        try:
            statuses[slo.id] = _measured(slo, reading, store_start, cut, now, book.lines(slo.service_name))
        except Exception:
            logger.warning("SLO %s could not be measured: its last budget stays", slo.id, exc_info=True)
    await _with_forecasts(tenant_id, slos, statuses, readings, now)
    return statuses


async def _with_forecasts(
    tenant_id: str, slos: list[SloDefinition], statuses: dict[str, SloStatus], readings: dict[str, SloReading], now: datetime,
) -> None:
    """When each firing SLO's budget runs out. One whose hours can't be read keeps its status, budget
    and alerts, since those are measured. Only the forecast is unread: this cycle's takes its window as
    even, and stays at the figure last saved where that's sooner, since the budget may have moved on
    from it and an even window can read long."""
    firing = [slo for slo in slos if (status := statuses.get(slo.id)) and status.alerts and status.budget.budget_remaining > 0]
    if not firing:
        return
    hours = await _hours_of(tenant_id, firing, now)
    saved: dict[str, SloBudget] = {}
    if any(slo.id not in hours for slo in firing):
        from agenttel_server.platform.storage import storage

        saved = await storage.get_all_slo_budgets()
    for slo in firing:
        status = statuses[slo.id]
        counted = hours.get(slo.id)
        kept = saved[slo.id].exhaustion_hours if counted is None and slo.id in saved else None
        if counted is None:
            logger.warning("SLO %s's forecast takes its window as even this cycle: its hours could not be read", slo.id)
        walk = (
            WindowWalk(readings[slo.id].slo_window, counted, slo.objective) if counted is not None
            else even_window(status.budget.budget_remaining, slo.window_days)
        )
        # Whichever is more: a short row in a daily trough, or just after a correction, is short of
        # traffic that will come back. A surge's own row isn't. A lasting drop, or a surge that has
        # ended, reads too soon until it leaves the week.
        usual = recent_volume(counted) if counted is not None else 0.0
        for alert in status.alerts:
            volume = max(_row_volume(alert, readings[slo.id], now), usual) if counted is not None else 1.0
            left = walk.hours_left(float(alert["long_burn_rate"]), volume)
            if kept:  # a saved 0 said spent, and this budget isn't
                left = min(left, kept) if left is not None else kept
            # It isn't spent yet, so it never rounds to the 0 that says it is.
            alert["projected_exhaustion_hours"] = max(round(left, 1), 0.1) if left is not None else None
        status.budget = status.budget.model_copy(update={
            "exhaustion_hours": status.alerts[0]["projected_exhaustion_hours"],
            "firing_alert": status.alerts[0],
        })


async def _hours_of(tenant_id: str, slos: list[SloDefinition], now: datetime) -> dict[str, list[Counts]]:
    """Every SLO's hours in one batch, or SLO by SLO if that fails, so one loses only its own."""
    try:
        return await hourly_counts(tenant_id, slos, now)
    except TelemetryStoreUnavailableError:
        # A store that has hung would take a read's whole timeout for each SLO, one after another.
        if not await _store_answers():
            logger.warning("The store isn't answering: no SLO's hours are read this cycle")
            return {}
        logger.warning("Reading %d SLOs' hours together failed on a healthy store: reading them one by one", len(slos), exc_info=True)
    except Exception:
        logger.warning("Reading %d SLOs' hours together failed: reading them one by one", len(slos), exc_info=True)
    found: dict[str, list[Counts]] = {}
    for slo in slos:
        try:
            found.update(await hourly_counts(tenant_id, [slo], now))
        except Exception:
            logger.warning("SLO %s's hours could not be read", slo.id, exc_info=True)
    return found


def _row_volume(alert: dict, reading: SloReading, now: datetime) -> float:
    """The requests an hour over a row's long window, or the part of it the key has been around for."""
    long = timedelta(hours=float(alert["long_window_hours"]))
    counts = reading.by_window.get(long)
    if counts is None:
        return 0.0
    held_from = reading.window_starts.get(long, now - long)
    if reading.first_request is not None:
        held_from = max(held_from, to_utc(reading.first_request))
    return counts.total / max((now - held_from).total_seconds() / 3600, 1 / 60)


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
    slo: SloDefinition, reading: SloReading, store_start: datetime | None, cut: datetime | None, now: datetime,
    lines: ZoneLines,
) -> SloStatus:
    budget = window_budget(slo, reading).model_copy(update={"at_risk_line": lines.at_risk_line})
    history_start = warm_up_start(reading.first_request, store_start, cut)
    if budget.has_data and history_start is not None and history_start > now - WARMUP:
        budget = budget.model_copy(update={"warming_up": True, "warming_up_until": history_start + WARMUP})
    # The same rows for every reader of the alerts: firing flags, firing_alert, the agent.
    covered = covered_windows(reading, now)
    early = early_windows(slo, reading, covered, now)
    alerts = window_alerts(slo, reading, budget, covered, early)
    status = slo_status(budget, alerts)
    budget = budget.model_copy(update={
        "status": status,
        "status_reason": slo.unmeasurable_reason or status_reason(
            status, budget, alerts, stopped_serving=reading.stopped_serving, window=reading.slo_window,
        ),
        "exhaustion_hours": 0.0 if budget.has_data and budget.budget_remaining <= 0 else None,  # and _with_forecasts
        "status_since": budget.computed_at,
        "firing_alert": alerts[0] if alerts else None,
        "burn_windows": burn_window_table(slo, reading, budget, covered, early),
    })
    return SloStatus(budget=budget, alerts=alerts, corrections_removed=reading.corrections_removed)


def status_reason(
    status: str, budget: SloBudget, alerts: list[dict], *, stopped_serving: bool = False,
    window: SliCounts | None = None,
) -> str:
    """Why an SLO has its status, for the answer row's sentence. No data with nothing counted in the
    window, before correction windows were removed, and spans its rule left out of it is an operation
    that stopped serving (``SloReading.stopped_serving``): it had deciding spans in the lookback and
    none in the window, and it still calls out. Its charts show those calls, so it isn't "no requests".
    One whose requests a correction covers served, so it's no_requests, as before. A ``window`` that
    held requests, but fewer than MIN_REQUESTS, is too_few_requests."""
    too_few = window is not None and window.total > 0 and not enough_requests(window)
    return {
        "no_data": "stopped_serving" if stopped_serving else "too_few_requests" if too_few else "no_requests",
        "warming_up": "warming_up",
        "breached": "budget_spent",
        "at_risk": "alert_firing" if alerts else "low_traffic" if budget.low_traffic else "low_budget",
    }.get(status, "within_target")
