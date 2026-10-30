"""Reading SLO windows and burn series from the telemetry store.

The SLO and Error Budget agents, and the SLO API, read the SLI series only
through these helpers (runtime spec §5.3). They batch every SLO of a tenant
into as few store calls as it allows (≤ 1,000 keys each), and return plain
counts for ``windows.py`` to turn into burn rates and budgets.

    read_slos(tenant, slos, now, alert windows)
        └─ sli_window(tenant, keys, now − W, now)   once per distinct window W
           (SLO window, last hour, each alert window's long and short)
        └─ sli_window over each correction window   subtracted from the SLO window
           (without_corrections, which the Report's range counts use too)
    burn_series(tenant, slos, start, end, step) ──▶ {slo_id: [{burn_rate, timestamp}]}
    budget_series(tenant, slos, now)            ──▶ hourly burn + rolling budget, last day
    sli_points(tenant, slo, start, end, step, now) ──▶ an SLO's status history, per step,
                                                       and the range the store counted
    baseline_histories(tenant, keys, now)       ──▶ 14 days of hourly readings
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSeries
from agenttel_server.platform.slo.windows import (
    Counts,
    budget_remaining,
    burn_rate,
    latency_budget_remaining,
    without,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_KEYS_PER_CALL
from agenttel_server.platform.telemetry_store.series import ceil_to, floor_to

logger = logging.getLogger(__name__)

# The longest SLO window read. POST and PATCH take 7, 28, 30 or 90 days; rows saved before
# POST checked can hold anything, and an hourly read of a longer one goes over the store's
# limit (MAX_BUCKETS_PER_KEY hours is 420 days) or isn't a date range at all.
MAX_WINDOW_DAYS = 400


def slo_window(slo: SloDefinition) -> timedelta | None:
    """The SLO's window, or None for a saved row whose window_days can't be read."""
    return timedelta(days=slo.window_days) if 0 < slo.window_days <= MAX_WINDOW_DAYS else None


def counted_range(series: SliSeries | None, start: datetime, end: datetime, now: datetime) -> tuple[datetime, datetime]:
    """The range a series read over [start, end) counted: from its first bucket's start, to
    the end rounded up to the store's resolution (spans count by their floored time), and
    never past now. A range starting over 7 days ago counts whole hours at both ends."""
    if series is None or not series.buckets:
        return start, end
    return series.buckets[0].start, min(ceil_to(end, series.resolution), max(end, now))


async def covered_from(start: datetime, now: datetime) -> datetime | None:
    """When retention (or the store's own start) begins after ``start``, the oldest time the
    store still holds; None when it holds everything from ``start`` on."""
    held = await telemetry_store.sli_window_start(start, now)
    return held if held > start else None


def slo_key(slo: SloDefinition) -> OperationKey:
    """The SLI series an SLO is measured on: its operation, or its whole service."""
    return OperationKey(slo.service_name, slo.operation_name or None)


def _chunks(keys: Sequence[OperationKey]) -> Iterable[list[OperationKey]]:
    unique = list(dict.fromkeys(keys))
    for i in range(0, len(unique), MAX_KEYS_PER_CALL):
        yield unique[i:i + MAX_KEYS_PER_CALL]


async def _series(
    tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
) -> dict[OperationKey, SliSeries]:
    result: dict[OperationKey, SliSeries] = {}
    for chunk in _chunks(keys):
        result.update(await telemetry_store.sli_series(tenant_id, chunk, start, end, step))
    return result


async def sli_window(
    tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, *, with_p50: bool = False,
) -> dict[OperationKey, SliBucket]:
    """One bucket per key over [start, end), in as few calls as the store allows.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer:
    callers skip the run rather than treat it as zero traffic.
    """
    result: dict[OperationKey, SliBucket] = {}
    for chunk in _chunks(keys):
        result.update(await telemetry_store.sli_window(tenant_id, chunk, start, end, with_p50=with_p50))
    return result


async def slo_series(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, step: timedelta,
) -> dict[str, SliSeries]:
    """Every SLO's SLI series over [start, end) in buckets of ``step`` (the store rounds the
    step up to its resolution and aligns the buckets to it), batched into as few calls as
    the store allows. Raises ``TelemetryStoreUnavailableError`` when the store can't answer."""
    series = await _series(tenant_id, [slo_key(slo) for slo in slos], start, end, step)
    return {slo.id: found for slo in slos if (found := series.get(slo_key(slo))) is not None}


def _counts(bucket: SliBucket | None) -> Counts:
    return Counts(bucket.total, bucket.errors) if bucket else Counts(0.0, 0.0)


async def burn_series(
    tenant_id: str,
    slos: Sequence[SloDefinition],
    start: datetime,
    end: datetime,
    step: timedelta,
) -> dict[str, list[dict[str, object]]]:
    """Burn rate per bucket for every SLO, oldest first: the series charts,
    sparklines and target forecasts read. Buckets without requests are left
    out (no data is not a burn of zero)."""
    series = await _series(tenant_id, [slo_key(slo) for slo in slos], start, end, step)
    result: dict[str, list[dict[str, object]]] = {}
    for slo in slos:
        found = series.get(slo_key(slo))
        points: list[dict[str, object]] = []
        for bucket in found.buckets if found else []:
            rate = bucket_burn(slo, bucket)
            if rate is not None:
                points.append({"burn_rate": round(rate, 4), "timestamp": bucket.start.isoformat()})
        result[slo.id] = points
    return result


