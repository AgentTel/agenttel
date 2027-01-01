"""Reading SLO windows and burn series from the telemetry store.

The SLO and Error Budget agents, and the SLO API, read the SLI series only
through these helpers. They batch every SLO of a tenant
into as few store calls as it allows (≤ 1,000 keys each), and return plain
counts for ``windows.py`` to turn into burn rates and budgets. An SLO's counts come from
``definition.sli_counts`` and nowhere else; a read asks the store for histograms when the
SLOs in it need them (``needs_latency``).

    read_slos(tenant, slos, now, alert windows)
        └─ sli_window(tenant, keys, now − W, now)   once per distinct window W
           (SLO window, last hour, each alert window's long and short)
        └─ sli_first_request(tenant, keys)   each key's own first request, when measuring alerts:
           with the store's start, its own_start, where covered_from and warm-up both count from
        └─ sli_inside over each correction window, overlaps merged   what lies wholly inside
           it, subtracted from every window it overlaps (without_corrections, which the
           Report's range counts use too): never anything outside the correction
    burn_series(tenant, slos, start, end, step) ──▶ {slo_id: [{burn_rate, timestamp}]}
    budget_series(tenant, slos, now)            ──▶ hourly burn + rolling budget, last day, the
                                                    running hour's budget as of now (all with
                                                    correction windows removed): the Error Budget
                                                    agent's burn history and two insights
    sli_points(tenant, slo, start, end, step, now) ──▶ an SLO's status history, per step,
                                                       the store's step and resolution, and
                                                       the range it counted
    hourly_counts(tenant, slos, now)            ──▶ each SLO's window by the hour, from the part of
                                                    an hour it starts in, adding up to the budget's
                                                    counts: what a forecast walks forward (windows.WindowWalk)
    baseline_histories(tenant, keys, now)       ──▶ 14 days of hourly readings
    baseline_normals(tenant, keys, now)         ──▶ from the same read, each key's SLI baselines,
                                                    over the server's baseline week
    baseline_windows(tenant, keys, now)         ──▶ one bucket per key over those 14 days, with
                                                    its histogram: what a latency proposal's share reads
    baseline_counts(tenant, keys, now)          ──▶ the same without histograms, every request
                                                    counted (no SLO's corrections removed): what an
                                                    availability proposal's share reads

Every store read here passes the caller's ``now``, the one its range was built from: the store
plans the resolution and retention against it (telemetry_store/series.py), so "the last 7 days"
reads whole minutes from 7 days back, never whole hours from the hour before that.
"""

from __future__ import annotations

import logging
from bisect import bisect_left
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import accumulate, dropwhile

from agenttel_server.models.slo import CorrectionWindow, SloDefinition
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSeries, SliSet
from agenttel_server.platform.slo.definition import needs_latency, sli_counts
from agenttel_server.platform.slo.windows import (
    Counts,
    WindowWalk,
    budget_remaining,
    burn_rate,
    enough_requests,
    without,
)
from agenttel_server.platform.telemetry.baselines import in_baseline_week, sli_baselines
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError, telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_KEYS_PER_CALL
from agenttel_server.platform.telemetry_store.series import (
    MINUTE,
    ceil_to,
    floor_to,
    plan_series,
    to_utc,
)

logger = logging.getLogger(__name__)

# The longest SLO window read. POST and PATCH take 7, 28, 30 or 90 days; rows saved before
# POST checked can hold anything, and an hourly read of a longer one goes over the store's
# limit (MAX_BUCKETS_PER_KEY hours is 420 days) or isn't a date range at all.
MAX_WINDOW_DAYS = 400
# How far back a key's first request is looked for: the same for every SLO, so a batch and a
# single read agree, and no window that coverage or warm-up looks at is longer.
FIRST_REQUEST_LOOKBACK = timedelta(days=90)
# A store's whole-hour start can cut under an hour from a window (retention equal to the
# window always does). Less than this of a window of days isn't history cut short.
CUT_SHORT_AFTER = timedelta(hours=1)


def slo_window(slo: SloDefinition) -> timedelta | None:
    """The SLO's window, or None for a saved row whose window_days can't be read."""
    return timedelta(days=slo.window_days) if 0 < slo.window_days <= MAX_WINDOW_DAYS else None


def counted_range(
    series: SliSeries | None, start: datetime, end: datetime, now: datetime, *, from_range_start: bool = False,
) -> tuple[datetime, datetime]:
    """The range a series read over [start, end) counted: from its first bucket's start, or with
    ``from_range_start`` (as it was read) from ``start`` floored to the store's resolution, to
    the end rounded up to that resolution (spans count by their floored time), and
    never past now. A range starting over 7 days ago counts whole hours at both ends."""
    if series is None or not series.buckets:
        return start, end
    counted_from = floor_to(start, series.resolution) if from_range_start else series.buckets[0].start
    return counted_from, min(ceil_to(end, series.resolution), max(end, now))


async def covered_from(start: datetime, now: datetime) -> datetime | None:
    """When retention (or the store's own start) begins after ``start``, the oldest time the
    store still holds; None when it holds everything from ``start`` on."""
    held = await telemetry_store.sli_window_start(start, now, now=now)
    return held if is_cut_short(held, start) else None


