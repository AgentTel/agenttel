"""A chart drill-down's plan, in platform/drill.py: the pin, By time's bars, the two clocks and the
gate on raw reads.

    chart response ─▶ parse_pin ─▶ Pin (from, to, step, resolution, as_of)
                                    ├─ bars_for / minute_bars / regroup: ≤ 60 bars adding up to the selection
                                    ├─ open_cell, open_tail: a bucket still filling's cell holding as_of, up
                                    │  to as_of, and what its rollups hold past it
                                    ├─ held_traces (the request's own now) ─▶ raw_window, newest_range
                                    │  (newest_cell, split_cell), slowest_bucket, limited_by
                                    └─ raw_slot: 2 a tenant, 4 a process, 429 past them

Nothing here reads a store: the reads that use the plan come with the routes, and are tested there.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from agenttel_server.api.telemetry_errors import register_telemetry_error_handlers
from agenttel_server.config import Settings, settings
from agenttel_server.models.drill import LIMITED_BY, DrillTraces, StoredSpans, Unattributed
from agenttel_server.models.telemetry_store import SliBucket, SliSet, SpanGroup, SpanRecord
from agenttel_server.platform import drill
from agenttel_server.platform.drill import (
    LADDER,
    MAX_BARS,
    OPEN_MARGIN,
    SETTLE,
    BarPlan,
    DrillBusyError,
    DrillRequestError,
    Pin,
    after_as_of,
    bars_for,
    held_traces,
    limited_by,
    merge_buckets,
    minute_bars,
    more_listed,
    named_widths,
    newest_cell,
    newest_range,
    open_cell,
    open_tail,
    parse_pin,
    raw_end,
    raw_window,
    regroup,
    request_row,
    same_count,
    slowest_bucket,
    split_cell,
    status_groups,
)
from agenttel_server.platform.slo.charts import RANGE_STEPS
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import MAX_BREAKDOWN_BUCKETS, MAX_LOOKUP_RANGE
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, ceil_to, floor_to
from agenttel_server.platform.time_range import CLOCK_SKEW

UTC = timezone.utc
AS_OF = datetime(2026, 11, 12, 16, 2, 13, 418000, tzinfo=UTC)
NOW = AS_OF + timedelta(seconds=1)  # the drill request, a second after the chart's read
# Where a store keeping 7 days of raw spans began counting each resolution's bars as of the chart (its
# sli_held_from at as_of), and where ClickHouse's rollups did, whose hours outlive the raw spans by a year.
KEPT_MINUTES, KEPT_HOURS = ceil_to(AS_OF - timedelta(days=7), MINUTE), ceil_to(AS_OF - timedelta(days=7), HOUR)
ROLLUP_HOURS = ceil_to(AS_OF - timedelta(days=395), HOUR)


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _pin(start: str, end: str, step: int, resolution: int, as_of: datetime = AS_OF) -> Pin:
    return Pin(
        start=_t(start), end=_t(end), step=timedelta(seconds=step), resolution=timedelta(seconds=resolution), as_of=as_of,
    )


# -- the pin ---------------------------------------------------------------------------


def test_a_charts_bucket_pins_as_its_response_says():
    pin = parse_pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, "2026-11-12T16:02:13.418Z", now=NOW)

    assert pin == Pin(
        start=_t("2026-11-12T14:30:00Z"), end=_t("2026-11-12T14:45:00Z"), step=timedelta(minutes=15),
        resolution=MINUTE, as_of=AS_OF,
    )
    assert pin.buckets == 1 and not pin.in_progress and not pin.settling


@pytest.mark.parametrize(("args", "says"), [
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 300, AS_OF), "resolution must be 60 or 3600"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 0, AS_OF), "resolution must be 60 or 3600"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 0, 60, AS_OF), "step must be"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", -900, 60, AS_OF), "step must be"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 90, 60, AS_OF), "step must be"),
    (("2026-11-12T14:00:00Z", "2026-11-12T14:30:00Z", 1800, 3600, AS_OF), "step must be"),
    (("2026-11-12T00:00:00Z", "2026-11-12T14:00:00Z", 8 * 86400, 3600, AS_OF), "step must be"),
    (("2026-11-12T14:31:00Z", "2026-11-12T14:46:00Z", 900, 60, AS_OF), "from must be the start of one of the chart's buckets"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:30:00Z", 900, 60, AS_OF), "to must be after from"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:15:00Z", 900, 60, AS_OF), "to must be after from"),
    (("2026-11-12T16:00:00Z", "2026-11-12T16:04:00Z", 900, 60, AS_OF), "to can't be after the chart's as_of"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, NOW - timedelta(hours=1, seconds=1)), "the chart is out of date"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, NOW + timedelta(minutes=2)), "as_of is in the future"),
    (("2026-08-12T00:00:00Z", "2026-11-12T00:00:00Z", 86400, 3600, AS_OF), "a selection covers at most 90 days"),
    (("2026-11-05T16:00:00Z", "2026-11-12T16:01:00Z", 60, 60, AS_OF), f"at most {MAX_BREAKDOWN_BUCKETS}"),
    # Every minute of a 7-day chart is more buckets than any chart draws, and than a breakdown reads.
    (("2026-11-05T16:00:00Z", "2026-11-12T16:00:00Z", 60, 60, AS_OF), f"at most {MAX_BREAKDOWN_BUCKETS}"),
    (("2026-11-12T09:20:00Z", "2026-11-12T16:02:00Z", 60, 60, AS_OF), f"at most {MAX_BREAKDOWN_BUCKETS}"),
    (("now-1h", "2026-11-12T14:45:00Z", 900, 60, AS_OF), "from must be an ISO 8601 time"),
    (("2026-11-12T14:30:00Z", "soon", 900, 60, AS_OF), "to must be an ISO 8601 time"),
    (("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, "now"), "as_of must be an ISO 8601 time"),
    (("2026-11-12T14:30:00Z", "9999-12-31T23:59:59-23:00", 900, 60, AS_OF), "to must be an ISO 8601 time"),
    # Before any chart's range, and before a week's grid can be found on the calendar: never a 500.
    (("0001-01-01T00:00:00Z", "2026-11-12T14:45:00Z", 604800, 3600, AS_OF), "from can't be before 1970"),
    (("0001-01-01T00:00:00Z", "0001-01-02T00:00:00Z", 604800, 3600, AS_OF), "from can't be before 1970"),
    # Minutes from 90 days back: no chart reads them, and its reads would scan 90 days of minute rollups.
    (("2026-08-14T00:00:00Z", "2026-11-12T00:00:00Z", 21600, 60, AS_OF), "whole minutes only within 7 days"),
    # The hour before the 7-day chart's first bucket.
    (("2026-11-05T15:00:00Z", "2026-11-05T16:00:00Z", 3600, 60, AS_OF), "whole minutes only within 7 days"),
    # Minutes at a step no chart reading them has: their reads would scan up to 14 days of minute rollups.
    (("2026-11-05T00:00:00Z", "2026-11-12T00:00:00Z", 604800, 60, AS_OF), "whole minutes at a step of at most a day"),
    (("2026-11-11T00:00:00Z", AS_OF.isoformat(), 172800, 60, AS_OF), "whole minutes at a step of at most a day"),
])
def test_a_pin_no_chart_could_send_is_refused(args, says):
    *times, as_of = args
    as_of = as_of.isoformat() if isinstance(as_of, datetime) else as_of

    with pytest.raises(DrillRequestError, match=says):
        parse_pin(*times, as_of, now=NOW)


@pytest.mark.parametrize(("from_", "to", "step", "resolution", "as_of"), [
    # The 90-day chart dragged whole: its first bucket starts up to a day before the page's from.
    ("2026-08-14T00:00:00Z", AS_OF.isoformat(), 86400, 3600, AS_OF),
    # 90 days and a step, as a client a minute off asked for its 90 days.
    ("2026-08-13T00:00:00Z", "2026-11-12T00:00:00Z", 86400, 3600, AS_OF),
    # A to a little after as_of, from a clock a little off.
    ("2026-11-12T16:00:00Z", (AS_OF + timedelta(seconds=30)).isoformat(), 900, 60, AS_OF),
    # A chart read an hour ago, to the second.
    ("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, NOW - timedelta(hours=1)),
    # A custom range's 400 minutes, and one more for its start off the minute: the most buckets a chart has.
    ("2026-11-12T09:21:00Z", "2026-11-12T16:02:00Z", 60, 60, AS_OF),
    # The 7-day chart dragged whole: 169 hours.
    ("2026-11-05T16:00:00Z", AS_OF.isoformat(), 3600, 60, AS_OF),
    # A step that isn't on the ladder: a status bar's 168-minute slices.
    ("2026-11-12T11:12:00Z", "2026-11-12T14:00:00Z", 10080, 60, AS_OF),
    # A day in minutes: a service chart over 7 days asked at 1d, its first bucket starting before 7 days back.
    ("2026-11-05T00:00:00Z", "2026-11-06T00:00:00Z", 86400, 60, AS_OF),
    # The 7-day chart's first bucket, which starts before 7 days back: the chart read it in minutes.
    ("2026-11-05T16:00:00Z", "2026-11-05T17:00:00Z", 3600, 60, AS_OF),
    # A chart from 1970 on, in hours.
    ("1970-01-01T00:00:00Z", "1970-01-02T00:00:00Z", 86400, 3600, AS_OF),
])
def test_a_pin_a_chart_could_send_is_taken(from_, to, step, resolution, as_of):
    pin = parse_pin(from_, to, step, resolution, as_of.isoformat(), now=NOW)

    assert (pin.start, pin.end, pin.as_of) == (_t(from_), _t(to), as_of)


def test_an_slo_charts_first_bar_pins_from_inside_its_bucket():
    """The 30-day chart read at 16:02 counts from 16:00, inside its 12:00 bucket. Its pin is taken only where
    the route says the chart counts from there (from_inside), still holds that one bucket and closes when it
    does. Off the resolution's grid, no chart counts from there either."""
    first = ("2026-10-13T16:00:00Z", "2026-10-13T18:00:00Z", 21600, 3600, AS_OF.isoformat())

    pin = parse_pin(*first, now=NOW, from_inside=True)

    assert (pin.start, pin.grid_start, pin.end) == (
        _t("2026-10-13T16:00:00Z"), _t("2026-10-13T12:00:00Z"), _t("2026-10-13T18:00:00Z"),
    )
    assert (pin.buckets, pin.closes) == (1, _t("2026-10-13T18:00:00Z"))
    to_now = parse_pin(first[0], AS_OF.isoformat(), *first[2:], now=NOW, from_inside=True)
    assert (to_now.buckets, to_now.closes) == (121, _t("2026-11-12T18:00:00Z"))
    for bad, inside in ((first, False), (("2026-10-13T16:01:00Z", *first[1:]), True)):
        with pytest.raises(DrillRequestError, match="from must be the start of one of the chart's buckets"):
            parse_pin(*bad, now=NOW, from_inside=inside)