async def sli_points(
    tenant_id: str, slo: SloDefinition, start: datetime, end: datetime, step: timedelta, now: datetime,
) -> tuple[list[dict[str, object]], timedelta, tuple[datetime, datetime]]:
    """An SLO's SLI per step, oldest first, for its status history; the step the store used
    (it may round up) and the range it counted (``counted_range``). Availability has the
    step's requests and errors with its error rate, latency the p99 (as ``sli``). Steps
    without requests are left out."""
    series = (await _series(tenant_id, [slo_key(slo)], floor_to(start, step), end, step)).get(slo_key(slo))
    points: list[dict[str, object]] = []
    for b in series.buckets if series else []:
        if b.total <= 0:
            continue
        if slo.slo_type == SloType.LATENCY:
            if b.latency_p99_ms is not None:
                points.append({"sli": b.latency_p99_ms, "timestamp": b.start.isoformat()})
        else:
            points.append({
                "error_rate": b.errors / b.total, "total": b.total, "errors": b.errors, "timestamp": b.start.isoformat(),
            })
    return points, series.step if series else step, counted_range(series, start, end, now)


async def budget_series(
    tenant_id: str, slos: Sequence[SloDefinition], now: datetime, hours: int = 24,
) -> dict[str, list[dict[str, object]]]:
    """Each SLO's burn rate and budget remaining at the end of each of the
    last ``hours`` hours, oldest first: the SLO page's burn and budget charts.

    One hourly read per distinct SLO window covers the window plus ``hours``;
    each point's budget is the rolling window ending at that hour (correction
    windows aren't removed from past points). Hours without requests are
    left out, so a quiet hour is a gap, not a zero.

        hourly buckets  [ ─────── window ─────── ][ last `hours` ]
        point at hour i ◀── sum of the window ending at i
    """
    hour = timedelta(hours=1)
    end = now
    first_point = floor_to(now, hour) - (hours - 1) * hour
    by_window: dict[int, list[SloDefinition]] = {}
    for slo in slos:
        if slo_window(slo) is not None:
            by_window.setdefault(slo.window_days, []).append(slo)

    result: dict[str, list[dict[str, object]]] = {slo.id: [] for slo in slos}
    for window_days, group in by_window.items():
        window_hours = window_days * 24
        start = first_point - (window_hours - 1) * hour
        series = await _series(tenant_id, [slo_key(slo) for slo in group], start, end, hour)
        for slo in group:
            found = series.get(slo_key(slo))
            if not found:
                continue
            buckets = found.buckets
            totals = [0.0]
            errors = [0.0]
            for b in buckets:
                totals.append(totals[-1] + b.total)
                errors.append(errors[-1] + b.errors)
            points = result[slo.id]
            for i, bucket in enumerate(buckets):
                if bucket.start < first_point:
                    continue
                rate = bucket_burn(slo, bucket)
                if rate is None:
                    continue
                if slo.slo_type == SloType.LATENCY:
                    remaining: float | None = latency_budget_remaining(rate)
                else:
                    lo = max(0, i + 1 - window_hours)
                    remaining = budget_remaining(
                        Counts(totals[i + 1] - totals[lo], errors[i + 1] - errors[lo]), slo.target,
                    )
                points.append({
                    "burn_rate": round(rate, 4),
                    "budget_remaining": round(remaining, 4) if remaining is not None else None,
                    "timestamp": bucket.start.isoformat(),
                })
    return result


def bucket_burn(slo: SloDefinition, bucket: SliBucket) -> float | None:
    """A bucket's burn against an SLO: error ratio over the allowed ratio for
    availability, p99 over the target for latency. None without requests."""
    if slo.slo_type == SloType.LATENCY:
        if bucket.latency_p99_ms is None or slo.target <= 0:
            return None
        return bucket.latency_p99_ms / slo.target
    return burn_rate(Counts(bucket.total, bucket.errors), slo.target)


@dataclass
class SloReading:
    """What one agent run needs to know about one SLO."""

    slo_window: Counts  # over the SLO's window, correction windows removed
    current: Counts  # the last hour
    by_window: dict[timedelta, Counts] = field(default_factory=dict)  # alert windows
    p99_by_window: dict[timedelta, float | None] = field(default_factory=dict)  # latency SLOs
    corrections_removed: int = 0
    # When the store's retention starts inside the SLO window, the oldest time
    # it still covers: the budget is over a shorter history, not a quiet one.
    covered_from: datetime | None = None


CURRENT = timedelta(hours=1)