async def counted_start(start: datetime, end: datetime, now: datetime) -> datetime:
    """Where a correction subtracted from a series read from ``start`` starts: ``start``, or later where the
    store's own start or retention cuts that read. A read in minutes leaves out the minutes before the store
    began, one in hours keeps them."""
    return max(start, await telemetry_store.sli_window_start(start, end, now=now))


def is_cut_short(held_from: datetime, start: datetime) -> bool:
    """Whether a store holding from ``held_from`` misses more of a read from ``start`` than
    its whole-hour start accounts for."""
    return held_from - start > CUT_SHORT_AFTER


def slo_key(slo: SloDefinition) -> OperationKey:
    """The SLI series an SLO is measured on: its operation, or its whole service."""
    return OperationKey(slo.service_name, slo.operation_name or None)


async def _each_series(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, step: timedelta, *, now: datetime,
) -> AsyncIterator[tuple[SloDefinition, SliSeries | None]]:
    """Every SLO's series over a long range, for a caller that turns each into counts and lets it
    go. SLOs that count without histograms come in one batch, reading none. Those that need them are
    read a key at a time, so one key's histograms are held at once: 31 keys of 90 days' hourly
    histograms together are more than a 1 GiB process has."""
    plain = [slo for slo in slos if not needs_latency([slo])]
    series = await _series(tenant_id, [slo_key(slo) for slo in plain], start, end, step, now=now, with_p99=False)
    for slo in plain:
        yield slo, series.get(slo_key(slo))
    for slo in slos:
        if needs_latency([slo]):
            found = (await _series(
                tenant_id, [slo_key(slo)], start, end, step, now=now, with_latency=True, with_p99=False,
            )).get(slo_key(slo))
            yield slo, found
            del found


def _chunks(keys: Sequence[OperationKey]) -> Iterable[list[OperationKey]]:
    unique = list(dict.fromkeys(keys))
    for i in range(0, len(unique), MAX_KEYS_PER_CALL):
        yield unique[i:i + MAX_KEYS_PER_CALL]


async def _series(
    tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
    *, now: datetime, with_latency: bool = False, with_p99: bool = True, from_range_start: bool = False,
) -> dict[OperationKey, SliSeries]:
    result: dict[OperationKey, SliSeries] = {}
    for chunk in _chunks(keys):
        result.update(await _series_splitting(
            tenant_id, chunk, start, end, step, now=now, with_latency=with_latency, with_p99=with_p99,
            from_range_start=from_range_start,
        ))
    return result


async def _series_splitting(
    tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime, step: timedelta,
    *, now: datetime, with_latency: bool = False, with_p99: bool = True, from_range_start: bool = False,
) -> dict[OperationKey, SliSeries]:
    """One read; a batch over the store's limit on rows is halved and read again, so only a key
    that costs too much alone raises ``TelemetryQueryLimitError``."""
    try:
        return await telemetry_store.sli_series(
            tenant_id, keys, start, end, step, with_latency=with_latency, with_p99=with_p99,
            from_range_start=from_range_start, now=now,
        )
    except TelemetryQueryLimitError:
        if len(keys) < 2:
            raise
    middle = len(keys) // 2
    found: dict[OperationKey, SliSeries] = {}
    for half in (keys[:middle], keys[middle:]):
        found.update(await _series_splitting(
            tenant_id, half, start, end, step, now=now, with_latency=with_latency, with_p99=with_p99,
            from_range_start=from_range_start,
        ))
    return found


async def sli_window(
    tenant_id: str, keys: Sequence[OperationKey], start: datetime, end: datetime,
    *, now: datetime, with_p50: bool = False, with_latency: bool = False, with_p99: bool = True,
    all_spans: bool = False,
) -> dict[OperationKey, SliBucket]:
    """One bucket per key over [start, end), in as few calls as the store allows. ``with_p99`` False,
    with no other latency asked for, reads no histograms. ``now``: the caller's, which the range was
    built from; the store plans the window against it.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer:
    callers skip the run rather than treat it as zero traffic.
    """
    result: dict[OperationKey, SliBucket] = {}
    for chunk in _chunks(keys):
        result.update(await telemetry_store.sli_window(
            tenant_id, chunk, start, end, with_p50=with_p50, with_latency=with_latency, with_p99=with_p99,
            all_spans=all_spans, now=now,
        ))
    return result


async def last_buckets(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, step: timedelta,
    *, now: datetime,
) -> dict[str, datetime | None]:
    """Each SLO's last bucket of ``step`` with requests over [start, end), corrections kept."""
    found: dict[OperationKey, datetime | None] = {}
    for chunk in _chunks([slo_key(slo) for slo in slos]):
        found.update(await telemetry_store.sli_last_bucket(tenant_id, chunk, start, end, step, now=now))
    return {slo.id: found.get(slo_key(slo)) for slo in slos}