def test_pin_times_are_utc_and_a_naive_one_is_utc():
    pin = parse_pin("2026-11-12T15:30:00+01:00", "2026-11-12T14:45:00", 900, 60, "2026-11-12T17:02:13.418+01:00", now=NOW)

    assert pin.start == _t("2026-11-12T14:30:00Z") and pin.end == _t("2026-11-12T14:45:00Z") and pin.as_of == AS_OF
    assert pin.start.tzinfo == UTC and pin.end.tzinfo == UTC


@pytest.mark.parametrize(("start", "end", "step", "as_of", "in_progress", "settling"), [
    # The chart's last bucket, cut at its as_of: still filling.
    ("2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, AS_OF, True, False),
    # A drag ending on it.
    ("2026-11-12T15:30:00Z", AS_OF.isoformat(), 900, AS_OF, True, False),
    # Closed 2 min 13 s before the chart read it: late spans can still land.
    ("2026-11-12T15:45:00Z", "2026-11-12T16:00:00Z", 900, AS_OF, False, True),
    # Closed as the chart read it.
    ("2026-11-12T15:45:00Z", "2026-11-12T16:00:00Z", 900, _t("2026-11-12T16:00:00Z"), False, True),
    # Closed SETTLE before: settled.
    ("2026-11-12T15:45:00Z", "2026-11-12T16:00:00Z", 900, _t("2026-11-12T16:00:00Z") + SETTLE, False, False),
    ("2026-11-12T15:30:00Z", "2026-11-12T15:45:00Z", 900, AS_OF, False, False),
    # An hourly chart's last bucket: its nominal end is 17:00.
    ("2026-11-12T16:00:00Z", AS_OF.isoformat(), 3600, AS_OF, True, False),
])
def test_a_selection_is_in_progress_settling_or_settled(start, end, step, as_of, in_progress, settling):
    pin = _pin(start, end, step, 60, as_of)

    assert (pin.in_progress, pin.settling) == (in_progress, settling)


def test_same_count_is_equal_within_float_order():
    assert same_count(0.1 + 0.2, 0.3)
    assert same_count(402.0, 402.4) and not same_count(402.0, 402.6)
    assert same_count(1e12, 1e12 + 900) and not same_count(1e12, 1e12 + 1100)
    assert same_count(sum([0.1] * 10), 1.0) and not same_count(0.0, 1.0)


# -- By time ---------------------------------------------------------------------------


def test_the_bar_ladder_is_the_charts_steps_each_dividing_the_next():
    assert set(LADDER) == set(RANGE_STEPS.values())
    assert list(LADDER) == sorted(LADDER)
    assert all(not bigger % smaller for smaller, bigger in zip(LADDER, LADDER[1:]))


BARS = [
    # (selection, from, to, step, resolution, finest) -> (bar width, cell, anchored, bars)
    ("a 15-minute bucket", "2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60, 60, (60, 60, "epoch", 15)),
    ("a 6-hour bucket, 30-day chart, in minutes", "2026-11-12T06:00:00Z", "2026-11-12T12:00:00Z", 21600, 3600, 60,
     (900, 900, "epoch", 24)),
    ("a 6-hour bucket, 30-day chart, in hours", "2026-11-12T06:00:00Z", "2026-11-12T12:00:00Z", 21600, 3600, 3600,
     (3600, 3600, "epoch", 6)),
    ("a 1-day bucket", "2026-11-11T00:00:00Z", "2026-11-12T00:00:00Z", 86400, 3600, 3600, (3600, 3600, "epoch", 24)),
    ("a 1-hour bucket, 7-day chart", "2026-11-12T10:00:00Z", "2026-11-12T11:00:00Z", 3600, 60, 60, (60, 60, "epoch", 60)),
    ("a 45-minute drag, 15-minute chart", "2026-11-12T14:15:00Z", "2026-11-12T15:00:00Z", 900, 60, 60,
     (60, 60, "epoch", 45)),
    ("90 daily buckets", "2026-08-14T00:00:00Z", "2026-11-12T00:00:00Z", 86400, 3600, 3600,
     (2 * 86400, 86400, "from", 45)),
    ("the 90-day chart, its last bucket filling", "2026-08-14T00:00:00Z", AS_OF.isoformat(), 86400, 3600, 3600,
     (2 * 86400, 86400, "from", 46)),
    ("a 1-minute bucket", "2026-11-12T14:30:00Z", "2026-11-12T14:31:00Z", 60, 60, 60, (60, 60, "epoch", 1)),
    ("the last 15-minute bucket, cut at as_of", "2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, 60, 60,
     (60, 60, "epoch", 3)),
    ("a service chart's 6-minute bucket", "2026-11-12T14:30:00Z", "2026-11-12T14:36:00Z", 360, 60, 60,
     (60, 60, "epoch", 6)),
    # A step off the ladder: 5-minute bars from the slice's start, read from its minutes.
    ("a 168-minute status slice", "2026-11-12T11:12:00Z", "2026-11-12T14:00:00Z", 10080, 60, 60,
     (300, 60, "from", 34)),
    ("61 one-minute buckets", "2026-11-12T14:00:00Z", "2026-11-12T15:01:00Z", 60, 60, 60, (300, 60, "from", 13)),
    ("30 days of 6-hour buckets", "2026-10-13T00:00:00Z", "2026-11-12T00:00:00Z", 21600, 3600, 3600,
     (86400, 21600, "from", 30)),
]


@pytest.mark.parametrize(("start", "end", "step", "resolution", "finest", "expected"),
                         [case[1:] for case in BARS], ids=[case[0] for case in BARS])
def test_by_time_bars(start, end, step, resolution, finest, expected):
    pin = _pin(start, end, step, resolution)
    width, cell, anchored, count = expected

    bars = bars_for(pin, timedelta(seconds=finest))

    assert bars == BarPlan(width=timedelta(seconds=width), cell=timedelta(seconds=cell), anchored=anchored)
    assert bars.count(pin) == count


def _named(width: timedelta) -> bool:
    """A width the panel has words for: By minute, By 5 minutes, By 15 minutes, By hour, By 6 hours, By day,
    By {n} days."""
    return width in LADDER or (width >= DAY and not width % DAY)


def _finer(width: timedelta, finest: timedelta) -> list[timedelta]:
    """The named widths finer than ``width`` and no finer than ``finest``, finest first."""
    found = []
    for named in named_widths():
        if named >= width:
            return found
        if named >= finest:
            found.append(named)
    return found


def test_the_named_widths_are_the_ladder_then_whole_days():
    widths = named_widths()
    assert [next(widths) for _ in range(9)] == [*LADDER, 2 * DAY, 3 * DAY, 4 * DAY]
    assert all(_named(width) for width in LADDER) and not _named(2 * HOUR) and not _named(36 * HOUR)


# Chart steps: the ladder's (the SLO charts', and the service page's, which asks for a ladder resolution),
# and some off it: a status bar's slices of 6, 24 or 168 minutes, 12 or 36 hours, and a service chart's 4 or 28
# minutes or 2 hours, as a client that asks for no resolution gets.
STEPS = [60, 300, 900, 3600, 21600, 86400, 240, 360, 1440, 1680, 7200, 10080, 43200, 129600]


@pytest.mark.parametrize("step", STEPS)
def test_bars_are_always_a_named_width_and_never_pass_sixty(step):
    """Whatever the step and however many buckets: a width the panel has words for, at most 60 bars, no finer
    than the cells are read at, from cells that tile the selection and every bar and that one breakdown reads.
    On a ladder step it's the smallest named width that keeps the selection to 60 bars; off it, a finer one
    keeping it to 60 is passed over only for cells a breakdown can't read."""
    rng = random.Random(step)
    chart_step = timedelta(seconds=step)
    resolution = HOUR if not chart_step % HOUR else MINUTE
    start = floor_to(_t("2026-11-01T00:00:00Z"), chart_step)
    counts = {*range(1, 66), 89, 90, 91, 119, 120, 121, 129, 179, 180, 181, 239, 240, 241, 299, 300, 301, 359,
              360, 361, 400, 401, *(rng.randrange(1, 402) for _ in range(40))}
    for buckets in sorted(counts):
        for cut in (timedelta(0), chart_step // 3):  # a last bucket cut short, as at as_of
            end = start + buckets * chart_step - cut
            pin = Pin(start=start, end=end, step=chart_step, resolution=resolution, as_of=end)
            length = end - start
            for finest in {resolution, MINUTE}:
                bars = bars_for(pin, finest)
                case = f"{buckets} buckets of {chart_step}, cut {cut}, finest {finest}: {bars}"
                assert _named(bars.width), case
                assert 1 <= bars.count(pin) <= MAX_BARS and bars.width >= finest, case
                assert not pin.step % bars.cell and not bars.cell % finest, case
                assert bars.count(pin) == 1 or not bars.width % bars.cell, case
                assert -(-length // bars.cell) <= MAX_BREAKDOWN_BUCKETS, case
                assert (bars.anchored == "epoch") == (bars.cell == bars.width), case
                finer = [w for w in _finer(bars.width, finest) if w * MAX_BARS >= length]
                if chart_step in LADDER:
                    assert not finer, case
                for width in finer:  # passed over: its cells are more than a breakdown reads
                    assert -(-length // drill._common(width, pin.step)) > MAX_BREAKDOWN_BUCKETS, case
                drawn = regroup([_cell(t, total=1.0) for t in _starts(pin, bars.cell)], pin, bars)
                assert drawn[0].start == pin.start and drawn[-1].end == pin.end, case
                assert all(a.end == b.start for a, b in zip(drawn, drawn[1:])), case
                assert sum(bar.bucket.total for bar in drawn) == len(_starts(pin, bars.cell)), case


# (chart step, the finest the cells are read at) -> (buckets, By time's bar width) either side of every place the
# width changes, up to the most buckets a pin holds: within 60 buckets one bar a cell, on the epoch's grid; past
# them bars of whole buckets, from the selection's start.
WIDTH_EDGES = {
    (60, 60): [(1, MINUTE), (60, MINUTE), (61, 5 * MINUTE), (300, 5 * MINUTE), (301, 15 * MINUTE), (401, 15 * MINUTE)],
    (300, 60): [(1, MINUTE), (12, MINUTE), (13, 5 * MINUTE), (60, 5 * MINUTE), (61, 15 * MINUTE), (180, 15 * MINUTE),
                (181, HOUR), (401, HOUR)],
    (900, 60): [(1, MINUTE), (4, MINUTE), (5, 5 * MINUTE), (20, 5 * MINUTE), (21, 15 * MINUTE), (60, 15 * MINUTE),
                (61, HOUR), (240, HOUR), (241, 6 * HOUR), (401, 6 * HOUR)],
    (3600, 60): [(1, MINUTE), (2, 5 * MINUTE), (5, 5 * MINUTE), (6, 15 * MINUTE), (15, 15 * MINUTE), (16, HOUR),
                 (60, HOUR), (61, 6 * HOUR), (360, 6 * HOUR), (361, DAY), (401, DAY)],
    (3600, 3600): [(1, HOUR), (60, HOUR), (61, 6 * HOUR), (360, 6 * HOUR), (361, DAY), (401, DAY)],
    (21600, 60): [(1, 15 * MINUTE), (2, 15 * MINUTE), (3, HOUR), (10, HOUR), (11, 6 * HOUR), (60, 6 * HOUR),
                  (61, DAY), (240, DAY), (241, 2 * DAY), (401, 2 * DAY)],
    (21600, 3600): [(1, HOUR), (10, HOUR), (11, 6 * HOUR), (60, 6 * HOUR), (61, DAY), (240, DAY), (241, 2 * DAY),
                    (401, 2 * DAY)],
    (86400, 3600): [(1, HOUR), (2, HOUR), (3, 6 * HOUR), (15, 6 * HOUR), (16, DAY), (60, DAY), (61, 2 * DAY),
                    (120, 2 * DAY), (121, 3 * DAY), (180, 3 * DAY), (181, 4 * DAY), (240, 4 * DAY), (241, 5 * DAY),
                    (300, 5 * DAY), (301, 6 * DAY), (360, 6 * DAY), (361, 7 * DAY), (401, 7 * DAY)],
}


@pytest.mark.parametrize(("step", "finest", "buckets", "width"), [
    (step, finest, buckets, width) for (step, finest), edges in WIDTH_EDGES.items() for buckets, width in edges
])
def test_by_times_width_is_the_smallest_named_one_that_keeps_sixty_bars(step, finest, buckets, width):
    start = floor_to(_t("2026-08-14T00:00:00Z"), timedelta(seconds=step))
    end = start + buckets * timedelta(seconds=step)
    pin = Pin(start=start, end=end, step=timedelta(seconds=step), resolution=timedelta(seconds=finest), as_of=end)

    bars = bars_for(pin, pin.resolution)

    within = buckets <= MAX_BARS
    assert bars == BarPlan(width=width, cell=width if within else pin.step, anchored="epoch" if within else "from")
    assert bars.count(pin) <= MAX_BARS
    finer = _finer(width, pin.resolution)
    assert not finer or -(-(end - start) // finer[-1]) > MAX_BARS  # the next finer one passes 60 bars


def test_a_step_off_the_ladder_still_takes_a_named_width():
    """A status bar's slices, or a step a client asks for: bars of a named width from the selection's start,
    from cells both it and the step are whole numbers of, so a bar can cut through the chart's buckets. A finer
    width whose cells are more than a breakdown reads is passed over, at worst for one bar."""

    def bars(step: timedelta, buckets: int, resolution: timedelta = MINUTE) -> tuple[BarPlan, int]:
        start = floor_to(_t("2026-11-01T00:00:00Z"), step)
        pin = Pin(start=start, end=start + buckets * step, step=step, resolution=resolution, as_of=start + buckets * step)
        plan = bars_for(pin, resolution)
        return plan, plan.count(pin)

    # 20 six-minute buckets: one a bar was "By 6 minutes", which the panel has no words for.
    assert bars(6 * MINUTE, 20) == (BarPlan(width=5 * MINUTE, cell=MINUTE, anchored="from"), 24)
    # 61 of them: 15 minutes are whole 3-minute cells, where whole buckets made it an hour.
    assert bars(6 * MINUTE, 61) == (BarPlan(width=15 * MINUTE, cell=3 * MINUTE, anchored="from"), 25)
    # A 7-day status bar's slice, and the 24-hour bar's 60 slices.
    assert bars(168 * MINUTE, 1) == (BarPlan(width=5 * MINUTE, cell=MINUTE, anchored="from"), 34)
    assert bars(24 * MINUTE, 60) == (BarPlan(width=HOUR, cell=12 * MINUTE, anchored="from"), 24)
    # The 90-day bar's 60 slices of 36 hours, in hours.
    assert bars(36 * HOUR, 60, HOUR) == (BarPlan(width=2 * DAY, cell=12 * HOUR, anchored="from"), 45)
    # 61 slices of 168 minutes: 6 hours or a day would read 427 cells of 24 minutes, and 7 days is 60 slices.
    assert bars(168 * MINUTE, 61) == (BarPlan(width=7 * DAY, cell=168 * MINUTE, anchored="from"), 2)
    assert bars(168 * MINUTE, 60) == (BarPlan(width=7 * DAY, cell=168 * MINUTE, anchored="from"), 1)
    # 60 slices of 7 minutes: 15 minutes to a day would read 420 one-minute cells, and the first width holding
    # the whole selection, a day, is one bar of the chart's own slices, not the 7 days its slices tile.
    assert bars(7 * MINUTE, 60) == (BarPlan(width=DAY, cell=7 * MINUTE, anchored="from"), 1)


def test_minutes_inside_an_hourly_charts_bucket():
    six_hours = _pin("2026-11-12T06:00:00Z", "2026-11-12T12:00:00Z", 21600, 3600)

    assert minute_bars(six_hours, None) == BarPlan(width=15 * MINUTE, cell=15 * MINUTE, anchored="epoch")
    assert minute_bars(six_hours, _t("2026-11-05T16:03:00Z")) == bars_for(six_hours, MINUTE)
    # The store no longer holds its first minutes.
    assert minute_bars(six_hours, _t("2026-11-12T06:01:00Z")) is None
    # Still filling: it ends at as_of, not on the hour. And when its to is the hour's end, a clock a little off,
    # its last hour is still the chart's, the cell its drill counts to as_of (open_cell).
    assert minute_bars(_pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600), None) is None
    late_in_the_hour = AS_OF.replace(minute=59, second=30)
    on_the_hour = _pin("2026-11-12T12:00:00Z", "2026-11-12T17:00:00Z", 21600, 3600, as_of=late_in_the_hour)
    assert on_the_hour.in_progress and minute_bars(on_the_hour, None) is None
    # A range whose to is on the hour before as_of, inside a bucket closing later: in progress, but its last
    # cell counts nothing past as_of, so its minutes count what its hours did.
    cut = _pin("2026-11-12T12:00:00Z", "2026-11-12T16:00:00Z", 21600, 3600)
    assert cut.in_progress and after_as_of(cut) is None
    assert minute_bars(cut, None) == BarPlan(width=5 * MINUTE, cell=5 * MINUTE, anchored="epoch")
    # Two 6-hour buckets: 48 bars of 15 minutes.
    two = _pin("2026-11-11T00:00:00Z", "2026-11-11T12:00:00Z", 21600, 3600)
    assert minute_bars(two, None) == BarPlan(width=15 * MINUTE, cell=15 * MINUTE, anchored="epoch")
    assert minute_bars(two, None).count(two) == 48
    # Hours are already as fine as 60 bars allow: a day, or three days of 6-hour buckets.
    assert minute_bars(_pin("2026-11-11T00:00:00Z", "2026-11-12T00:00:00Z", 86400, 3600), None) is None
    assert minute_bars(_pin("2026-11-09T00:00:00Z", "2026-11-12T00:00:00Z", 21600, 3600), None) is None
    # A chart read in minutes needs no second read.
    assert minute_bars(_pin("2026-11-12T10:00:00Z", "2026-11-12T11:00:00Z", 3600, 60), None) is None


def _starts(pin: Pin, step: timedelta) -> list[datetime]:
    starts, current = [], pin.start
    while current < pin.end:
        starts.append(current)
        current += step
    return starts


def _cell(start: datetime, total: float = 0.0, errors: float = 0.0, latency: dict[int, float] | None = None) -> SliBucket:
    return SliBucket(
        start=start, total=total, errors=errors, latency_p99_ms=None, latency=latency if latency is not None else {},
        sli_set=SliSet.SERVED, entry_lookback_days=90,
    )


def test_a_long_drag_regroups_the_charts_buckets_from_its_start():
    pin = _pin("2026-08-14T00:00:00Z", AS_OF.isoformat(), 86400, 3600)  # the 90-day chart, all 91 buckets
    rng = random.Random(7)
    cells = [
        _cell(start, total=rng.choice([0, 3.5, 120, 9000.25]), errors=rng.choice([0, 0.5, 7]),
              latency={rng.randrange(150, 350): rng.choice([1.0, 2.5])})
        for start in _starts(pin, DAY)
    ]
    plan = bars_for(pin, pin.resolution)

    bars = regroup(cells, pin, plan)

    assert len(bars) == 46 and plan.anchored == "from"
    assert [bar.start for bar in bars] == [pin.start + i * 2 * DAY for i in range(46)]
    assert bars[-1].start == _t("2026-11-12T00:00:00Z") and bars[-1].end == AS_OF  # one day, cut at as_of
    assert sum(bar.bucket.total for bar in bars) == pytest.approx(sum(cell.total for cell in cells))
    assert sum(bar.bucket.errors for bar in bars) == pytest.approx(sum(cell.errors for cell in cells))
    whole = histogram.merge(cell.latency for cell in cells)
    assert histogram.merge(bar.bucket.latency for bar in bars) == pytest.approx(whole)
    first = histogram.merge([cells[0].latency, cells[1].latency])
    assert bars[0].bucket.latency == pytest.approx(first)
    assert bars[0].bucket.latency_p99_ms == (histogram.quantile(first, 0.99) if bars[0].bucket.total else None)
    assert {bar.bucket.sli_set for bar in bars} == {SliSet.SERVED}


def test_cells_on_the_epochs_grid_are_the_bars():
    pin = _pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)
    cells = [_cell(start, total=i + 1, errors=i % 3, latency={200 + i: 1.0}) for i, start in enumerate(_starts(pin, MINUTE))]

    bars = regroup(cells, pin, bars_for(pin, MINUTE))

    assert [(b.start, b.end - b.start, b.bucket.total, b.bucket.errors) for b in bars] == [
        (c.start, MINUTE, c.total, c.errors) for c in cells
    ]


@pytest.mark.parametrize(("what", "start", "end", "step", "finest", "expected"), [
    # (width, anchored, how many bars, the first bar's end)
    ("a 6-hour bucket from its fifth hour, in hours", "2026-10-13T16:00:00Z", "2026-10-13T18:00:00Z", 21600, 3600,
     (HOUR, "epoch", 2, "2026-10-13T17:00:00Z")),
    ("the same in minutes", "2026-10-13T16:00:00Z", "2026-10-13T18:00:00Z", 21600, 60,
     (15 * MINUTE, "epoch", 8, "2026-10-13T16:15:00Z")),
    ("60 one-day buckets, the first from its afternoon", "2026-08-14T16:00:00Z", "2026-10-13T00:00:00Z", 86400, 3600,
     (DAY, "epoch", 60, "2026-08-15T00:00:00Z")),
    # 61 buckets but under 60 days: measured from 16:00 it read as 60 one-day bars, and drew 61.
    ("61 one-day buckets, the first from its afternoon and the last to its morning", "2026-08-14T16:00:00Z", "2026-10-13T10:00:00Z", 86400, 3600,
     (2 * DAY, "from", 31, "2026-08-16T00:00:00Z")),
])
def test_bars_from_inside_the_first_bucket_tile_the_selection(what, start, end, step, finest, expected):
    """A selection holding an SLO chart's first bucket starts inside it. Its bars sit where the bucket's do, the
    first starting at the selection's start, with none before it and never more than 60, and hold every cell."""
    pin = _pin(start, end, step, 3600)
    width, anchored, count, first_end = expected
    bars = bars_for(pin, timedelta(seconds=finest))
    cells = [_cell(at, total=1.0) for at in _starts(replace(pin, start=floor_to(pin.start, bars.cell)), bars.cell)]

    drawn = regroup(cells, pin, bars)

    assert (bars.width, bars.anchored, len(drawn)) == (width, anchored, count)
    assert len(drawn) <= MAX_BARS
    assert (drawn[0].start, drawn[0].end, drawn[-1].end) == (pin.start, _t(first_end), pin.end)
    assert all(a.end == b.start for a, b in zip(drawn, drawn[1:]))
    assert sum(bar.bucket.total for bar in drawn) == len(cells)
    with pytest.raises(ValueError, match="outside the selection"):
        regroup([_cell(cells[0].start - bars.cell, total=3)], pin, bars)


def test_a_cell_outside_the_selection_is_never_dropped():
    pin = _pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)

    with pytest.raises(ValueError, match="outside the selection"):
        regroup([_cell(_t("2026-11-12T14:45:00Z"), total=3)], pin, bars_for(pin, MINUTE))
    with pytest.raises(ValueError, match="outside the selection"):
        regroup([_cell(_t("2026-11-12T14:29:00Z"), total=3)], pin, bars_for(pin, MINUTE))


def test_merged_percentiles_come_from_the_merged_histogram():
    a = _cell(_t("2026-11-12T14:30:00Z"), total=99, latency={100: 99.0})
    b = _cell(_t("2026-11-12T14:31:00Z"), total=2, latency={400: 2.0})

    merged = merge_buckets([a, b], a.start)

    assert merged.total == 101 and merged.latency == {100: 99.0, 400: 2.0}
    assert merged.latency_p99_ms == histogram.bucket_value(400)
    assert merged.latency_p50_ms == histogram.bucket_value(100)
    # Without histograms there's no percentile to read, never one from the parts' own.
    no_latency = merge_buckets([a, b.model_copy(update={"latency": None, "latency_p99_ms": 5000.0})], a.start)
    assert no_latency.latency is None and no_latency.latency_p99_ms is None
    empty = merge_buckets([], a.start)
    assert (empty.total, empty.errors, empty.latency_p99_ms) == (0.0, 0.0, None)


# -- the raw spans: the held clock ------------------------------------------------------


def test_the_held_clock_starts_the_list_after_retention_with_a_margin():
    pin = _pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)

    traces = held_traces(pin, NOW - timedelta(days=7), counted_from=KEPT_MINUTES)

    # 16:02:14.418 seven days back, OPEN_MARGIN on, to the next whole minute.
    assert timedelta(minutes=5) == OPEN_MARGIN
    assert traces == DrillTraces(
        kept_days=settings.retention_raw_days, reach_days=7, held_from=_t("2026-11-05T16:08:00Z"), expired=False,
        partly_expired=False, cut_by=None,
    )
    assert raw_window(pin, traces) == (pin.start, pin.end)


def test_a_store_keeping_every_span_still_lists_at_most_a_lookups_reach():
    pin = _pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)

    traces = held_traces(pin, None, counted_from=None)

    assert (traces.kept_days, traces.reach_days, traces.cut_by) == (None, 7, None)
    assert traces.held_from == pin.end - MAX_LOOKUP_RANGE
    assert not traces.expired and not traces.partly_expired


@pytest.mark.parametrize(("raw_days", "horizon", "kept_days", "cut_by", "held_from"), [
    (7, NOW - timedelta(days=7), 7, "kept", "2026-11-05T16:08:00Z"),
    (3, NOW - timedelta(days=3), 3, "kept", "2026-11-09T16:08:00Z"),
    # Kept longer than one list reads: the 7 days it reaches back from the selection's end start it.
    (30, NOW - timedelta(days=30), 30, "reach", "2026-11-05T12:00:00Z"),
    (7, None, None, "reach", "2026-11-05T12:00:00Z"),  # nothing deleted yet
], ids=["7 days", "3 days", "30 days", "nothing deleted"])
def test_a_list_says_which_limit_starts_it_late(monkeypatch, raw_days, horizon, kept_days, cut_by, held_from):
    """A 10-day drag of the 30-day chart, on four installs. The panel says why its list starts at held_from:
    "Traces are kept for N days" only when retention cut it there, kept_days being the install's own retention;
    otherwise the 7 days one list reaches back did. kept_days is null while nothing deletes spans."""
    monkeypatch.setattr(settings, "retention_raw_days", raw_days)
    ten_days = _pin("2026-11-02T12:00:00Z", "2026-11-12T12:00:00Z", 21600, 3600)

    traces = held_traces(ten_days, horizon, counted_from=None)

    assert (traces.kept_days, traces.reach_days, traces.cut_by) == (kept_days, 7, cut_by)
    assert (traces.held_from, traces.partly_expired, traces.expired) == (_t(held_from), True, False)
    assert raw_end(ten_days) - traces.held_from <= timedelta(days=traces.reach_days)
    if cut_by == "kept":
        assert raw_end(ten_days) - traces.held_from <= timedelta(days=kept_days)


def test_retention_wins_a_tie_with_the_reach():
    """Retention's horizon and margin at the very time the reach starts, the selection's end less 7 days:
    "kept". A second earlier, the reach is what starts the list, at the same minute."""
    ten_days = _pin("2026-11-02T12:00:00Z", "2026-11-12T12:00:00Z", 21600, 3600)
    reach_from = raw_end(ten_days) - MAX_LOOKUP_RANGE

    tie = held_traces(ten_days, reach_from - OPEN_MARGIN, counted_from=None)
    earlier = held_traces(ten_days, reach_from - OPEN_MARGIN - timedelta(seconds=1), counted_from=None)

    assert (tie.cut_by, tie.held_from) == ("kept", reach_from)
    assert (earlier.cut_by, earlier.held_from) == ("reach", reach_from)


def test_on_a_7_day_install_the_reason_is_always_kept():
    """Postgres's and ClickHouse's horizon is the request's now less 7 days, and its margin puts it after the
    reach's start, as_of less 7 days at the latest, whatever the selection: keeping 7 days, they only ever say
    "kept". A chart's as_of can be up to CLOCK_SKEW after the request's now (parse_pin), and a pin's to up to
    CLOCK_SKEW after as_of: it holds there too because OPEN_MARGIN is longer than that skew."""
    rng = random.Random(3)
    reasons = set()
    skew = int(CLOCK_SKEW.total_seconds())
    for _ in range(2000):
        step = timedelta(seconds=rng.choice(STEPS))
        resolution = HOUR if not step % HOUR else MINUTE
        as_of = AS_OF - timedelta(seconds=rng.randrange(0, 3600))
        start = floor_to(as_of - timedelta(seconds=rng.randrange(0, 12 * 86400)), step)
        end = min(start + rng.randrange(1, 60) * step, as_of + rng.choice((timedelta(0), CLOCK_SKEW)))
        if end <= start:
            continue
        pin = Pin(start=start, end=end, step=step, resolution=resolution, as_of=as_of)
        # The request's now: CLOCK_SKEW before as_of, the earliest parse_pin takes, and any time from there on.
        for now in (as_of - CLOCK_SKEW, as_of + timedelta(seconds=rng.randrange(-skew, 3600))):
            for counted_from in (None, ceil_to(as_of - timedelta(days=7), resolution), ceil_to(as_of - timedelta(days=395), HOUR)):
                traces = held_traces(pin, now - timedelta(days=7), counted_from=counted_from)
                reasons.add(traces.cut_by)
                assert traces.cut_by in (None, "kept"), (pin, now, counted_from)
                assert (traces.cut_by is None) == (traces.held_from <= max(start, counted_from or start))
    assert reasons == {None, "kept"}


def test_a_bucket_older_than_the_held_spans_has_expired():
    first_hour = _pin("2026-11-05T15:00:00Z", "2026-11-05T16:00:00Z", 3600, 60)  # the 7-day chart's first bucket
    traces = held_traces(first_hour, NOW - timedelta(days=7), counted_from=KEPT_MINUTES)

    assert traces.expired and not traces.partly_expired
    assert traces.cut_by == "kept"  # an expired list is only ever retention's: the reach leaves 7 days
    assert raw_window(first_hour, traces) is None


def test_a_bucket_the_horizon_cuts_through_is_partly_expired():
    second_hour = _pin("2026-11-05T16:00:00Z", "2026-11-05T17:00:00Z", 3600, 60)
    traces = held_traces(second_hour, NOW - timedelta(days=7), counted_from=KEPT_MINUTES)

    assert traces.partly_expired and not traces.expired and traces.cut_by == "kept"
    assert raw_window(second_hour, traces) == (_t("2026-11-05T16:08:00Z"), second_hour.end)


def test_the_held_clock_is_the_requests_own_not_the_charts():
    """A retention pass between the chart and the click deletes spans its bars counted: the list says so
    in its own place, on the request's clock, while the figures still read as the chart did."""
    bucket = _pin("2026-11-05T17:00:00Z", "2026-11-05T18:00:00Z", 3600, 60)
    later = AS_OF + timedelta(hours=1)

    as_of_the_chart = held_traces(bucket, AS_OF - timedelta(days=7), counted_from=KEPT_MINUTES)
    as_of_the_click = held_traces(bucket, later - timedelta(days=7), counted_from=KEPT_MINUTES)

    assert not as_of_the_chart.partly_expired and as_of_the_chart.cut_by is None
    # 17:02:13.418 seven days back, OPEN_MARGIN on, to the next whole minute.
    assert as_of_the_click.partly_expired and as_of_the_click.held_from == _t("2026-11-05T17:08:00Z")
    assert as_of_the_click.cut_by == "kept"


def test_a_bars_spans_run_to_the_end_of_tos_minute_or_hour_but_never_past_as_of():
    # A closed bucket: through the rest of to's minute or hour, a past range's to inside its last bucket too.
    assert raw_end(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)) == _t("2026-11-12T14:45:00Z")
    assert raw_end(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:44:30Z", 900, 60)) == _t("2026-11-12T14:45:00Z")
    assert raw_end(_pin("2026-11-12T12:00:00Z", "2026-11-12T14:20:00Z", 21600, 3600)) == _t("2026-11-12T15:00:00Z")
    # A bucket still filling: the bar was drawn at as_of, and a span ending after it isn't the bar's, though
    # its end floored to the minute or hour is before to.
    last_hour = _pin("2026-11-12T16:00:00Z", AS_OF.isoformat(), 3600, 3600)
    assert last_hour.in_progress and raw_end(last_hour) == AS_OF
    assert raw_end(_pin("2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, 60)) == AS_OF
    assert raw_end(_pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600)) == AS_OF
    # A to a little after as_of, from a clock a little off, still stops at as_of.
    ahead = _pin("2026-11-12T16:00:00Z", (AS_OF + timedelta(seconds=30)).isoformat(), 900, 60)
    assert raw_end(ahead) == AS_OF


def test_a_live_buckets_cells_count_past_where_its_list_stops():
    """What the rollups of a bucket still filling count after as_of, by the minute or hour, and its list
    doesn't: By status puts none of it under a reason."""
    # A closed bucket's list reads all its cells count, a past range's to inside its last bucket too.
    assert after_as_of(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)) is None
    assert after_as_of(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:44:30Z", 900, 60)) is None
    # Still filling: the rest of as_of's minute, or of its hour on an hourly chart.
    assert after_as_of(_pin("2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, 60)) == (AS_OF, _t("2026-11-12T16:03:00Z"))
    assert after_as_of(_pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600)) == (AS_OF, _t("2026-11-12T17:00:00Z"))
    # A to a little after as_of: through to's own minute.
    ahead = _pin("2026-11-12T16:00:00Z", (AS_OF + timedelta(seconds=50)).isoformat(), 900, 60)
    assert after_as_of(ahead) == (AS_OF, _t("2026-11-12T16:04:00Z"))
    # An as_of on the minute leaves nothing after it in a chart read in minutes.
    on_the_minute = _t("2026-11-12T16:02:00Z")
    assert after_as_of(_pin("2026-11-12T16:00:00Z", "2026-11-12T16:02:00Z", 900, 60, as_of=on_the_minute)) is None


def test_a_live_buckets_cell_holding_as_of_is_counted_up_to_as_of():
    """The cell of a bucket still filling that holds as_of, as a read at By time's cell has it, up to as_of:
    its rollups hold what ended after as_of in it too, so a drill counts it from the stored spans."""
    # A closed bucket's cells all count from the rollups, a past range's to inside its last bucket too.
    assert open_cell(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60), MINUTE) is None
    assert open_cell(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:44:30Z", 900, 60), MINUTE) is None
    # Still filling: as_of's minute, or its hour on an hourly chart, or a wider cell from its start.
    live = _pin("2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, 60)
    assert open_cell(live, MINUTE) == (_t("2026-11-12T16:02:00Z"), AS_OF)
    assert open_cell(live, 5 * MINUTE) == (_t("2026-11-12T16:00:00Z"), AS_OF)
    assert open_cell(_pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600), HOUR) == (_t("2026-11-12T16:00:00Z"), AS_OF)
    # A to a little after as_of, from a clock a little off: still up to as_of.
    ahead = _pin("2026-11-12T16:00:00Z", (AS_OF + timedelta(seconds=50)).isoformat(), 900, 60)
    assert open_cell(ahead, MINUTE) == (_t("2026-11-12T16:02:00Z"), AS_OF)
    # as_of on a cell's start, to past it: the bar counted nothing in that cell.
    on_the_minute = _t("2026-11-12T16:02:00Z")
    empty = _pin("2026-11-12T16:00:00Z", "2026-11-12T16:02:30Z", 900, 60, as_of=on_the_minute)
    assert open_cell(empty, MINUTE) == (on_the_minute, on_the_minute)
    # A store whose counting starts inside the cell: from there. Before it, from the cell's start; past as_of, empty
    assert open_cell(live, 5 * MINUTE, _t("2026-11-12T16:01:00Z")) == (_t("2026-11-12T16:01:00Z"), AS_OF)
    assert open_cell(live, 5 * MINUTE, _t("2026-11-12T15:59:00Z")) == (_t("2026-11-12T16:00:00Z"), AS_OF)
    assert open_cell(live, 5 * MINUTE, _t("2026-11-12T16:03:00Z")) == (AS_OF, AS_OF)
    # as_of on the minute with to there too: nothing after it, so nothing to count apart.
    assert open_cell(_pin("2026-11-12T16:00:00Z", "2026-11-12T16:02:00Z", 900, 60, as_of=on_the_minute), MINUTE) is None


def test_what_a_live_buckets_cell_holding_as_of_counts_past_it():
    """What the rollups of that cell hold past as_of, read since: from as_of to the end of to's minute or hour,
    never past the cell's end, which a cell after it (a clock a little ahead) holds."""
    assert open_tail(_pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60), MINUTE) is None
    live = _pin("2026-11-12T16:00:00Z", AS_OF.isoformat(), 900, 60)
    assert open_tail(live, MINUTE) == (AS_OF, _t("2026-11-12T16:03:00Z"))
    # A wider cell: the rollups were read at a minute's resolution, so they count only to its end.
    assert open_tail(live, 5 * MINUTE) == (AS_OF, _t("2026-11-12T16:03:00Z"))
    assert open_tail(_pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600), HOUR) == (AS_OF, _t("2026-11-12T17:00:00Z"))
    # to into the next minute: that minute is a cell of its own, counting none.
    ahead = _pin("2026-11-12T16:00:00Z", (AS_OF + timedelta(seconds=50)).isoformat(), 900, 60)
    assert after_as_of(ahead) == (AS_OF, _t("2026-11-12T16:04:00Z"))
    assert open_tail(ahead, MINUTE) == (AS_OF, _t("2026-11-12T16:03:00Z"))
    # as_of on a cell's start: all its cell holds is past it.
    on_the_minute = _t("2026-11-12T16:02:00Z")
    empty = _pin("2026-11-12T16:00:00Z", "2026-11-12T16:02:30Z", 900, 60, as_of=on_the_minute)
    assert open_tail(empty, MINUTE) == (on_the_minute, _t("2026-11-12T16:03:00Z"))


@pytest.mark.parametrize("step", [60, 300, 900, 3600, 21600, 86400, 360, 10080])
def test_a_settled_buckets_spans_end_where_they_always_did(step):
    """Only a bucket still filling at as_of is cut there: a closed one's end is on the resolution's grid, at or
    before as_of, so it reads through to's minute or hour as before, its list, its count and its link alike."""
    chart_step = timedelta(seconds=step)
    resolution = HOUR if not chart_step % HOUR else MINUTE
    first = floor_to(AS_OF - 30 * DAY, chart_step)
    for buckets in (1, 2, 7, 60, 61):
        for back in range(0, 4):  # the chart's last bucket, and the ones before it
            start = floor_to(AS_OF, chart_step) - (back + buckets - 1) * chart_step
            if start < first:
                continue
            closes = start + buckets * chart_step
            for end in {min(closes, AS_OF), closes - resolution // 2, closes - chart_step // 3}:
                if end <= start + (buckets - 1) * chart_step:
                    continue
                pin = Pin(start=start, end=end, step=chart_step, resolution=resolution, as_of=AS_OF)
                if pin.in_progress:
                    assert raw_end(pin) == min(ceil_to(end, resolution), AS_OF) <= AS_OF
                else:
                    assert raw_end(pin) == ceil_to(end, resolution) <= AS_OF
                    traces = held_traces(pin, None, counted_from=None)
                    assert raw_window(pin, traces)[1] == ceil_to(end, resolution)


def test_a_live_buckets_list_reads_up_to_as_of():
    """The 30-day chart's last 6-hour bucket, read 2 minutes after the chart: its list reads [12:00, as_of),
    not to 17:00, and the 7 days one list reaches are counted back from as_of, to the next whole minute."""
    live = _pin("2026-11-12T12:00:00Z", AS_OF.isoformat(), 21600, 3600)

    traces = held_traces(live, None, counted_from=None)

    assert raw_window(live, traces) == (live.start, AS_OF)
    assert traces.held_from == _t("2026-11-05T16:03:00Z") == ceil_to(AS_OF - MAX_LOOKUP_RANGE, MINUTE)


@pytest.mark.parametrize(("horizon", "counted_from", "partly", "cut_by"), [
    (None, None, True, "reach"),  # a store holding everything: a lookup's 7 days are the most it lists
    (NOW - timedelta(days=7), ROLLUP_HOURS, True, "kept"),  # ClickHouse: the bars counted all 8 days
    (NOW - timedelta(days=7), KEPT_HOURS, False, None),  # Postgres or memory: the bars counted the 7 days it lists
], ids=["kept", "rollups kept longer", "kept 7 days"])
def test_a_raw_read_never_covers_more_than_a_lookup(horizon, counted_from, partly, cut_by):
    # Eight days of the 30-day chart up to its last bucket, still filling: raw_end is as_of.
    drag = _pin("2026-11-04T12:00:00Z", AS_OF.isoformat(), 21600, 3600)
    traces = held_traces(drag, horizon, counted_from=counted_from)
    start, end = raw_window(drag, traces)
    assert (traces.partly_expired, traces.expired, traces.cut_by) == (partly, False, cut_by)
    assert end == AS_OF and end - start <= MAX_LOOKUP_RANGE
    assert start == traces.held_from >= ceil_to(AS_OF - MAX_LOOKUP_RANGE, MINUTE)


@pytest.mark.parametrize(("counted_from", "held_from", "partly", "cut_by"), [
    # Postgres or memory, as of the chart: its hours start at 17:00, past the horizon's 16:08, and so does the
    # list: where the bars began, so no limit cut it.
    (KEPT_HOURS, _t("2026-11-05T17:00:00Z"), False, None),
    # ClickHouse: its hourly rollups count the whole bucket, its raw spans only from 16:08.
    (ROLLUP_HOURS, _t("2026-11-05T16:08:00Z"), True, "kept"),
], ids=["kept 7 days", "rollups kept longer"])
def test_a_list_never_starts_before_its_hourly_bar_does(counted_from, held_from, partly, cut_by):
    """The 30-day chart's 6-hour bucket the 7-day horizon cuts through. Its bar counts whole hours from the
    first one the store holds as of the chart, so a list from the horizon's next minute would hold up to 55
    minutes of spans the bar never counted: By status adding up to more than the bar."""
    six_hours = _pin("2026-11-05T12:00:00Z", "2026-11-05T18:00:00Z", 21600, 3600)

    traces = held_traces(six_hours, NOW - timedelta(days=7), counted_from=counted_from)

    assert (traces.held_from, traces.partly_expired, traces.expired, traces.cut_by) == (held_from, partly, False, cut_by)
    assert raw_window(six_hours, traces) == (held_from, six_hours.end)


def test_a_bar_that_counted_none_of_its_selection_lists_nothing():
    """An hourly chart's bucket the horizon cuts through, on a store keeping 7 days: its bar starts at the next
    whole hour, which is its end, so it counted nothing, and its list reads nothing either, though the spans
    from 16:08 on are still kept."""
    hour = _pin("2026-11-05T16:00:00Z", "2026-11-05T17:00:00Z", 3600, 3600)

    traces = held_traces(hour, NOW - timedelta(days=7), counted_from=KEPT_HOURS)

    assert traces.expired and not traces.partly_expired and raw_window(hour, traces) is None
    # Neither limit starts the list after where the bar began, its end: there's nothing for a reason to explain.
    assert traces.cut_by is None


# -- the raw spans: where the guided reads look ------------------------------------------


def test_the_newest_list_starts_where_the_cells_bad_weight_reaches_its_limit():
    pin = _pin("2026-11-12T14:30:00Z", "2026-11-12T14:45:00Z", 900, 60)
    bad = [0] * 10 + [5, 0, 10, 3, 4]  # the newest minute last
    cells = list(zip(_starts(pin, MINUTE), bad))
    window = (pin.start, pin.end)

    assert newest_range(window, cells, 20) == (_t("2026-11-12T14:40:00Z"), pin.end)
    assert newest_range(window, cells, 7) == (_t("2026-11-12T14:43:00Z"), pin.end)
    assert newest_range(window, cells, 23) == window  # the cells hold 22
    # A window starting later (held from 14:42) is never widened.
    assert newest_range((_t("2026-11-12T14:42:00Z"), pin.end), cells, 20) == (_t("2026-11-12T14:42:00Z"), pin.end)


def test_the_newest_list_from_there_is_the_windows_own():
    rng = random.Random(11)
    pin = _pin("2026-11-12T13:00:00Z", "2026-11-12T14:00:00Z", 3600, 60)
    spans = sorted(  # (end time, bad)
        (pin.start + timedelta(seconds=rng.uniform(0, 3599.999)), rng.random() < 0.05) for _ in range(3000)
    )
    cells: dict[datetime, float] = {}
    for end, is_bad in spans:
        cells[floor_to(end, MINUTE)] = cells.get(floor_to(end, MINUTE), 0.0) + is_bad
    for limit in (1, 20, 60, 100, 1000):
        start, end = newest_range((pin.start, pin.end), list(cells.items()), limit)
        newest = [t for t, is_bad in reversed(spans) if is_bad][:limit]
        found = [t for t, is_bad in reversed(spans) if is_bad and start <= t < end][:limit]
        assert found == newest


def test_a_cell_read_in_minutes_starts_the_newest_list_at_its_minute():
    """A whole service's hourly cells: the newest 20 bad are in the last hour and the one before, and its
    minutes say from which minute. Minutes holding less than their hour leave the rest at the hour's start,
    so the list never starts earlier than the hours say."""
    pin = _pin("2026-11-12T10:00:00Z", "2026-11-12T13:00:00Z", 10800, 3600)
    window = (pin.start, pin.end)
    hours = [(_t("2026-11-12T10:00:00Z"), 5.0), (_t("2026-11-12T11:00:00Z"), 30.0), (_t("2026-11-12T12:00:00Z"), 4.0)]
    eleven = _t("2026-11-12T11:00:00Z")
    assert newest_cell(hours, 20) == eleven and newest_cell(hours, 40) is None
    assert newest_range(window, hours, 20) == (eleven, pin.end)

    minutes = [(_t("2026-11-12T11:40:00Z"), 12.0), (_t("2026-11-12T11:58:00Z"), 10.0), (_t("2026-11-12T11:59:00Z"), 8.0)]
    split = split_cell(hours, eleven, minutes)
    assert newest_range(window, split, 20) == (_t("2026-11-12T11:58:00Z"), pin.end)
    assert newest_range(window, split, 23) == (_t("2026-11-12T11:40:00Z"), pin.end)
    assert newest_range(window, split, 39) == (pin.start, pin.end)  # the hours' own answer, no earlier

    short = split_cell(hours, eleven, minutes[1:])  # 18 of the hour's 30
    assert newest_range(window, short, 20) == (_t("2026-11-12T11:58:00Z"), pin.end)
    assert newest_range(window, short, 23) == (eleven, pin.end)
    assert newest_range(window, split_cell(hours, eleven, []), 20) == (eleven, pin.end)


def test_the_newest_list_from_a_cells_minute_is_the_windows_own():
    rng = random.Random(23)
    pin = _pin("2026-11-12T00:00:00Z", "2026-11-12T06:00:00Z", 21600, 3600)
    spans = sorted(  # (end time, bad)
        (pin.start + timedelta(seconds=rng.uniform(0, 21599.999)), rng.random() < 0.05) for _ in range(5000)
    )

    def cells(width: timedelta) -> list[tuple[datetime, float]]:
        added: dict[datetime, float] = {}
        for end, is_bad in spans:
            added[floor_to(end, width)] = added.get(floor_to(end, width), 0.0) + is_bad
        return list(added.items())

    hours, minutes = cells(HOUR), cells(MINUTE)
    for limit in (1, 20, 60, 100):
        reached = newest_cell(hours, limit)
        inside = [(start, bad) for start, bad in minutes if reached <= start < reached + HOUR]
        start, end = newest_range((pin.start, pin.end), split_cell(hours, reached, inside), limit)
        assert floor_to(start, MINUTE) == start and reached <= start
        newest = [t for t, is_bad in reversed(spans) if is_bad][:limit]
        found = [t for t, is_bad in reversed(spans) if is_bad and start <= t < end][:limit]
        assert found == newest


def test_the_slowest_list_reads_above_the_bucket_its_limit_needs():
    assert slowest_bucket({10: 5.0, 20: 30.0}, 20) == 19
    assert slowest_bucket({10: 5.0, 20: 10.0, 30: 10.0}, 20) == 19
    assert slowest_bucket({10: 5.0, 20: 10.0, 30: 10.0}, 20, over_bucket=25) == 25  # fewer than 20 above it
    # Needing every span it chooses from: its own bucket, not one below the lowest.
    assert slowest_bucket({10: 15.0, 20: 10.0}, 20, over_bucket=5) == 5
    assert slowest_bucket({10: 15.0, 20: 10.0}, 20) is None
    assert slowest_bucket({histogram.ZERO_BUCKET: 30.0}, 20) is None
    assert slowest_bucket({}, 20, over_bucket=5) == 5


def test_the_slowest_list_above_that_bucket_is_its_own():
    rng = random.Random(5)
    durations = [rng.lognormvariate(5, 1.2) for _ in range(5000)]
    over = histogram.bucket_index(300.0)
    latency: dict[int, float] = {}
    for duration in durations:
        if histogram.bucket_index(duration) > over:
            histogram.add(latency, duration)
    slow = sorted((d for d in durations if histogram.bucket_index(d) > over), reverse=True)
    for limit in (1, 20, 100, len(slow), len(slow) + 1):
        above = slowest_bucket(latency, limit, over_bucket=over)
        assert above is not None and above >= over
        kept = [d for d in slow if histogram.bucket_index(d) > above]
        assert kept[:limit] == slow[:limit]


# -- what the list says about its coverage ----------------------------------------------


def _traces(*, expired: bool = False, partly: bool = False) -> DrillTraces:
    return DrillTraces(
        kept_days=7, reach_days=7, held_from=_t("2026-11-05T16:08:00Z"), expired=expired, partly_expired=partly,
        cut_by="kept" if expired or partly else None,
    )


def test_the_reasons_come_in_the_panels_order():
    assert LIMITED_BY == ("expired", "expired_before", "uncounted", "capped", "sampled", "not_kept")


@pytest.mark.parametrize(("traces", "stored", "matched", "past_as_of", "reasons"), [
    # Every request the bars count is stored.
    (_traces(), StoredSpans(spans=402, weight=402.0), 402.0, False, []),
    (_traces(), StoredSpans(spans=0, weight=0.0), 0.0, False, []),
    (_traces(), StoredSpans(spans=402, weight=402.3), 402.0, False, []),  # float order, not a request
    (_traces(expired=True), StoredSpans(spans=0, weight=0.0), 402.0, False, ["expired"]),
    (_traces(partly=True), StoredSpans(spans=300, weight=300.0), 402.0, False, ["expired_before"]),
    (_traces(), StoredSpans(spans=None, weight=None), 402.0, False, ["uncounted"]),
    (_traces(partly=True), StoredSpans(spans=None, weight=None), 402.0, False, ["expired_before", "uncounted"]),
    (_traces(), StoredSpans(spans=10_000, weight=10_000.0, capped=True), 25_000.0, False, ["capped"]),
    (_traces(), StoredSpans(spans=40, weight=402.0), 402.0, False, ["sampled"]),
    (_traces(partly=True), StoredSpans(spans=10_000, weight=40_000.0, capped=True), 90_000.0, False,
     ["expired_before", "capped", "sampled"]),
    (_traces(), StoredSpans(spans=398, weight=398.0), 402.0, False, ["not_kept"]),
    # matched holds what ended after as_of, which the stored spans stop before: a bucket still filling's rollups.
    (_traces(), StoredSpans(spans=398, weight=398.0), 402.0, True, []),
    # A list short for a reason above isn't not_kept as well.
    (_traces(), StoredSpans(spans=30, weight=300.0), 402.0, False, ["sampled"]),
])
def test_what_a_list_cant_cover_and_why(traces, stored, matched, past_as_of, reasons):
    assert limited_by(traces, stored, matched, past_as_of=past_as_of) == reasons


def test_by_status_puts_the_rest_under_the_first_reason():
    """Part of a drag expired and the rest sampled: the rows weigh what's held, and the rest of matched goes
    under expired_before, the reason the panel words first."""
    rows = [SpanGroup(scheme="http", code=502, spans=40, weight=100.0), SpanGroup(scheme=None, code=None, spans=8, weight=20.0)]
    reasons = limited_by(
        _traces(partly=True), StoredSpans(spans=48, weight=120.0), 402.0, past_as_of=False,
    )

    groups = status_groups(rows, 402.0, reasons)

    assert reasons == ["expired_before", "sampled"]
    assert groups.unattributed == Unattributed(weight=282.0, reason="expired_before")
    assert groups.rows == rows
    assert status_groups(rows, 120.0, []).unattributed is None


@pytest.mark.parametrize(("stored", "listed", "limit", "more"), [
    (StoredSpans(spans=21, weight=21.0), 20, 20, True),
    (StoredSpans(spans=20, weight=20.0), 20, 20, False),  # exactly a page: Show 20 more would show none
    (StoredSpans(spans=40, weight=90.0), 20, 20, True),
    (StoredSpans(spans=None, weight=None), 20, 20, True),  # uncounted, and the page came back full
    (StoredSpans(spans=None, weight=None), 12, 20, False),
    (StoredSpans(spans=10_000, weight=10_000.0, capped=True), 100, 100, True),
], ids=["one more", "exactly a page", "more, sampled", "uncounted, full", "uncounted, short", "capped"])
def test_has_more_when_a_longer_list_would_show_more(stored, listed, limit, more):
    assert more_listed(stored, listed, limit) is more


def _stored(*, error: bool, status_code: int) -> SpanRecord:
    end = _t("2026-11-12T14:44:58.012Z")
    return SpanRecord(
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736", span_id="00f067aa0ba902b7", service_name="checkout",
        operation_name="POST /payments", span_kind="SERVER", start_time=end - timedelta(milliseconds=12.5),
        end_time=end, duration_ms=12.5, status_code=status_code, is_error=error,
    )


@pytest.mark.parametrize(("error", "status_code", "status"), [
    (True, 2, "error"),
    (True, 1, "error"),  # failed by an ingest rule (an HTTP 5xx), whatever the span's own status said
    (False, 1, "ok"),
    (False, 0, "unset"),
], ids=["error", "failed by a rule", "ok", "unset"])
def test_a_rows_status_is_whether_the_sli_counted_it_failed_then_its_own(error, status_code, status):
    row = request_row(_stored(error=error, status_code=status_code))

    assert (row.status, row.weight, row.version, row.error) == (status, 1.0, None, None)


# -- the gate ---------------------------------------------------------------------------


@pytest.fixture
def gate(monkeypatch):
    """A gate of its own, waiting 50 ms rather than 2 s."""
    monkeypatch.setattr(drill, "_raw_gates", WeakKeyDictionary())
    monkeypatch.setattr(drill, "RAW_SLOT_WAIT", timedelta(milliseconds=50))
    return drill


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _hold(tenant: str, release: asyncio.Event, inside: list[str]) -> None:
    async with drill.raw_slot(tenant):
        inside.append(tenant)
        await release.wait()


async def _read(tenant: str) -> str:
    async with drill.raw_slot(tenant):
        return tenant


def _left_behind() -> tuple[dict, dict]:
    gate = drill._raw_gate()
    return dict(gate.tenants), dict(gate.readers)


async def test_a_tenant_reads_raw_two_at_a_time(gate):
    release, inside = asyncio.Event(), []
    holding = [asyncio.create_task(_hold("a", release, inside)) for _ in range(2)]
    await _settle()

    with pytest.raises(DrillBusyError):
        await _read("a")
    assert await _read("b") == "b"  # another tenant still reads

    release.set()
    await asyncio.gather(*holding)
    assert inside == ["a", "a"] and _left_behind() == ({}, {})
    assert await _read("a") == "a"


async def test_a_process_reads_raw_four_at_a_time(gate):
    release, inside = asyncio.Event(), []
    holding = [asyncio.create_task(_hold(tenant, release, inside)) for tenant in "abcd"]
    await _settle()

    with pytest.raises(DrillBusyError):
        await _read("e")

    release.set()
    await asyncio.gather(*holding)
    assert sorted(inside) == list("abcd") and _left_behind() == ({}, {})


async def test_reads_waiting_on_their_tenant_hold_none_of_the_processs_turns(gate):
    release, inside = asyncio.Event(), []
    holding = [asyncio.create_task(_hold("a", release, inside)) for _ in range(2)]
    await _settle()
    waiting = [asyncio.create_task(_read("a")) for _ in range(3)]
    await _settle()

    others = [asyncio.create_task(_hold(tenant, release, inside)) for tenant in "bc"]
    await _settle()
    assert sorted(inside) == ["a", "a", "b", "c"]  # the process's four turns
    assert all(isinstance(e, DrillBusyError) for e in await asyncio.gather(*waiting, return_exceptions=True))

    release.set()
    await asyncio.gather(*holding, *others)
    assert _left_behind() == ({}, {})


async def test_a_turn_given_back_goes_to_one_in_line(gate, monkeypatch):
    monkeypatch.setattr(drill, "RAW_SLOT_WAIT", timedelta(seconds=5))
    first, second, inside = asyncio.Event(), asyncio.Event(), []
    holding = [asyncio.create_task(_hold("a", first, inside)), asyncio.create_task(_hold("a", second, inside))]
    await _settle()
    in_line = asyncio.create_task(_read("a"))
    await _settle()
    assert not in_line.done()

    first.set()
    assert await asyncio.wait_for(in_line, timeout=1) == "a"

    second.set()
    await asyncio.gather(*holding)
    assert _left_behind() == ({}, {})


async def test_a_read_that_fails_or_is_cancelled_gives_its_turn_back(gate):
    for _ in range(5):
        with pytest.raises(RuntimeError):
            async with drill.raw_slot("a"):
                raise RuntimeError("the store went away")

    release, inside = asyncio.Event(), []
    holding = [asyncio.create_task(_hold("a", release, inside)) for _ in range(2)]
    await _settle()
    in_line = asyncio.create_task(_read("a"))
    await _settle()
    in_line.cancel()
    await asyncio.gather(in_line, return_exceptions=True)
    assert _left_behind()[1] == {"a": 2}

    release.set()
    await asyncio.gather(*holding)
    assert _left_behind() == ({}, {})


async def test_the_gate_is_sized_by_the_settings(gate, monkeypatch):
    assert Settings.model_fields["drill_raw_reads_per_tenant"].default == 2
    assert Settings.model_fields["drill_raw_reads_per_process"].default == 4
    monkeypatch.setattr(settings, "drill_raw_reads_per_tenant", 1)
    monkeypatch.setattr(settings, "drill_raw_reads_per_process", 1)
    release, inside = asyncio.Event(), []
    holding = asyncio.create_task(_hold("a", release, inside))
    await _settle()

    for tenant in "ab":
        with pytest.raises(DrillBusyError):
            await _read(tenant)

    release.set()
    await holding


@pytest.mark.parametrize("setting", ["drill_raw_reads_per_tenant", "drill_raw_reads_per_process"])
def test_a_gate_with_no_turns_is_refused(setting):
    with pytest.raises(ValidationError, match=setting):
        Settings(**{setting: 0})


def _drill_app() -> FastAPI:
    app = FastAPI()
    register_telemetry_error_handlers(app)

    @app.get("/api/drill/{tenant}")
    async def read(tenant: str):
        async with drill.raw_slot(tenant):
            return {"data": tenant, "error": None}

    @app.get("/api/pin")
    async def pin(from_: str, to: str, step: int, resolution: int, as_of: str):
        parse_pin(from_, to, step, resolution, as_of)
        return {"data": None, "error": None}

    return app


async def test_full_slots_answer_429_with_retry_after(gate):
    release, inside = asyncio.Event(), []
    holding = [asyncio.create_task(_hold("t", release, inside)) for _ in range(2)]
    await _settle()

    async with AsyncClient(transport=ASGITransport(app=_drill_app()), base_url="http://t") as client:
        busy = await client.get("/api/drill/t")
        assert busy.status_code == 429 and busy.headers["retry-after"] == "2"
        assert busy.json() == {"data": None, "error": "Too many drill-down reads at once; try again shortly"}
        assert (await client.get("/api/drill/u")).status_code == 200

        release.set()
        await asyncio.gather(*holding)
        assert (await client.get("/api/drill/t")).json()["data"] == "t"


async def test_a_bad_pin_answers_422():
    async with AsyncClient(transport=ASGITransport(app=_drill_app()), base_url="http://t") as client:
        stale = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        resp = await client.get("/api/pin", params={
            "from_": "2026-11-12T14:30:00Z", "to": "2026-11-12T14:45:00Z", "step": 900, "resolution": 60, "as_of": stale,
        })

    assert resp.status_code == 422
    assert resp.json() == {"detail": "the chart is out of date: load it again and drill from it"}