async def without_corrections(
    tenant_id: str,
    slo: SloDefinition,
    whole: SliBucket | None,
    corrections: Iterable[CorrectionWindow],
    start: datetime,
    end: datetime,
) -> tuple[Counts, int]:
    """An SLO's counts over [start, end) (``whole``, read by the caller) with the parts of
    its correction windows inside that span removed, and how many were removed.

    One read per correction window that overlaps the span (usually none).
    """
    key = slo_key(slo)
    excluded: list[Counts] = []
    for correction in corrections:
        if correction.slo_id != slo.id:
            continue
        lo, hi = max(correction.start, start), min(correction.end, end)
        if hi > lo:
            excluded.append(_counts((await sli_window(tenant_id, [key], lo, hi)).get(key)))
    return without(_counts(whole), excluded), len(excluded)


async def read_slos(
    tenant_id: str,
    slos: Sequence[SloDefinition],
    now: datetime,
    alert_windows: Iterable[timedelta],
    *,
    corrections: Sequence[CorrectionWindow] | None = None,
) -> dict[str, SloReading]:
    """Counts for every SLO of a tenant: its SLO window, the last hour and each
    alert window, in one batched call per distinct window.

    ``corrections``: the correction windows ending after the start of the longest SLO
    window, when the caller has read them; read here otherwise (one query).
    """
    from agenttel_server.platform.storage import storage

    # A saved row whose window can't be read reads as nothing served, and blocks no other SLO.
    unreadable = [slo for slo in slos if slo_window(slo) is None]
    readings: dict[str, SloReading] = {}
    for slo in unreadable:
        logger.warning("SLO %s has window_days %s, which can't be read: not measured", slo.id, slo.window_days)
        readings[slo.id] = SloReading(slo_window=Counts(0.0, 0.0), current=Counts(0.0, 0.0))
    slos = [slo for slo in slos if slo_window(slo) is not None]
    if not slos:
        return readings
    alert_windows = set(alert_windows)
    keys = [slo_key(slo) for slo in slos]
    windows = alert_windows | {CURRENT} | {timedelta(days=slo.window_days) for slo in slos}
    buckets = {w: await sli_window(tenant_id, keys, now - w, now) for w in sorted(windows)}

    # Correction windows of every SLO in one query, from the start of the longest window.
    if corrections is None:
        longest = max(timedelta(days=slo.window_days) for slo in slos)
        corrections = await storage.list_correction_windows_ending_after(now - longest)
    by_slo: dict[str, list[CorrectionWindow]] = {}
    for correction in corrections:
        by_slo.setdefault(correction.slo_id, []).append(correction)

    for slo in slos:
        key = slo_key(slo)
        window = timedelta(days=slo.window_days)
        window_start = now - window
        whole = buckets[window].get(key)
        counts, removed = await without_corrections(
            tenant_id, slo, whole, by_slo.get(slo.id, []), window_start, now,
        )
        covered_from = whole.start if whole and whole.start > window_start else None
        readings[slo.id] = SloReading(
            slo_window=counts,
            current=_counts(buckets[CURRENT].get(key)),
            by_window={w: _counts(buckets[w].get(key)) for w in alert_windows},
            p99_by_window=(
                {w: (b.latency_p99_ms if (b := buckets[w].get(key)) else None) for w in alert_windows | {CURRENT}}
                if slo.slo_type == SloType.LATENCY else {}
            ),
            corrections_removed=removed,
            covered_from=covered_from,
        )
    return readings


# Baselines read 14 days of hourly buckets; on the Postgres store that scans
# raw spans, so a tenant's result is kept for an hour (it changes slowly).
BASELINE_DAYS = 14
BASELINE_CACHE_SECONDS = 3600
_baseline_cache: dict[tuple[str, tuple[OperationKey, ...]], tuple[datetime, dict[OperationKey, list[dict]]]] = {}


async def baseline_histories(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> dict[OperationKey, list[dict[str, object]]]:
    """Hourly readings for each operation over the last 14 days, oldest first.

    Entries have the shape the baseline, trend and seasonality code reads:
    ``{error_rate, latency_p99_ms, throughput_rpm, timestamp}``. Hours with
    no requests are left out.
    """
    wanted = tuple(sorted(dict.fromkeys(keys), key=lambda k: (k.service_name, k.operation_name or "")))
    cached = _baseline_cache.get((tenant_id, wanted))
    if cached and (now - cached[0]).total_seconds() < BASELINE_CACHE_SECONDS:
        return cached[1]
    hour = timedelta(hours=1)
    end = floor_to(now, hour)
    series = await _series(tenant_id, wanted, end - timedelta(days=BASELINE_DAYS), end, hour)
    histories: dict[OperationKey, list[dict[str, object]]] = {}
    for key, s in series.items():
        histories[key] = [
            {
                "error_rate": b.errors / b.total,
                "latency_p99_ms": b.latency_p99_ms or 0.0,
                "throughput_rpm": b.total / 60,
                "timestamp": b.start.isoformat(),
            }
            for b in s.buckets
            if b.total > 0
        ]
    # Drop expired entries (a tenant's key set changes as operations come and go).
    for cache_key in [k for k, (at, _) in _baseline_cache.items() if (now - at).total_seconds() >= BASELINE_CACHE_SECONDS]:
        del _baseline_cache[cache_key]
    _baseline_cache[(tenant_id, wanted)] = (now, histories)
    return histories
