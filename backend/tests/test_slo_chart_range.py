"""An SLO's charts count what its budget counts over the same range.

    GET /series ─────▶ [now − W, now): the first bucket starts on the step's grid, before the range, and counts
         │             only from the range's start, as the budget's window does
         ├──▶ its buckets added up == the budget measured at the same now, total and bad
         └──▶ the first bar opened: /breakdown and /bad-requests hold what it counted, and nothing before it
    a store that began inside the window ──▶ nothing that ended before it did, in any of them

The server's clock is held still at a time that leaves requests between the first bucket's start and the
range's: 47 past an hour for the 7-day chart's hours, 13:38 for the 30-day chart's 6-hour steps.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.charts import budget_step
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import budget_series, burn_series, hourly_counts
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, ceil_to, floor_to
from tests.test_slo_drill import (
    OPERATION,
    SERVICE,
    Clock,
    _by_time_adds_up,
    _chart,
    _drill,
    _iso,
    _pin,
    _same_figures,
    _span,
    _time,
    clock,  # noqa: F401  the server's clock, held still
)

SECOND = timedelta(seconds=1)
SLOW_MS, THRESHOLD_MS = 900.0, 300.0
# window_days -> (the hour and minute the charts are read at, yesterday; the minutes past the range's day's
# own hour that failures land at, before the range; the range's counted start; the first bucket's start)
WINDOWS = {
    7: ((13, 47), (13, 3), (13, 47), (13, 0)),
    30: ((13, 38), (12, 2), (13, 0), (12, 0)),
}
KINDS = ["an operation's availability", "a whole service's availability", "latency"]


def _at(clock: Clock, window_days: int, hour_minute: tuple[int, int]) -> datetime:  # noqa: F811
    """That time of day, ``window_days`` before the clock's day."""
    hour, minute = hour_minute
    return floor_to(clock.at, DAY) - timedelta(days=window_days) + timedelta(hours=hour, minutes=minute)


async def _read_at(clock: Clock, window_days: int) -> None:  # noqa: F811
    (hour, minute), *_ = WINDOWS[window_days]
    clock.at = floor_to(datetime.now(timezone.utc), DAY) - DAY + timedelta(hours=hour, minutes=minute, seconds=20)


async def _slo_of(kind: str, window_days: int) -> SloDefinition:
    latency = kind == "latency"
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} {kind}", service_name=SERVICE,
        operation_name=None if kind.startswith("a whole") else OPERATION,
        slo_type=SloType.LATENCY if latency else SloType.AVAILABILITY, target=THRESHOLD_MS if latency else 0.99,
        window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _requests(store, clock: Clock, window_days: int) -> None:  # noqa: F811
    """Before the range, in the first bucket: 40 failed, slow requests. Then 200 good ones and 2 bad in what's
    left of that bucket, and 300 and 3 a day before the read."""
    _, before, counted_from, _ = WINDOWS[window_days]
    spans = [
        _span(_at(clock, window_days, before) + i * SECOND, ms=SLOW_MS, error=True) for i in range(40)
    ]
    for start, good, bad in ((_at(clock, window_days, counted_from) + SECOND, 200, 2), (clock.at - DAY, 300, 3)):
        spans += [_span(start, ms=20.0, weight=float(good)), *[_span(start, ms=SLOW_MS, error=True) for _ in range(bad)]]
    await store.write_spans(get_tenant_id(), spans)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("window_days", list(WINDOWS))
async def test_a_chart_over_an_slos_window_adds_up_to_its_budget(client, memory_telemetry_store, clock, window_days, kind):  # noqa: F811
    await _read_at(clock, window_days)
    slo = await _slo_of(kind, window_days)
    await _requests(memory_telemetry_store, clock, window_days)

    budget = (await measure_slos(get_tenant_id(), [slo], now=clock.at))[slo.id].budget
    chart = await _chart(client, slo, f"now-{window_days}d")

    _, _, counted_from, first_bucket = WINDOWS[window_days]
    assert (budget.total, budget.bad) == (505, 5)
    assert sum(b["total"] for b in chart["buckets"]) == budget.total
    assert sum(b["bad"] for b in chart["buckets"]) == budget.bad
    assert _time(chart["buckets"][0]["start"]) == _at(clock, window_days, first_bucket)
    assert _time(chart["from"]) == _at(clock, window_days, counted_from)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("window_days", list(WINDOWS))