async def slo_series(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, step: timedelta,
    *, now: datetime, with_p99: bool = True, from_range_start: bool = False,
) -> dict[str, SliSeries]:
    """Every SLO's SLI series over [start, end) in buckets of ``step`` (the store rounds the
    step up to its resolution and aligns the buckets to it), batched into as few calls as
    the store allows. Raises ``TelemetryStoreUnavailableError`` when the store can't answer.

    What a histogram costs, it costs on every store: only SLOs that count from one read one.
    ``with_p99`` False is for a caller with no use for a p99: the others then read counts alone.
    ``from_range_start``: the first bucket counts only from ``start`` (floored to the resolution), so the
    series adds up to ``sli_window`` over the same range; otherwise from its own start."""
    latency = [slo for slo in slos if needs_latency([slo])]
    others = [slo for slo in slos if not needs_latency([slo])]
    plain = await _series(
        tenant_id, [slo_key(slo) for slo in others], start, end, step, now=now, with_p99=with_p99,
        from_range_start=from_range_start,
    )
    counted = await _series(
        tenant_id, [slo_key(slo) for slo in latency], start, end, step, now=now, with_latency=True,
        from_range_start=from_range_start,
    )
    return {
        **{slo.id: found for slo in others if (found := plain.get(slo_key(slo))) is not None},
        **{slo.id: found for slo in latency if (found := counted.get(slo_key(slo))) is not None},
    }


async def burn_series(
    tenant_id: str,
    slos: Sequence[SloDefinition],
    start: datetime,
    end: datetime,
    step: timedelta,
    *,
    now: datetime,
) -> dict[str, list[dict[str, object]]]:
    """Burn rate per bucket for every SLO, oldest first: the burn history, sparklines and
    target forecasts read. Correction windows are removed, as they are from the budget.
    Buckets without requests are left out (no data is not a burn of zero)."""
    excluded = await _parts_by_slo(tenant_id, slos, await counted_start(start, end, now), end, now=now)
    result: dict[str, list[dict[str, object]]] = {}
    async for slo, found in _each_series(tenant_id, slos, start, end, step, now=now):
        points: list[dict[str, object]] = []
        for bucket in found.buckets if found else []:
            counts = _corrected_counts(slo, bucket, found.step, excluded.get(slo.id, []))
            rate = burn_rate(counts, slo.objective)
            if rate is not None:
                points.append({"burn_rate": round(rate, 4), "bad": counts.bad, "timestamp": bucket.start.isoformat()})
        result[slo.id] = points
        del found  # before the next read: this key's histograms go first
    return result


async def sli_points(
    tenant_id: str, slo: SloDefinition, start: datetime, end: datetime, step: timedelta, now: datetime,
) -> tuple[list[dict[str, object]], timedelta, timedelta, tuple[datetime, datetime]]:
    """An SLO's requests and bad requests per step, oldest first, for its status history; the
    step the store used (it may round up), the resolution it floored spans to, and the range it
    counted (``counted_range``). Steps without requests are left out."""
    read_from = floor_to(start, step)
    series = (await _series(
        tenant_id, [slo_key(slo)], read_from, end, step, now=now, with_latency=needs_latency([slo]),
        with_p99=False,
    )).get(slo_key(slo))
    plan = series if series is not None else plan_series(read_from, end, step, now=now)
    points: list[dict[str, object]] = []
    for b in series.buckets if series else []:
        counts = sli_counts(slo, b)
        if counts.total > 0:
            points.append({"total": counts.total, "bad": counts.bad, "timestamp": b.start.isoformat()})
    return points, plan.step, plan.resolution, counted_range(series, start, end, now)


async def budget_series(
    tenant_id: str, slos: Sequence[SloDefinition], now: datetime, hours: int = 24,
) -> dict[str, list[dict[str, object]]]:
    """Each SLO's burn rate per hour over the last ``hours`` hours, oldest first, with the
    budget remaining at the end of each finished hour and, for the running hour, as of
    ``now``: the Error Budget agent's burn history and the two insights that read it.

    One hourly read per distinct SLO window covers the window plus ``hours``;
    a finished hour's budget is the rolling window ending at that hour, with correction
    windows removed from it and the burn. The running hour ends after ``now``, and a window
    ending then would leave out failures still inside the window now, so its budget is
    GET /budget's: ``read_slos`` at ``now``, corrections included, read once for every SLO
    with a point in that hour. A batch too costly for the store is read SLO by SLO, as GET /budget
    reads it; an SLO too costly alone has no budget for that hour. Hours without requests are left
    out, so a quiet hour is a gap, not a zero, and a window under 5 requests has no budget
    (windows.enough_requests), as GET /budget has none.

        hourly buckets  [ ─────── window ─────── ][ last `hours` ]
        point at a finished hour i ◀── sum of the window ending at i
        point at the running hour  ◀── the window ending at now, as GET /budget reads it
    """
    hour = timedelta(hours=1)
    end = now
    first_point = floor_to(now, hour) - (hours - 1) * hour
    by_window: dict[int, list[SloDefinition]] = {}
    for slo in slos:
        if slo_window(slo) is not None:
            by_window.setdefault(slo.window_days, []).append(slo)

    result: dict[str, list[dict[str, object]]] = {slo.id: [] for slo in slos}
    running_hour: dict[str, dict[str, object]] = {}  # each SLO's point in the hour that hasn't ended
    for window_days, group in by_window.items():
        window_hours = window_days * 24
        start = first_point - (window_hours - 1) * hour
        excluded = await _parts_by_slo(tenant_id, group, await counted_start(start, end, now), end, now=now)
        async for slo, found in _each_series(tenant_id, group, start, end, hour, now=now):
            if not found:
                continue
            running = RunningCounts(slo, found.buckets)
            parts = excluded.get(slo.id, [])
            points = result[slo.id]
            for bucket in found.buckets:
                if bucket.start < first_point:
                    continue
                rate = burn_rate(_corrected_counts(slo, bucket, hour, parts), slo.objective)
                if rate is None:
                    continue
                at = bucket.start + hour
                lo = at - window_days * 24 * hour
                held = without(running.over(lo, at), [part.over(lo, at) for part in parts])
                remaining = budget_remaining(held, slo.objective) if enough_requests(held) else None
                points.append({
                    "burn_rate": round(rate, 4),
                    "budget_remaining": round(remaining, 4) if remaining is not None else None,
                    "timestamp": bucket.start.isoformat(),
                })
                if at > now:
                    running_hour[slo.id] = points[-1]
            del found, running  # before the next read: this key's histograms go first
    if running_hour:
        as_of_now = [slo for slo in slos if slo.id in running_hour]
        readings = await _readings_now(tenant_id, as_of_now, now)
        for slo in as_of_now:
            reading = readings.get(slo.id)
            remaining = (
                budget_remaining(reading.slo_window, slo.objective)
                if reading is not None and enough_requests(reading.slo_window) else None
            )
            running_hour[slo.id]["budget_remaining"] = round(remaining, 4) if remaining is not None else None
    return result


