"""A chart drill-down's plan: the pin a chart sends back, By time's bars, the two clocks, and the
gate on raw reads. Nothing here reads the store or knows a kind of SLO.

    chart response ──▶ as_of, step_seconds, resolution_seconds, and the selected buckets' from, to
          │
          ▼  parse_pin: a pin plan_series could have planned for that chart, from a chart still fresh
    Pin [from, to) · step · resolution · as_of
          │
          ├─▶ rollup reads: now=as_of, resolution=resolution, so the chart's resolution, held start and
          │   entry rule: their figures are the selected bars added up (but for a key's first deciding
          │   span since the chart: the entry rule looks back from as_of with no end, series.py)
          ├─▶ bars_for, minute_bars, regroup: By time, at most MAX_BARS bars of a width the panel names,
          │   adding up to those figures
          ├─▶ open_cell: in a bucket still filling, the last cell up to as_of, which an SLO's drill counts
          │   from the stored spans, since its rollups also hold what ended after (after_as_of); open_tail:
          │   what they hold past as_of, to take off them where a count of the whole cell can't finish
          └─▶ held_traces ──▶ raw_window, after_as_of, newest_range (newest_cell, split_cell),
              slowest_bucket, limited_by: which stored spans a request list reads, and why it can't cover
              every request the bars count; check_page, request_row, status_groups, more_listed: the page
              it answers with

A click on a budget burndown point also sends the point's ``at`` with the history's ``as_of``
(``parse_point``, as fresh as a pin), for how the budget came to it (``charts.budget_step``).

Two clocks, named:

    plan   pin.as_of           resolution, held start, entry rule, in_progress: what the bars counted
    held   the request's now   which raw spans are still kept: span_retention_horizon(now), plus
                               OPEN_MARGIN, since opening a listed trace reads the store's own clock;
                               never before the bars' held start, so a list holds only what they counted

Equal means equal within float order (``same_count``): weights can be fractional, and a sum depends on
its order. Raw reads take a turn at the gate (``raw_slot``): DRILL_RAW_READS_PER_TENANT and
DRILL_RAW_READS_PER_PROCESS at once, then up to RAW_SLOT_WAIT in line, then DrillBusyError (429).
Rollup reads take no turn.
"""

from __future__ import annotations

import asyncio
import itertools
import math
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

from agenttel_server.config import settings
from agenttel_server.models.drill import (
    LIMITED_BY,
    Anchored,
    CutBy,
    DrillSpan,
    DrillStatusGroups,
    DrillTraces,
    LimitedBy,
    StoredSpans,
    Unattributed,
)
from agenttel_server.models.telemetry_store import SliBucket, SliSet, SpanGroup, SpanRecord
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import (
    MAX_BREAKDOWN_BUCKETS,
    MAX_LOOKUP_RANGE,
    MAX_SPANS,
)
from agenttel_server.platform.telemetry_store.series import (
    DAY,
    HOUR,
    MINUTE,
    MINUTE_HORIZON,
    RESOLUTIONS,
    ceil_to,
    floor_to,
    to_utc,
)
from agenttel_server.platform.telemetry_store.traces import status_key
from agenttel_server.platform.time_range import CLOCK_SKEW, MAX_RANGE

MAX_STEP = timedelta(days=7)
# A pin planned longer ago than this is from a chart out of date: the page loads it again and drills again.
PIN_FRESH_FOR = HOUR
# Late spans (export batching, retries) can still land in a bucket that closed this recently.
SETTLE = timedelta(minutes=5)
# A listed trace still opens this long after the list was read, though opening it reads the store's clock.
OPEN_MARGIN = timedelta(minutes=5)
# By time's bar widths: the time control's chart steps (charts.RANGE_STEPS), each dividing the next. Past a
# day, whole days ("By 2 days"): the panel has words for these widths and no others (named_widths).
LADDER = (MINUTE, 5 * MINUTE, 15 * MINUTE, HOUR, 6 * HOUR, DAY)
MAX_BARS = 60
RAW_SLOT_WAIT = timedelta(seconds=2)
RETRY_AFTER_SECONDS = 2
# A request list's lengths: "Show 20 more" adds a page, up to the most one lookup returns.
REQUEST_PAGE = 20
MAX_REQUESTS = MAX_SPANS
# A row's error text is under 140 characters.
ERROR_CHARS = 139
_RESOLUTION_SECONDS = frozenset(int(r.total_seconds()) for r in RESOLUTIONS)
# No chart's range starts before it (platform/time_range.py), so no bucket does.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class DrillRequestError(ValueError):
    """A pin no chart could have sent, or one from a chart gone stale: the API answers 422."""