async def test_the_first_bar_opens_on_what_it_counted(client, memory_telemetry_store, clock, window_days, kind):  # noqa: F811
    await _read_at(clock, window_days)
    slo = await _slo_of(kind, window_days)
    await _requests(memory_telemetry_store, clock, window_days)
    chart = await _chart(client, slo, f"now-{window_days}d")
    first, pin = chart["buckets"][0], _pin(chart, 0)

    data = await _drill(client, slo, pin)
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)

    assert (first["total"], first["bad"]) == (202.0, 2.0)
    _same_figures(data["figures"], first)
    assert data["from"] == chart["from"]
    _by_time_adds_up(data)
    if data["operations"] is not None:
        assert [(row["operation"], row["bad"]) for row in data["operations"]["rows"]] == [(OPERATION, 2.0)]
    if data["durations"] is not None:
        assert sum(band["bad"] for band in data["durations"]) == 2.0
    assert resp.status_code == 200, resp.text
    page = resp.json()["data"]
    assert (page["matched"], page["stored"]["spans"], len(page["spans"])) == (2.0, 2, 2)
    assert all(_time(row["end_time"]) >= _time(chart["from"]) for row in page["spans"])


async def test_a_whole_chart_dragged_is_sixty_bars_at_most(client, memory_telemetry_store, clock):  # noqa: F811
    """60 hours read at 13:47 are 241 quarters of an hour, the first from 2 minutes in. Over exactly 60 hours By
    time would be 61 bars of an hour: measured from the first quarter's own start it's by 6 hours."""
    await _read_at(clock, 7)
    clock.at = floor_to(clock.at, MINUTE)  # read on the minute: the range is 60 hours to the second
    slo = await _slo_of(KINDS[0], 7)
    await _requests(memory_telemetry_store, clock, 7)
    chart = await _chart(client, slo, "now-60h")
    assert (chart["step_seconds"], len(chart["buckets"])) == (900, 241)

    data = await _drill(client, slo, _pin(chart, 0, 240))

    assert (data["by_time"]["bar_seconds"], len(data["by_time"]["bars"])) == (6 * 3600, 11)
    _by_time_adds_up(data)
    assert (data["figures"]["total"], data["figures"]["bad"]) == (303.0, 3.0)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_selection_starting_inside_the_cell_that_holds_now_counts_from_its_start(
    client, memory_telemetry_store, clock, kind,  # noqa: F811
):
    """A pin no page sends, that a client can: a 6-hour bucket still filling, read in minutes, from 7 minutes
    before now. Its cells are 15 minutes wide, so it starts inside the one that holds now, and counts the
    requests from its own start to now, in the figures, By time and the list alike."""
    slo = await _slo_of(kind, 7)
    clock.at = floor_to(clock.at, DAY) - DAY + 17 * HOUR + 43 * MINUTE + 20 * SECOND
    start = floor_to(clock.at, MINUTE) - 7 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(start - 2 * MINUTE, ms=SLOW_MS, error=True, weight=100.0),  # in the cell, before the selection
        _span(start + MINUTE, ms=20.0, weight=10.0),
        *[_span(start + 2 * MINUTE, ms=SLOW_MS, error=True) for _ in range(3)],
        _span(clock.at + 10 * SECOND, ms=SLOW_MS, error=True, weight=50.0),  # after the chart was read
    ])
    pin = {"from": _iso(start), "to": _iso(clock.at), "step": 6 * 3600, "resolution": 60, "as_of": _iso(clock.at)}

    data = await _drill(client, slo, pin)
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)

    assert {f: data["figures"][f] for f in ("total", "errors", "bad")} == {"total": 13.0, "errors": 3.0, "bad": 3.0}
    _by_time_adds_up(data)
    assert resp.status_code == 200, resp.text
    page = resp.json()["data"]
    assert (page["matched"], len(page["spans"])) == (3.0, 3)