async def _readings_now(tenant_id: str, slos: Sequence[SloDefinition], now: datetime) -> dict[str, SloReading]:
    """GET /budget's read for the running hour: every SLO in one batch, or one by one when the
    batch costs the store too much, as measure_slos reads them. An SLO too costly to read alone has
    no reading, and its running hour no budget, rather than a figure from a window that isn't now's."""
    try:
        return await read_slos(tenant_id, slos, now, ())
    except TelemetryQueryLimitError:
        logger.warning("Reading %d SLOs as of now together cost too much: reading them one by one", len(slos))
    readings: dict[str, SloReading] = {}
    for slo in slos:
        try:
            readings.update(await read_slos(tenant_id, [slo], now, ()))
        except TelemetryQueryLimitError:
            logger.warning("SLO %s costs too much to read as of now: its running hour has no budget", slo.id)
    return readings


async def hourly_counts(
    tenant_id: str, slos: Sequence[SloDefinition], now: datetime,
) -> dict[str, list[Counts]]:
    """Each SLO's own window by the hour, oldest first, with the budget's counts: ``sli_counts``,
    correction windows removed. They add up to what the budget counts, so what leaves the window as
    a forecast walks it forward is only what was in it.

        window [now − W, now) as the store counts it
        ├─ the part of an hour it starts in ─▶ from the window's own start (a 7-day one's whole
        │                                      minutes, a 30-day one's whole hour) to the next
        │                                      whole hour, read as the window is: held as that share,
        │                                      and what leaves by then
        └─ the whole hours after it ─────────▶ to now, the last held as far as it has run

    No percentile is read, and what a latency SLO needs a histogram for is read a key at a time.
    Every hour is there, so an hour without requests holds nothing. Hours retention has deleted
    aren't: the window rolls at what's held, and they'd read as quiet ones that leave nothing behind.
    A store that only began recently deleted nothing, so its empty hours stay, the first one too."""
    hour = timedelta(hours=1)
    horizon = await telemetry_store.sli_retention_horizon(now=now)
    by_window: dict[int, list[SloDefinition]] = {}
    for slo in slos:
        if slo_window(slo) is not None:
            by_window.setdefault(slo.window_days, []).append(slo)
    result: dict[str, list[Counts]] = {}
    for window_days, group in by_window.items():
        start = now - timedelta(days=window_days)
        held = max(start, horizon) if horizon is not None else start
        result.update({slo.id: [] for slo in group})
        if held >= now:
            continue
        hours_from = min(ceil_to(held, hour), now)
        # The window's own start: the store plans this read from the same start and now as the
        # budget's, so it starts where that does, and holds what that counts before hours_from.
        firsts = await _starting_parts(tenant_id, group, start, hours_from, now=now) if start < hours_from else {}
        counted_from = min((b.start for b in firsts.values()), default=hours_from)
        excluded = await _parts_by_slo(tenant_id, group, counted_from, now, now=now)
        for slo in group:
            first = firsts.get(slo_key(slo))
            if first is not None and first.start < hours_from:
                result[slo.id].append(_part_of_hour(slo, first, hours_from, excluded.get(slo.id, [])))
            elif start < hours_from and held == start:
                # Empty as the store began after it, not as retention cut it: an empty hour that stays.
                result[slo.id].append(Counts(0.0, 0.0, held=(hours_from - start) / hour))
        if hours_from >= now:
            continue
        # The whole hours are read on their own, in minutes for a window of up to 7 days: from where that read counts.
        hours_counted = await counted_start(hours_from, now, now)
        async for slo, found in _each_series(tenant_id, group, hours_from, now, hour, now=now):
            parts = excluded.get(slo.id, [])
            if found:
                result[slo.id] += [
                    _so_far(_corrected_counts(slo, b, hour, parts, counted_from=hours_counted), b.start, hour, now)
                    for b in found.buckets
                ]
            del found  # before the next read: this key's histograms go first
    return result