class DrillBusyError(Exception):
    """No turn at a raw read within RAW_SLOT_WAIT: the API answers 429, to try again after ``retry_after`` s."""

    retry_after = RETRY_AFTER_SECONDS


# -- the pin ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Pin:
    """A selection on a chart, and the plan the chart read it with.

    [start, end) is the selected buckets (``from``, ``to``): start is a bucket's, or an SLO chart's own
    ``from`` for its first one, which can be inside that bucket; end a bucket's end or the chart's own
    ``to`` for its last one, which can be inside that one. Reads plan with ``now=as_of`` and
    ``resolution=resolution``, as the chart's did, and count from ``start`` (``from_range_start``), so a
    span counts when its end, floored to the resolution, is in [start, end). Buckets, cells and bars are
    measured from ``grid_start``, the start of the bucket ``start`` is in.
    """

    start: datetime
    end: datetime
    step: timedelta
    resolution: timedelta
    as_of: datetime

    @property
    def grid_start(self) -> datetime:
        """The first selected bucket's own start: ``start``, or before it where the chart counted only from
        inside that bucket."""
        return floor_to(self.start, self.step)

    @property
    def buckets(self) -> int:
        """How many of the chart's buckets the selection holds, the first and last whole or not."""
        return -((self.grid_start - self.end) // self.step)

    @property
    def closes(self) -> datetime:
        """When the last selected bucket closes: its nominal end, after ``end`` for a chart's last bucket."""
        return self.grid_start + self.buckets * self.step

    @property
    def in_progress(self) -> bool:
        """The last selected bucket was still filling as of the chart: the figures are so far, and can pass
        the bar the chart drew."""
        return self.closes > self.as_of

    @property
    def settling(self) -> bool:
        """It closed less than SETTLE before the chart's as_of: late spans can still land in it."""
        return not self.in_progress and self.as_of - self.closes < SETTLE


def _instant(name: str, value: str) -> datetime:
    """An ISO 8601 time as a chart's response gives it (naive means UTC). A pin names no relative time."""
    try:
        return to_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except (ValueError, OverflowError):
        raise DrillRequestError(f"{name} must be an ISO 8601 time from the chart's response") from None


def parse_pin(
    from_: str, to: str, step_seconds: int, resolution_seconds: int, as_of: str, *, now: datetime | None = None,
    from_inside: bool = False,
) -> Pin:
    """The pin a drill-down sends: the selected buckets' ``from`` and ``to``, and the clicked chart's
    ``step_seconds``, ``resolution_seconds`` and ``as_of``, each as its response gave it.
    ``from_inside``: the chart counts its first bucket from its range's start (an SLO's, charts.chart_series),
    so a selection holding that bucket starts at the chart's own ``from``, inside it.

    Raises DrillRequestError for a pin plan_series couldn't have planned for a chart, and for one
    planned more than PIN_FRESH_FOR before ``now`` (the request's): "the chart is out of date".

        resolution 60 or 3600; step a whole number of them, at most 7 days, and at most a day in minutes,
        the widest step of any chart that reads minutes (a timeseries' 1d)
        as_of within [now − 1 h, now + CLOCK_SKEW]
        from no earlier than 1970, as a chart's range (and before flooring it, which past the
        calendar's start can't be done)
        from on the step's grid (the plan's aligned start is then from, as the chart's was for that bucket);
        with from_inside, on the resolution's, which every chart's from is
        from < to ≤ as_of + CLOCK_SKEW (to can be inside the last bucket: the chart's own to)
        to − from ≤ MAX_RANGE + CLOCK_SKEW + step (a 90-day chart's first bucket starts before its from),
        and no more buckets than a chart has (MAX_BREAKDOWN_BUCKETS: its reads are breakdowns, refused
        over that with a 400 after the pin was taken)
        minutes only from as_of − MINUTE_HORIZON − step on: a chart reads minutes only when its own
        start is within 7 days of its as_of, and its first bucket starts less than a step before that.
        Older, a pin would have its reads scan up to 90 days of minute rollups, which no chart does
    """
    now = to_utc(now) if now is not None else datetime.now(timezone.utc)
    if resolution_seconds not in _RESOLUTION_SECONDS:
        raise DrillRequestError("resolution must be 60 or 3600 seconds, as the chart's response says")
    if not 0 < step_seconds <= MAX_STEP.total_seconds() or step_seconds % resolution_seconds:
        raise DrillRequestError("step must be a whole number of the resolution, at most 7 days")
    if resolution_seconds == MINUTE.total_seconds() and step_seconds > DAY.total_seconds():
        raise DrillRequestError("a chart reads whole minutes at a step of at most a day")
    start, end, planned = _instant("from", from_), _instant("to", to), _planned(as_of, now)
    step, resolution = timedelta(seconds=step_seconds), timedelta(seconds=resolution_seconds)
    if start < _EPOCH:
        raise DrillRequestError("from can't be before 1970")
    if floor_to(start, resolution if from_inside else step) != start:
        raise DrillRequestError("from must be the start of one of the chart's buckets")
    if end <= start:
        raise DrillRequestError("to must be after from")
    if end > planned + CLOCK_SKEW:
        raise DrillRequestError("to can't be after the chart's as_of")
    if end - start > MAX_RANGE + CLOCK_SKEW + step:
        raise DrillRequestError("a selection covers at most 90 days")
    pin = Pin(start=start, end=end, step=step, resolution=resolution, as_of=planned)
    if pin.buckets > MAX_BREAKDOWN_BUCKETS:
        raise DrillRequestError(f"a selection holds at most {MAX_BREAKDOWN_BUCKETS} of a chart's buckets")
    if resolution == MINUTE and start < planned - MINUTE_HORIZON - step:
        raise DrillRequestError("a chart reads whole minutes only within 7 days of its as_of")
    return pin


def parse_point(at: str, as_of: str, *, now: datetime | None = None) -> tuple[datetime, datetime]:
    """A budget burndown point a click sends: its ``at`` and the budget history's ``as_of``, each as the
    response gave it. Raises DrillRequestError for an ``as_of`` parse_pin would refuse, and for an ``at``
    after it. Whether ``at`` is one of the points, only the history's reads can say."""
    now = to_utc(now) if now is not None else datetime.now(timezone.utc)
    point, planned = _instant("at", at), _planned(as_of, now)
    if point > planned:
        raise DrillRequestError("at can't be after the chart's as_of")
    return point, planned


def _planned(as_of: str, now: datetime) -> datetime:
    """A chart's as_of, from a chart still fresh: within [now − PIN_FRESH_FOR, now + CLOCK_SKEW]."""
    planned = _instant("as_of", as_of)
    if planned > now + CLOCK_SKEW:
        raise DrillRequestError("as_of is in the future")
    if planned < now - PIN_FRESH_FOR:
        raise DrillRequestError("the chart is out of date: load it again and drill from it")
    return planned


def same_count(a: float, b: float) -> bool:
    """Two counts of requests agree within float order: under half a request apart (less than half a
    request is not a request), or a billionth of the larger, whichever is more."""
    return abs(a - b) <= max(0.5, 1e-9 * max(abs(a), abs(b)))


# -- By time ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BarPlan:
    """How By time splits a selection: bars ``width`` wide, from cells read at ``cell``."""

    width: timedelta
    cell: timedelta
    anchored: Anchored

    def count(self, pin: Pin) -> int:
        """How many bars the selection's buckets take, from the first one's own start."""
        return -((pin.grid_start - pin.end) // self.width)


def named_widths() -> Iterator[timedelta]:
    """By time's bar widths, finest first: LADDER's, then 2 days, 3 days and on."""
    yield from LADDER
    for days in itertools.count(2):
        yield days * DAY


def _common(a: timedelta, b: timedelta) -> timedelta:
    """The longest time both ``a`` and ``b`` are a whole number of."""
    tick = timedelta(microseconds=1)
    return tick * math.gcd(a // tick, b // tick)


def bars_for(pin: Pin, finest: timedelta) -> BarPlan:
    """By time's bars for a selection: the finest named width (``named_widths``) no finer than ``finest``
    that keeps it to MAX_BARS bars, from cells a read can count, adding up to it exactly.

    The cells are the longest time both the width and the chart's step are a whole number of, on the
    epoch's grid: they tile the selection's buckets, whose first starts on the step's grid, and every bar,
    each a whole number of widths after it. They are always a whole number of ``finest``, the resolution they're read at:
    it's the chart's resolution or a minute, so the step (a whole number of the resolution, ``parse_pin``)
    and every named width no finer than it are too. A width is taken when a breakdown can read them all
    (MAX_BREAKDOWN_BUCKETS); one bar holding the whole selection is always taken, from the chart's buckets.

        the width divides the step ──▶ one bar a cell, on the epoch's grid ("epoch"): every selection of
                                       up to 60 buckets of a chart whose step is on LADDER
        otherwise ───────────────────▶ bars from the first bucket's start, the last one shorter ("from"): a
                                       drag of more than 60 buckets, each bar a whole number of them on a
                                       LADDER step; on a step off it (a status bar's 168-minute slices, a
                                       service chart asked for no resolution), bars that can cut its buckets

    ``finest`` is the chart's resolution, or minutes inside an hourly chart's selection (``minute_bars``).
    One bar means the selection is already the finest step. A selection starting inside its first bucket is
    measured from that bucket's start, so it never takes more bars than MAX_BARS (``regroup`` drops those
    before it).
    """
    length = pin.end - pin.grid_start
    for width in named_widths():
        if width < finest or width * MAX_BARS < length:
            continue
        cell = _common(width, pin.step)
        if -(-length // cell) <= MAX_BREAKDOWN_BUCKETS:
            return BarPlan(width=width, cell=cell, anchored="epoch" if cell == width else "from")
        if width >= length:
            return BarPlan(width=width, cell=pin.step, anchored="from")
    raise AssertionError("named widths go on until one holds the whole selection")


def minute_bars(pin: Pin, minutes_held_from: datetime | None) -> BarPlan | None:
    """By time in bars finer than an hourly chart's, from a second read in minutes, when that read counts
    what the chart's hours did: the store holds minutes for the whole selection (``minutes_held_from``,
    the store's ``sli_held_from(MINUTE, now=pin.as_of)``), and it ends on the hour. Over whole hours, minutes
    and hours count the same spans (telemetry_store/series.py). Never where its last cell counts past as_of
    (``after_as_of``), even with ``to`` on the hour, a clock a little ahead: that cell is the chart's, which
    an SLO's drill counts to as_of (``open_cell``).

    None: By time stays at the chart's resolution (``bars_for(pin, pin.resolution)``). The caller still
    checks the second read's sum against the figures (``same_count``) and keeps the chart's cells if not.
    """
    if after_as_of(pin) is not None or ceil_to(pin.end, pin.resolution) != pin.end:
        return None
    if minutes_held_from is not None and pin.start < to_utc(minutes_held_from):
        return None
    bars = bars_for(pin, MINUTE)
    return bars if bars.width < pin.resolution else None


@dataclass(frozen=True)
class Bar:
    """One of By time's bars: [start, end), and the cells inside it added up."""

    start: datetime
    end: datetime
    bucket: SliBucket


def merge_buckets(buckets: Sequence[SliBucket], start: datetime) -> SliBucket:
    """Buckets of one read added up as one at ``start``: weights summed, histograms merged, and the p99
    and p50 read from the merged histogram, never from the parts' own (None without histograms or
    requests). The parts share their read's ``sli_set`` and lookback."""
    total = sum((b.total for b in buckets), 0.0)
    latency = None if any(b.latency is None for b in buckets) else histogram.merge(b.latency or {} for b in buckets)
    first = buckets[0] if buckets else None
    return SliBucket(
        start=start,
        total=total,
        errors=sum((b.errors for b in buckets), 0.0),
        uncounted=sum((b.uncounted for b in buckets), 0.0),
        latency_p99_ms=histogram.quantile(latency, 0.99) if latency and total > 0 else None,
        latency_p50_ms=histogram.quantile(latency, 0.5) if latency and total > 0 else None,
        latency=latency,
        sli_set=first.sli_set if first else SliSet.ALL,
        entry_lookback_days=first.entry_lookback_days if first else None,
    )


def regroup(buckets: Sequence[SliBucket], pin: Pin, bars: BarPlan) -> list[Bar]:
    """A read's cells (at ``bars.cell``, over the pin) as By time's bars, every one there, oldest first:
    each the cells inside it added up (``merge_buckets``), the first starting at the selection's start and the
    last ending at its end; a bar of its first bucket that ends by then isn't one of them. The
    bars add up to the cells; a cell outside the selection is an error, never dropped."""
    parts: list[list[SliBucket]] = [[] for _ in range(bars.count(pin))]
    for bucket in buckets:
        at = to_utc(bucket.start)
        index = (at - pin.grid_start) // bars.width
        if at + bars.cell <= pin.start or not 0 <= index < len(parts):
            raise ValueError(f"a cell at {bucket.start.isoformat()} is outside the selection")
        parts[index].append(bucket)
    result = []
    for index, cells in enumerate(parts):
        on_grid = pin.grid_start + index * bars.width
        start, end = max(on_grid, pin.start), min(on_grid + bars.width, pin.end)
        if end > pin.start:
            result.append(Bar(start=start, end=end, bucket=merge_buckets(cells, start)))
    return result


# -- the raw spans (the held clock) -----------------------------------------------------


def raw_end(pin: Pin) -> datetime:
    """Where a selection's stored spans end, by end time: a bar counts a span whose end, floored to the
    resolution, is before ``to``, so through the rest of ``to``'s minute or hour, but never past the chart's
    as_of. A bucket still filling at as_of counted only what had ended by then: on an hourly chart its list
    stops there, not at the end of the hour, and holds no span that ended after the bar was drawn.

    A closed bucket is unchanged by that: its end is on the step's grid, so on the resolution's, and at or
    before as_of, and ``to``, at or before it, rounds up to no later. Only a bucket in progress is cut."""
    return min(ceil_to(pin.end, pin.resolution), pin.as_of)


def after_as_of(pin: Pin) -> tuple[datetime, datetime] | None:
    """The span end times a bucket still filling's cells count past where its list stops: [``raw_end``, the
    end of ``to``'s minute or hour). The rollups count by the minute or hour, so a read of them after as_of
    holds spans that ended in that minute or hour after the bar was drawn, which the list doesn't. None when
    there are none: a closed bucket's list reads through everything its cells count."""
    end, counted_to = raw_end(pin), ceil_to(pin.end, pin.resolution)
    return (end, counted_to) if end < counted_to else None


def open_cell(pin: Pin, cell: timedelta, held_from: datetime | None = None) -> tuple[datetime, datetime] | None:
    """The span end times a bucket still filling's last cell (``cell`` wide, as a read at By time's cell has
    it) counted when the bar was drawn: [the cell's start, ``raw_end``). Its rollups also hold what ended after
    as_of in it (``after_as_of``) and can't say what they held at as_of, so a drill counts it from the stored
    spans over this instead, as its list reads them: every number then counts to as_of. Empty when as_of is
    the cell's start. From the selection's start when that's inside the cell, as the cell's rollups are
    (``from_range_start``), and from where the store's counting starts (``held_from``, its ``sli_held_from``) when
    that's inside it: spans from before it are in no rollup read, so in no bar. Where that's at as_of or after it,
    empty too. None when nothing is counted past as_of: a closed bucket's cells, every one. A cell
    after it (a ``to`` a little past as_of, a clock ahead) holds only what ended after as_of: it counts none.

        rollup cells   [ ─ closed ─ ][ ─ closed ─ ][ ── the cell holding as_of ── )[ after )
        counted from   rollups       rollups       [ stored spans )as_of             none
    """
    if after_as_of(pin) is None:
        return None
    end = raw_end(pin)
    start = max(pin.start, floor_to(end, cell))
    return (start if held_from is None else max(start, min(to_utc(held_from), end))), end


def open_tail(pin: Pin, cell: timedelta) -> tuple[datetime, datetime] | None:
    """What the rollups of a bucket still filling's cell holding as_of (``open_cell``) count past it, read since:
    [``raw_end``, the end of ``to``'s minute or hour, or the cell's end if that comes first). It holds only what
    ended between the chart's read and the drill's, so a count of it finishes where one of the whole cell can't
    (an hour of a busy service), and the cell up to as_of is its rollups less that. None for a closed bucket.

        the cell's rollups   [ ─────────── the cell holding as_of ─────────── )
        stored spans         [ open_cell )as_of[ open_tail )
    """
    late = after_as_of(pin)
    if late is None:
        return None
    end, counted_to = late
    return end, min(counted_to, floor_to(end, cell) + cell)


def held_traces(pin: Pin, horizon: datetime | None, *, counted_from: datetime | None) -> DrillTraces:
    """What a request list for the selection can read, on the held clock.

    ``horizon`` is the store's ``span_retention_horizon`` as of the request's own now, not the pin's
    as_of: a retention pass since the chart loaded can have deleted spans its bars counted. The list
    reads from the first whole minute OPEN_MARGIN after it, so a listed trace still opens a while later,
    and from no earlier than the first whole minute MAX_LOOKUP_RANGE before ``raw_end``, the most one raw
    read covers (``raw_end`` is as_of for a bucket still filling, off the minute).

    ``counted_from`` is where the bars began counting: the store's ``sli_held_from(pin.resolution,
    now=pin.as_of)``, the chart's own cut, None while it holds everything. The list never starts before
    it, so it never lists a span its bar left out. Where the bars are hours and a store keeps raw spans
    as long as its rollups (Postgres, memory), the bar the horizon cuts through counts from the next
    whole hour, up to 55 minutes after the horizon and its margin: the list starts there too, and
    nothing the bars counted is expired. Expired is only what the bars counted and the list can't read.

    Why the list starts later than the bars began counting (``cut_by``), for the panel's words: "kept"
    when retention binds, its horizon plus the margin at or after ``raw_end`` less the reach (a tie is
    "kept"); "reach" when only the reach does; None when the list starts where the bars began. On
    Postgres or ClickHouse keeping 7 days retention always binds: their horizon is the request's now less
    7 days, and ``raw_end`` is never after as_of. (The memory store's is where its last pass cut, which
    can be older, and spans after it are still there to read.) ``kept_days`` is RETENTION_RAW_DAYS while
    a horizon deletes spans, None while none does, and ``reach_days`` the reach's days.
    """
    end = raw_end(pin)
    reach_from = end - MAX_LOOKUP_RANGE
    kept_from = to_utc(horizon) + OPEN_MARGIN if horizon is not None else None
    kept_binds = kept_from is not None and kept_from >= reach_from
    cut = ceil_to(kept_from if kept_binds else reach_from, MINUTE)
    held_from, counted = cut, pin.start
    if counted_from is not None:
        held_from = max(held_from, to_utc(counted_from))
        counted = max(counted, to_utc(counted_from))
    cut_by: CutBy | None = None
    if cut > counted:
        cut_by = "kept" if kept_binds else "reach"
    return DrillTraces(
        kept_days=settings.retention_raw_days if horizon is not None else None,
        reach_days=MAX_LOOKUP_RANGE.days,
        held_from=held_from,
        expired=end <= held_from,
        partly_expired=counted < held_from < end,
        cut_by=cut_by,
    )


def raw_window(pin: Pin, traces: DrillTraces) -> tuple[datetime, datetime] | None:
    """The span end times a request list reads, [max(from, held_from), raw_end); None when none are held."""
    if traces.expired:
        return None
    return max(pin.start, traces.held_from), raw_end(pin)


def newest_cell(cells: Sequence[tuple[datetime, float]], limit: int) -> datetime | None:
    """The start of the cell where the rollup read's (start, bad weight) cells, added up newest first,
    reach ``limit``; None when they hold less."""
    reached = 0.0
    for cell_start, bad in sorted(cells, key=lambda cell: cell[0], reverse=True):
        reached += bad
        if reached >= limit:
            return to_utc(cell_start)
    return None


def newest_range(
    window: tuple[datetime, datetime], cells: Sequence[tuple[datetime, float]], limit: int,
) -> tuple[datetime, datetime]:
    """Where a newest-first list of ``limit`` bad spans looks inside ``window``.

    ``cells`` are the rollup read's (start, bad weight), weighing only spans the window holds (a live
    bucket's last cell, which also counts spans after as_of, weighs nothing). Added up newest first, the bad
    weight reaches ``limit`` in some cell (``newest_cell``): every newer bad span is after that cell's
    start, so the newest ``limit`` from there are the window's own. The whole window when the cells hold less. Sampled
    spans weigh more than one, so a read from there can come up short, and is then made over the whole
    window.
    """
    found = newest_cell(cells, limit)
    return (max(window[0], found), window[1]) if found is not None else window


def split_cell(
    cells: Sequence[tuple[datetime, float]], start: datetime, finer: Sequence[tuple[datetime, float]],
) -> list[tuple[datetime, float]]:
    """``cells`` with the one at ``start`` read finer: its bad weight as ``finer`` has it (the same cell in
    minutes), and whatever of it they don't hold left at its start. ``newest_range`` over them then starts
    no earlier than over ``cells``, and inside that cell where the minutes say: a whole service's read can't
    walk its spans in time order, so it reads a minute of them, not the cell's hour or day."""
    start = to_utc(start)
    whole = sum(bad for cell_start, bad in cells if to_utc(cell_start) == start)
    split = [(to_utc(cell_start), bad) for cell_start, bad in finer]
    rest = max(0.0, whole - math.fsum(bad for _, bad in split))
    return [*((s, bad) for s, bad in cells if to_utc(s) != start), *split, (start, rest)]


def slowest_bucket(latency: Mapping[int, float], limit: int, over_bucket: int | None = None) -> int | None:
    """The histogram bucket a slowest-first list of ``limit`` spans reads above, from the merged histogram
    of spans it chooses from (those above ``over_bucket``, all of them when None): all of them, or only
    some (the cells wholly inside its window), never any it doesn't.

    The highest bucket k whose weight at or above it reaches ``limit`` gives k − 1: every span below k
    is faster than all of those, so the slowest ``limit`` above k − 1 are the list's own. ``over_bucket``
    when the list needs every span it chooses from. Sampled spans weigh more than one, so a read above
    k − 1 can come up short, and is then made above ``over_bucket``.
    """
    weights = sorted(
        ((index, weight) for index, weight in latency.items() if over_bucket is None or index > over_bucket),
        reverse=True,
    )
    reached = 0.0
    for position, (index, weight) in enumerate(weights):
        reached += weight
        if reached >= limit:
            # The lowest bucket the list chooses from: it needs them all (and k − 1 of the zero bucket isn't one).
            return over_bucket if position == len(weights) - 1 else index - 1
    return over_bucket


def limited_by(traces: DrillTraces, stored: StoredSpans, matched: float, *, past_as_of: bool) -> list[LimitedBy]:
    """Every reason a request list can't cover what its bars count, in LIMITED_BY's order.

    ``matched`` is the bars' count of the list's population, ``stored`` what the count found among the
    stored spans. ``not_kept`` is for none of the others, and never when ``matched`` holds spans that ended
    after as_of, which the stored spans stop before (``past_as_of``: a bucket still filling's last cell as
    its rollups count it, read after the bar was drawn). Empty: every request the bars count is there.
    """
    reasons: set[LimitedBy] = set()
    if traces.expired:
        reasons.add("expired")
    if traces.partly_expired:
        reasons.add("expired_before")
    if stored.spans is None or stored.weight is None:
        reasons.add("uncounted")
    else:
        if stored.capped:
            reasons.add("capped")
        if stored.weight > stored.spans and not same_count(stored.weight, stored.spans):
            reasons.add("sampled")
        if not reasons and not past_as_of and stored.weight < matched and not same_count(stored.weight, matched):
            reasons.add("not_kept")
    return [reason for reason in LIMITED_BY if reason in reasons]


# -- the page ---------------------------------------------------------------------------


def check_page(limit: int) -> None:
    """A request list is 20, 40, 60, 80 or 100 long: "Show 20 more" adds a page, and at 100 only Open in
    Traces is left. Raises DrillRequestError (422) for any other length."""
    if limit % REQUEST_PAGE or not REQUEST_PAGE <= limit <= MAX_REQUESTS:
        raise DrillRequestError(f"limit must be a multiple of {REQUEST_PAGE} from {REQUEST_PAGE} to {MAX_REQUESTS}")


def _error_text(span: SpanRecord) -> str | None:
    """What went wrong, in a line: the status message, else the first exception event's message, else its
    type; cut to under 140 characters."""
    text = span.status_message.strip()
    if not text:
        exception = next((e for e in span.events if isinstance(e, Mapping) and e.get("name") == "exception"), None)
        attributes = exception.get("attributes") if exception is not None else None
        if isinstance(attributes, Mapping):
            found = attributes.get("exception.message") or attributes.get("exception.type")
            text = str(found).strip() if found is not None else ""
    if not text:
        return None
    return text if len(text) <= ERROR_CHARS else text[: ERROR_CHARS - 1] + "…"


def request_row(span: SpanRecord) -> DrillSpan:
    """A stored span as a request list's row: the status By status counts it under (``traces.status_key``:
    its gRPC code over an HTTP code it also has), so a row and its By status row name the same code, and no
    attribute maps."""
    scheme, code = status_key(span.attributes)
    return DrillSpan(
        trace_id=span.trace_id,
        span_id=span.span_id,
        operation=span.operation_name,
        span_kind=span.span_kind,
        start_time=span.start_time,
        end_time=span.end_time,
        duration_ms=span.duration_ms,
        status="error" if span.is_error else "ok" if span.status_code == 1 else "unset",
        scheme=scheme,
        code=code,
        error=_error_text(span),
        version=span.resource_attributes.get("service.version") or None,
        weight=span.sample_weight,
    )


def status_groups(groups: Sequence[SpanGroup] | None, matched: float, reasons: Sequence[LimitedBy]) -> DrillStatusGroups:
    """By status: the count's groups (none when it ran out of time), and, when the list can't cover what
    the bars count, the rest of ``matched`` under the first reason why, never below 0.

    ``matched`` is what the bars count, up to where the list stops: in a bucket still filling, its last cell
    up to as_of (``open_cell``), so the rest never holds what ended after as_of, which no reason explains.
    The rows and the rest add up to it, but for spans landing between the reads."""
    rows = list(groups or [])
    unattributed = None
    if reasons:
        unattributed = Unattributed(weight=max(0.0, matched - math.fsum(row.weight for row in rows)), reason=reasons[0])
    return DrillStatusGroups(by="status", rows=rows, unattributed=unattributed)


def more_listed(stored: StoredSpans, listed: int, limit: int) -> bool:
    """Whether a longer list would show more: more spans stored than ``limit``, or, when the count stopped
    (out of time, or at its cap), a page that came back full."""
    if stored.spans is not None and stored.spans > limit:
        return True
    return (stored.spans is None or stored.capped) and listed >= limit


# -- the gate ---------------------------------------------------------------------------


class _RawGate:
    """One event loop's turns at raw reads: the process's, and each tenant's while one of its reads
    holds or waits for one (then dropped, so the tenants seen don't pile up)."""

    def __init__(self) -> None:
        self.process = asyncio.Semaphore(settings.drill_raw_reads_per_process)
        self.per_tenant = settings.drill_raw_reads_per_tenant
        self.tenants: dict[str, asyncio.Semaphore] = {}
        self.readers: Counter[str] = Counter()


# A semaphore belongs to one event loop: a gate per loop, sized from the settings when it's first used.
_raw_gates: WeakKeyDictionary[asyncio.AbstractEventLoop, _RawGate] = WeakKeyDictionary()


def _raw_gate() -> _RawGate:
    loop = asyncio.get_running_loop()
    gate = _raw_gates.get(loop)
    if gate is None:
        gate = _raw_gates[loop] = _RawGate()
    return gate


async def _take(turns: asyncio.Semaphore, deadline: float) -> None:
    if not turns.locked():
        await turns.acquire()  # free: taken at once, however little of the wait is left
        return
    try:
        await asyncio.wait_for(turns.acquire(), timeout=deadline - asyncio.get_running_loop().time())
    except asyncio.TimeoutError:
        raise DrillBusyError("Too many drill-down reads at once; try again shortly") from None


@asynccontextmanager
async def raw_slot(tenant_id: str) -> AsyncIterator[None]:
    """A turn at a raw read: one of the tenant's, then one of the process's, within RAW_SLOT_WAIT in all,
    else DrillBusyError. The tenant's comes first, so reads waiting on their own tenant hold none of the
    process's turns. The rate limiter counts requests, not their cost: this keeps a crowd on one tenant
    from taking the store from the built-in agents' reads."""
    gate = _raw_gate()
    deadline = asyncio.get_running_loop().time() + RAW_SLOT_WAIT.total_seconds()
    turns = gate.tenants.get(tenant_id)
    if turns is None:
        turns = gate.tenants[tenant_id] = asyncio.Semaphore(gate.per_tenant)
    gate.readers[tenant_id] += 1
    try:
        await _take(turns, deadline)
        try:
            await _take(gate.process, deadline)
            try:
                yield
            finally:
                gate.process.release()
        finally:
            turns.release()
    finally:
        gate.readers[tenant_id] -= 1
        if not gate.readers[tenant_id]:
            del gate.readers[tenant_id], gate.tenants[tenant_id]