async def _young_store(store, clock: Clock) -> datetime:  # noqa: F811
    """A store that began 3 days before the read, at 14:23. It was sent 50 failed requests that ended half an
    hour before that, in the hour before, and since: 190 good and 10 bad 5 minutes in, 300 good a day ago."""
    began = floor_to(clock.at, DAY) - 3 * DAY + 14 * HOUR + 23 * MINUTE
    store._started_at = began + 10 * SECOND
    older = [_span(began - 30 * MINUTE - i * SECOND, ms=SLOW_MS, error=True) for i in range(50)]
    since = [
        _span(began + 5 * MINUTE, ms=20.0, weight=190.0),
        *[_span(began + 5 * MINUTE, ms=SLOW_MS, error=True) for _ in range(10)],
        _span(clock.at - DAY, ms=20.0, weight=300.0),
    ]
    await store.write_spans(get_tenant_id(), older + since)
    return began


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("window_days", list(WINDOWS))
async def test_nothing_from_before_the_store_began_is_counted_anywhere(client, memory_telemetry_store, clock, window_days, kind):  # noqa: F811
    """Over a window that starts before the store did, the charts, the status history and a bar opened count what
    the budget counts: nothing that ended before the store began. The charts and the status history say the
    store's start to the minute, or to the hour where they read in hours (a 30-day chart, and a status history from
    7 whole days back). The budget says the SLO's own start, to the minute, over any window."""
    await _read_at(clock, window_days)
    slo = await _slo_of(kind, window_days)
    began = await _young_store(memory_telemetry_store, clock)

    budget = (await measure_slos(get_tenant_id(), [slo], now=clock.at))[slo.id].budget
    chart = await _chart(client, slo, f"now-{window_days}d")
    resp = await client.get(f"/api/slos/{slo.id}/status-history", params={"from": f"now-{window_days}d"})

    assert (budget.total, budget.bad) == (500, 10)
    assert (sum(b["total"] for b in chart["buckets"]), sum(b["bad"] for b in chart["buckets"])) == (500, 10)
    assert resp.status_code == 200, resp.text
    history = resp.json()["data"]
    # An hour each, or the hours merged while the status holds: the outage's, then the quiet one a day ago.
    assert [segment["avg_sli"] for segment in history["segments"]] == [pytest.approx(0.95), pytest.approx(1.0)]
    assert _time(history["segments"][0]["start"]) == floor_to(began, HOUR)
    assert _time(chart["covered_from"]) == floor_to(began, MINUTE if window_days <= 7 else HOUR)
    assert _time(history["covered_from"]) == floor_to(began, HOUR)
    assert budget.covered_from == floor_to(began, MINUTE)
    holding = next(i for i, b in enumerate(chart["buckets"]) if b["total"])
    _same_figures((await _drill(client, slo, _pin(chart, holding)))["figures"], chart["buckets"][holding])


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("window_days", list(WINDOWS))
async def test_a_store_that_began_in_the_cell_holding_now_counts_from_its_start(
    client, memory_telemetry_store, clock, window_days, kind,  # noqa: F811
):
    """A store that began 27 minutes before the read, sent 50 failed requests from earlier the same day. The whole
    chart dragged, its last cell is counted from the stored requests, and from the store's start, as its bars are:
    the figures, By time and the list leave those 50 out too, and the list has no reason to give for any missing."""
    slo = await _slo_of(kind, window_days)
    clock.at = floor_to(clock.at, DAY) - DAY + 14 * HOUR + 50 * MINUTE + 20 * SECOND
    began = floor_to(clock.at, HOUR) + 23 * MINUTE
    memory_telemetry_store._started_at = began + 10 * SECOND
    # Before the minute it began in, on a chart in minutes; before the hour, on one in hours
    older = began - (18 * MINUTE if window_days <= 7 else 63 * MINUTE)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *[_span(older + i * SECOND, ms=SLOW_MS, error=True) for i in range(50)],
        _span(began + 5 * MINUTE, ms=20.0, weight=190.0),
        *[_span(began + 5 * MINUTE, ms=SLOW_MS, error=True) for _ in range(10)],
    ])
    chart = await _chart(client, slo, f"now-{window_days}d")
    pin = _pin(chart, 0, len(chart["buckets"]) - 1)

    data = await _drill(client, slo, pin)
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)

    assert (sum(b["total"] for b in chart["buckets"]), sum(b["bad"] for b in chart["buckets"])) == (200, 10)
    assert (data["figures"]["total"], data["figures"]["bad"]) == (200.0, 10.0)
    _by_time_adds_up(data)
    assert resp.status_code == 200, resp.text
    page = resp.json()["data"]
    assert (page["matched"], len(page["spans"]), page["limited_by"]) == (10.0, 10, [])