async def _starting_parts(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, *, now: datetime,
) -> dict[OperationKey, SliBucket]:
    """Each SLO's window from ``start`` (now − its window) to ``end``, its first whole hour: one bucket
    per key, whose ``start`` is where the store starts the window. Histograms only where an SLO counts
    from them."""
    plain = [slo_key(slo) for slo in slos if not needs_latency([slo])]
    latency = [slo_key(slo) for slo in slos if needs_latency([slo])]
    return {
        **await sli_window(tenant_id, plain, start, end, now=now, with_p99=False),
        **await sli_window(tenant_id, latency, start, end, now=now, with_latency=True, with_p99=False),
    }


def _part_of_hour(slo: SloDefinition, bucket: SliBucket, end: datetime, parts: Sequence[RunningCounts]) -> Counts:
    """[bucket.start, end), the part of an hour a window starts in, held as that share of an hour."""
    span = end - bucket.start
    counts = _corrected_counts(slo, bucket, span, parts)
    return replace(counts, held=counts.held * (span / timedelta(hours=1)))


def _so_far(counts: Counts, start: datetime, step: timedelta, now: datetime) -> Counts:
    """An hour still running holds only the part of it that has passed."""
    passed = (now - start) / step
    return replace(counts, held=counts.held * passed) if passed < 1 else counts


# The span the key's own volume is read over: a whole week, so a day's and a week's rhythm both average out.
RECENT_VOLUME_HOURS = 7 * 24


def recent_volume(hours: Sequence[Counts]) -> float:
    """Requests an hour over the last week not under a correction, from a key's window by the hour: a
    plain mean, idle hours included, so a night isn't every hour and a job that runs an hour a day isn't
    that hour all day. A correction's hours don't count, so it reads further back by as much, and neither
    do hours before the key's first request. Traffic that has changed reads as what it was until it
    leaves that week."""
    seen = total = 0.0
    for counts in reversed(list(dropwhile(lambda c: c.total <= 0, hours))):
        if seen >= RECENT_VOLUME_HOURS:
            break
        seen += counts.held
        total += counts.total
    return total / seen if seen > 0 else 0.0


async def supposing(tenant_id: str, slo: SloDefinition, now: datetime) -> Callable[[float], float | None]:
    """Hours left at any burn being supposed: the SLO's window as its budget counts it (``read_slos``),
    walked forward by its hours (``hourly_counts``) at its recent volume, as a firing SLO's forecast is."""
    window = (await read_slos(tenant_id, [slo], now, ()))[slo.id].slo_window
    leaving = (await hourly_counts(tenant_id, [slo], now)).get(slo.id, [])
    walk = WindowWalk(window, leaving, slo.objective)
    volume = recent_volume(leaving)
    return lambda burn: walk.hours_left(burn, volume)


def _corrected_counts(
    slo: SloDefinition, bucket: SliBucket, step: timedelta, parts: Sequence[RunningCounts],
    *, counted_from: datetime | None = None,
) -> Counts:
    """A bucket's counts with what corrections cover inside it removed: inside what the bucket counted, from
    ``counted_from`` when its read starts counting after the bucket does (nothing, when after it ends)."""
    counts = sli_counts(slo, bucket)
    if not parts:
        return counts
    end = bucket.start + step
    lo = min(max(bucket.start, counted_from), end) if counted_from is not None else bucket.start
    left = without(counts, [part.over(lo, end) for part in parts])
    if counts.total > 0:
        return Counts(left.total, left.bad, held=left.total / counts.total)
    # No requests to take a share of, so it's a share of the time: a job's idle hours under a
    # correction go with the hours it ran.
    covered = sum((part.covered(bucket.start, end) for part in parts), timedelta())
    return Counts(left.total, left.bad, held=max(1.0 - covered / step, 0.0))


async def _parts_by_slo(
    tenant_id: str, slos: Sequence[SloDefinition], start: datetime, end: datetime, *, now: datetime,
) -> dict[str, list[RunningCounts]]:
    """What the SLOs' correction windows cover over [start, end): one query for the windows, one
    read per correction that overlaps."""
    from agenttel_server.platform.storage import storage

    wanted = {slo.id: slo for slo in slos}
    if not wanted:
        return {}
    by_slo: dict[str, list[CorrectionWindow]] = {}
    for correction in await storage.list_correction_windows_ending_after(start):
        if correction.slo_id in wanted:
            by_slo.setdefault(correction.slo_id, []).append(correction)
    return {
        slo_id: await correction_parts(tenant_id, wanted[slo_id], own, start, end, now=now)
        for slo_id, own in by_slo.items()
    }


def bucket_burn(slo: SloDefinition, bucket: SliBucket) -> float | None:
    """A bucket's burn against an SLO: its bad ratio over the allowed ratio. None without
    requests, or when a saved target allows no ratio."""
    return burn_rate(sli_counts(slo, bucket), slo.objective)


@dataclass
class SloReading:
    """What one agent run needs to know about one SLO."""

    slo_window: Counts  # over the SLO's window, correction windows removed
    current: Counts  # the last hour, correction windows removed
    by_window: dict[timedelta, Counts] = field(default_factory=dict)  # alert windows, correction windows removed
    # Latency SLOs: the last hour's p99, to read. It decides nothing, and keeps what a correction
    # covers, which can't be taken out of a p99.
    current_p99: float | None = None
    corrections_removed: int = 0
    # When the store's retention starts inside the SLO window, the oldest time
    # it still covers: the budget is over a shorter history, not a quiet one.
    covered_from: datetime | None = None
    # Where each alert window's read started: later than the window asked for when the
    # store doesn't hold all of it, so its burn can't be trusted to fire on.
    window_starts: dict[timedelta, datetime] = field(default_factory=dict)
    # The SLO key's own first request (read when measuring alerts), None without one found:
    # how much of its windows have anything to do with it.
    first_request: datetime | None = None
    # The SLO window counted nothing, before correction windows were removed, and its rule left spans
    # out of it: an operation that served in the lookback (a deciding span) but not in this
    # window, whose calls out or inner work go on here. One whose requests a correction covers served.
    stopped_serving: bool = False
    # The same of the last hour: it served nothing in it while spans its rule leaves out went on. Its
    # burn rate is None, and what says so says it served none.
    served_none_last_hour: bool = False
    # Which set its SLI counts: what the key serves, as it had a deciding span in the lookback,
    # or every span. The same lookup that decides what the read counts says so, with how many days
    # back it looked (``SliBucket.sli_set``, ``entry_lookback_days``).
    sli_set: SliSet = SliSet.ALL
    entry_lookback_days: int | None = None


CURRENT = timedelta(hours=1)


class RunningCounts:
    """An SLO's counts over any [lo, hi) of some buckets, oldest first, by prefix sums."""

    def __init__(self, slo: SloDefinition, buckets: Sequence[SliBucket], span: tuple[datetime, datetime] | None = None) -> None:
        self.span = span  # the time a correction's buckets were read over
        counts = [sli_counts(slo, b) for b in buckets]
        self.starts = [b.start for b in buckets]
        self.totals = list(accumulate((c.total for c in counts), initial=0.0))
        self.bad = list(accumulate((c.bad for c in counts), initial=0.0))

    def covered(self, lo: datetime, hi: datetime) -> timedelta:
        """How much of [lo, hi) the correction these were read for covers."""
        if self.span is None:
            return timedelta()
        return max(min(self.span[1], hi) - max(self.span[0], lo), timedelta())

    def over(self, lo: datetime, hi: datetime) -> Counts:
        i, j = bisect_left(self.starts, lo), bisect_left(self.starts, hi)
        return Counts(total=self.totals[j] - self.totals[i], bad=self.bad[j] - self.bad[i])


async def correction_parts(
    tenant_id: str, slo: SloDefinition, corrections: Iterable[CorrectionWindow], start: datetime, end: datetime,
    *, now: datetime,
) -> list[RunningCounts]:
    """What the SLO's correction windows overlapping [start, end) cover, in one read per
    correction: whole minutes while they're held, then whole hours (``sli_inside``), so
    any window can subtract its own part and nothing outside a correction is removed. Read by
    retention alone, from ``start``: a caller starts it where its own read starts counting
    (``counted_start``), or subtracts each part from a bucket's start, where that bucket's read does.
    Corrections that overlap or touch are read as one, so nothing is subtracted twice. A
    correction past ``end`` covers the minute ``end`` falls in, which a window ending then counts.
    """
    key = slo_key(slo)
    counted_end = ceil_to(end, MINUTE)
    spans = sorted(
        (max(correction.start, start), min(correction.end, counted_end))
        for correction in corrections if correction.slo_id == slo.id
    )
    merged: list[tuple[datetime, datetime]] = []
    for lo, hi in spans:
        if hi <= lo:
            continue
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    parts: list[RunningCounts] = []
    for lo, hi in merged:
        found = await telemetry_store.sli_inside(tenant_id, [key], lo, hi, with_latency=needs_latency([slo]), now=now)
        parts.append(RunningCounts(slo, found.get(key, []), span=(lo, hi)))
    return parts


def _corrected(
    slo: SloDefinition, bucket: SliBucket | None, parts: Sequence[RunningCounts], counted_end: datetime,
) -> Counts:
    """A window's counts without what the corrections cover inside it."""
    if bucket is None:
        return Counts(0.0, 0.0)
    return without(sli_counts(slo, bucket), [part.over(bucket.start, counted_end) for part in parts])


async def without_corrections(
    tenant_id: str,
    slo: SloDefinition,
    whole: SliBucket | None,
    corrections: Iterable[CorrectionWindow],
    start: datetime,
    end: datetime,
    *,
    now: datetime,
) -> tuple[Counts, int]:
    """An SLO's counts over [start, end) (``whole``, read by the caller with the same ``now``) with
    what its correction windows cover in that span removed, and how many overlapped it.

    One read per correction window that overlaps the span (usually none).
    """
    counted_from = whole.start if whole else start
    parts = await correction_parts(tenant_id, slo, corrections, counted_from, end, now=now)
    counted_end = ceil_to(end, MINUTE)
    counts = sli_counts(slo, whole) if whole else Counts(0.0, 0.0)
    return without(counts, [part.over(counted_from, counted_end) for part in parts]), len(parts)