@pytest.mark.parametrize("window_days", list(WINDOWS))
async def test_a_budget_is_its_chart_less_a_correction_across_the_stores_start(
    client, memory_telemetry_store, clock, window_days,  # noqa: F811
):
    """The charts keep the requests a correction covers. So the budget is the charts' less what the correction covers,
    with the failures from before the store began in neither."""
    await _read_at(clock, window_days)
    slo = await _slo_of(KINDS[0], window_days)
    began = await _young_store(memory_telemetry_store, clock)
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(began + 2 * HOUR, ms=SLOW_MS, error=True, weight=4.0)])
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=began - HOUR, end=began + HOUR, reason="moved stores",
    ))

    budget = (await measure_slos(get_tenant_id(), [slo], now=clock.at))[slo.id].budget
    chart = await _chart(client, slo, f"now-{window_days}d")

    total, bad = (sum(b[count] for b in chart["buckets"]) for count in ("total", "bad"))
    assert (total, bad) == (504, 14)
    assert (budget.total, budget.bad) == (total - 200, bad - 10)


@pytest.mark.parametrize("window_days,corrected_out", [(1, (0.0, 0.0)), (30, (20.0, 20.0))])
async def test_a_correction_takes_out_what_each_read_counted_across_the_stores_start(
    memory_telemetry_store, clock, window_days, corrected_out,  # noqa: F811
):
    """A store that began at 23 past an hour, sent 20 failed requests that ended at 16 past, and a correction from
    5 past to 25 past. A read in hours counts the store's whole first hour, those 20 with it, and the correction
    takes them out of it. A read in minutes counts from 23 past, so the correction has nothing there to take out:
    the 1-day SLO's reads are all in minutes, the 30-day one's in hours, but for the last day's burn. Either way
    the budget, the burndown's step, the hour's burn rate in the burn history and the last day's, and the window
    by the hour are counted from the 200 requests that came after the store began."""
    clock.at = floor_to(clock.at, DAY) - DAY + 13 * HOUR + 47 * MINUTE + 20 * SECOND
    slo = await _slo_of(KINDS[0], window_days)
    hour = floor_to(clock.at, HOUR) - 20 * HOUR
    began = hour + 23 * MINUTE
    memory_telemetry_store._started_at = began + 10 * SECOND
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *[_span(hour + 16 * MINUTE + i * SECOND, ms=SLOW_MS, error=True) for i in range(20)],
        _span(began + 5 * MINUTE, ms=20.0, weight=190.0),
        *[_span(began + 5 * MINUTE, ms=SLOW_MS, error=True) for _ in range(10)],
        _span(clock.at - 2 * HOUR, ms=20.0, weight=300.0),
    ])
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=hour + 5 * MINUTE, end=hour + 25 * MINUTE, reason="moved stores",
    ))
    step_ends = ceil_to(began, MINUTE * 15 if window_days == 1 else 6 * HOUR)

    budget = (await measure_slos(get_tenant_id(), [slo], now=clock.at))[slo.id].budget
    step = (await budget_step(get_tenant_id(), slo, step_ends, clock.at)).step
    hours = (await budget_series(get_tenant_id(), [slo], clock.at))[slo.id]
    burn = {point["timestamp"]: point["burn_rate"] for point in hours}
    last_day = (await burn_series(get_tenant_id(), [slo], clock.at - DAY, clock.at, HOUR, now=clock.at))[slo.id]
    window = (await hourly_counts(get_tenant_id(), [slo], clock.at))[slo.id]

    assert (budget.total, budget.bad) == (500, 10)
    assert (step.corrected_out.total, step.corrected_out.bad) == corrected_out
    assert (step.total - step.corrected_out.total, step.bad - step.corrected_out.bad) == (200, 10)
    assert burn[hour.isoformat()] == pytest.approx(5.0)
    assert {point["timestamp"]: point["burn_rate"] for point in last_day}[hour.isoformat()] == pytest.approx(5.0)
    assert (sum(c.total for c in window), sum(c.bad for c in window)) == (500, 10)