async def read_slos(
    tenant_id: str,
    slos: Sequence[SloDefinition],
    now: datetime,
    alert_windows: Iterable[timedelta],
    *,
    corrections: Sequence[CorrectionWindow] | None = None,
    present: datetime | None = None,
) -> dict[str, SloReading]:
    """Counts for every SLO of a tenant: its SLO window, the last hour and each
    alert window, all ending at ``now``, in one batched call per distinct window, with its
    correction windows removed, from one read per correction.

    ``corrections``: the correction windows ending after the start of the longest window
    read, when the caller has read them; read here otherwise (one query).
    ``present``: the caller's clock when the windows end before it (the Report's, at a past
    ``to``); the store plans every read against it. ``now`` otherwise, so a 7-day window
    ending now reads whole minutes from exactly 7 days back.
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
    with_latency = needs_latency(slos)
    present = present or now
    buckets = {
        w: await sli_window(tenant_id, keys, now - w, now, now=present, with_latency=with_latency) for w in sorted(windows)
    }
    found = await first_requests(tenant_id, keys, now, present=present) if alert_windows else {}
    store_start = getattr(telemetry_store, "started_at", None)

    # Correction windows of every SLO in one query, from the start of the longest window.
    if corrections is None:
        corrections = await storage.list_correction_windows_ending_after(now - max(windows))
    by_slo: dict[str, list[CorrectionWindow]] = {}
    for correction in corrections:
        by_slo.setdefault(correction.slo_id, []).append(correction)

    counted_end = ceil_to(now, MINUTE)
    longest_alert = max(alert_windows, default=timedelta(0))
    for slo in slos:
        key = slo_key(slo)
        window = timedelta(days=slo.window_days)
        window_start = now - window
        whole = buckets[window].get(key)
        counted_from = whole.start if whole else window_start
        own = by_slo.get(slo.id, [])
        # One read per correction serves every window here: each subtracts its own part.
        parts = await correction_parts(
            tenant_id, slo, own, min(counted_from, floor_to(now - longest_alert, MINUTE)), now, now=present,
        )
        readings[slo.id] = SloReading(
            slo_window=_corrected(slo, whole, parts, counted_end),
            current=_corrected(slo, buckets[CURRENT].get(key), parts, counted_end),
            by_window={w: _corrected(slo, buckets[w].get(key), parts, counted_end) for w in alert_windows},
            current_p99=b.latency_p99_ms if needs_latency([slo]) and (b := buckets[CURRENT].get(key)) else None,
            corrections_removed=sum(1 for c in own if max(c.start, counted_from) < min(c.end, now)),
            covered_from=_covered_from(whole, own_start(found.get(key), store_start), window_start),
            window_starts={w: b.start for w in alert_windows if (b := buckets[w].get(key))},
            first_request=found.get(key),
            stopped_serving=_served_none(whole),
            served_none_last_hour=_served_none(buckets[CURRENT].get(key)),
            sli_set=whole.sli_set if whole is not None else SliSet.ALL,
            entry_lookback_days=whole.entry_lookback_days if whole is not None else None,
        )
    return readings


def _served_none(bucket: SliBucket | None) -> bool:
    """A window that counted nothing, before correction windows are removed, while its rule left spans of
    the key out of it: what the key serves stopped, and its calls out or inner work went on."""
    return bucket is not None and bucket.total == 0 and bucket.uncounted > 0


def own_start(first_request: datetime | None, store_start: datetime | None) -> datetime | None:
    """Where an SLO's own history starts: its key's first request, never before the store began (to the
    minute, as a window read from then starts). The one point its figures are measured from (``covered_from``)
    and its warm-up counts from (``measure.warm_up_start``): its service's age isn't the SLO's. None without
    a request."""
    if first_request is None:
        return None
    first = to_utc(first_request)
    return max(first, floor_to(to_utc(store_start), MINUTE)) if store_start is not None else first


def _covered_from(whole: SliBucket | None, own: datetime | None, window_start: datetime) -> datetime | None:
    """When a window's figure really starts, if inside it: the later of what the store holds and,
    when it was read, the SLO's ``own_start``. An SLO younger than its window isn't its window."""
    if whole is None:
        return None
    start = max(whole.start, own) if own is not None else whole.start
    return start if is_cut_short(start, window_start) else None


async def first_requests(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime, *, present: datetime | None = None,
) -> dict[OperationKey, datetime | None]:
    """Each key's first request in the FIRST_REQUEST_LOOKBACK before ``now``, one store call per chunk of keys."""
    found: dict[OperationKey, datetime | None] = {}
    for chunk in _chunks(keys):
        found.update(await telemetry_store.sli_first_request(
            tenant_id, chunk, now - FIRST_REQUEST_LOOKBACK, now, now=present or now,
        ))
    return found


# Baselines read 14 days of hourly buckets; on the Postgres store that scans
# raw spans, so a tenant's result is kept for an hour (it changes slowly).
BASELINE_DAYS = 14
BASELINE_CACHE_SECONDS = 3600
_baseline_cache: dict[
    tuple[str, tuple[OperationKey, ...]],
    tuple[datetime, dict[OperationKey, list[dict[str, object]]], dict[OperationKey, dict[str, float]]],
] = {}


async def baseline_histories(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> dict[OperationKey, list[dict[str, object]]]:
    """Hourly readings for each operation over the last 14 days, oldest first.

    Entries have the shape the baseline, trend and seasonality code reads:
    ``{error_rate, latency_p99_ms, throughput_rpm, timestamp}``. Hours with
    no requests are left out, and so is the hour still going on.
    """
    return (await _baseline_readings(tenant_id, keys, now))[0]


async def baseline_normals(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> dict[OperationKey, dict[str, float]]:
    """Each operation's SLI baselines, from the read ``baseline_histories`` makes (and keeps): the
    ``error_rate`` and ``latency_p99_ms`` the server's baselines would be if they counted what an SLO
    counts. ``baselines.sli_baselines`` over the same hours as the server's, the one still going on
    included, so for an operation whose spans all count they're the server's own figures, except a
    quiet operation's error rate: where its hourly median is 0 though under one failure is expected in
    a typical hour, it's the median of its daily rates, once it has 5 days with requests. A figure
    without a day of hours with one is left out.
    """
    return (await _baseline_readings(tenant_id, keys, now))[1]


async def _baseline_readings(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> tuple[dict[OperationKey, list[dict[str, object]]], dict[OperationKey, dict[str, float]]]:
    """``baseline_histories`` and ``baseline_normals``, one read per key, kept together for
    BASELINE_CACHE_SECONDS."""
    wanted = tuple(sorted(dict.fromkeys(keys), key=lambda k: (k.service_name, k.operation_name or "")))
    cached = _baseline_cache.get((tenant_id, wanted))
    if cached and (now - cached[0]).total_seconds() < BASELINE_CACHE_SECONDS:
        return cached[1], cached[2]
    hour = timedelta(hours=1)
    end = floor_to(now, hour)
    # A key at a time, its histograms turned into small dicts before the next: 14 days of them for
    # hundreds of busy operations, all at once, are more than a 1 GiB process has.
    histories: dict[OperationKey, list[dict[str, object]]] = {}
    normals: dict[OperationKey, dict[str, float]] = {}
    for key in wanted:
        # Up to now: the hour going on is in the server's baseline week, though not in a history.
        s = (await _series(tenant_id, [key], end - timedelta(days=BASELINE_DAYS), now, hour, now=now)).get(key)
        if s is None:
            continue
        histories[key] = [
            {
                "error_rate": b.errors / b.total,
                "latency_p99_ms": b.latency_p99_ms or 0.0,
                "throughput_rpm": b.total / 60,
                "timestamp": b.start.isoformat(),
            }
            for b in s.buckets
            if b.total > 0 and b.start < end
        ]
        normals[key] = sli_baselines((b for b in s.buckets if in_baseline_week(b.start, now)), now)
        del s  # before the next read: this key's histograms go first
    # Drop expired entries (a tenant's key set changes as operations come and go).
    for cache_key in [k for k, (at, *_) in _baseline_cache.items() if (now - at).total_seconds() >= BASELINE_CACHE_SECONDS]:
        del _baseline_cache[cache_key]
    _baseline_cache[(tenant_id, wanted)] = (now, histories, normals)
    return histories, normals


async def baseline_windows(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> dict[OperationKey, SliBucket]:
    """One bucket per operation over the same 14 days, with its histogram: the share a latency
    proposal's threshold would have kept. Its ``start`` says what was really counted: the key's own
    first request, or when the store's holdings begin, if either is later than 14 days ago."""
    found = await sli_window(tenant_id, keys, now - timedelta(days=BASELINE_DAYS), now, now=now, with_latency=True)
    return await _from_first_requests(tenant_id, found, now)


async def baseline_counts(
    tenant_id: str, keys: Sequence[OperationKey], now: datetime,
) -> dict[OperationKey, SliBucket]:
    """One bucket per operation over the same 14 days, no histogram, its ``start`` as in
    ``baseline_windows``: the share an availability proposal would have, with every request the
    operation served counted. No SLO's correction windows are removed, not even those of the
    operation's other SLOs: a correction belongs to the SLO it was added on, and the SLO an accept
    creates starts with none. So the card's share, budget left and risk say what accepting gives,
    as POST /api/slos/preview of that SLO does over the same span. Only the card reads this: the
    agent picks its target from the operation's normal and hourly readings."""
    found = await sli_window(tenant_id, keys, now - timedelta(days=BASELINE_DAYS), now, now=now, with_p99=False)
    return await _from_first_requests(tenant_id, found, now)


async def _from_first_requests(
    tenant_id: str, found: Mapping[OperationKey, SliBucket], now: datetime,
) -> dict[OperationKey, SliBucket]:
    """Each bucket starting at its key's own first request, when that's later than the read's start."""
    firsts = await first_requests(tenant_id, list(found), now)
    return {
        key: bucket.model_copy(update={"start": first}) if (first := firsts.get(key)) and first > bucket.start else bucket
        for key, bucket in found.items()
    }
