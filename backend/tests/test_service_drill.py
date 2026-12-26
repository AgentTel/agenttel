"""GET /api/services/{name}/breakdown and /requests: a selection of a service chart's bars.

    GET /api/metrics/{name}/timeseries ──▶ meta: as_of, from, to, step_seconds, resolution_seconds, source
         │  the pin, as the panel takes it: the selected buckets' from and to, and that chart's plan
         ▼
    GET /breakdown ──▶ figures: each chart's value at the bucket (the Requests bar the last one's too,
                       the p99 and p50 in the same histogram bucket); over_p99; By time and By operation
                       add up to the requests and errors
    GET /requests ───▶ matched == figures.errors, over_p99 or total; the stored spans by the same rule

The service charts count what the service served, as an SLO on it counts, with no SLO: its entry spans
(SERVER here), not its call outs, while an operation's own chart counts that operation's spans
(test_service_page_counts_served_requests.py). The server's clock is held still (``clock``), as in
test_slo_drill.py.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

import pytest

from agenttel_server.api import services as services_api
from agenttel_server.auth import dependencies
from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.telemetry_store import MetricPoint, SpanRecord
from agenttel_server.platform import drill
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError, histogram
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, ceil_to, floor_to
from tests.test_slo_drill import OPERATION, SERVICE, Clock, _api_key, _iso, _marks, _span, _time

SECOND = timedelta(seconds=1)
QUARTER = 15 * MINUTE  # the 24-hour chart's step
CALL_OUT = "reserve-stock"
METRICS = ("throughput_rpm", "error_rate", "latency_p99_ms", "latency_p50_ms")

# The service page's ranges: (their length, the resolution the page asks for (hooks/useMetrics.ts),
# and By time for a middle bucket: bar_seconds and how many).
RANGES = {
    "1h": (HOUR, "1m", 60, 1),
    "6h": (6 * HOUR, "5m", 60, 5),
    "24h": (DAY, "15m", 60, 15),
    "7d": (7 * DAY, "1h", 60, 60),
    "30d": (30 * DAY, "6h", 900, 24),  # an hourly chart's 6 hours, read again in minutes
    "90d": (90 * DAY, "1d", 3600, 24),
}


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (metrics_module, services_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


async def _service(name: str = SERVICE) -> None:
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=name, tier="critical", first_seen=now - 100 * DAY, last_seen=now))


async def _traffic(store, now: datetime) -> list[SpanRecord]:
    """At every mark of test_slo_drill (the first, a middle and the last bucket of every range's chart):
    fast, slow (450 ms) and failed (1.3 s) requests with fractional weights, and a failed call out, which
    only the call out's own charts count: the whole service's count what it served."""
    spans = []
    for i, at in enumerate(_marks(now)):
        spans += [
            _span(at, ms=80.0, weight=10.5 + i),
            _span(at, ms=450.0, weight=2.25),
            _span(at, ms=1300.0, error=True, weight=1.5 + i % 3),
            _span(at, operation=CALL_OUT, kind="CLIENT", ms=30.0, error=True, weight=1.0),
        ]
    await store.write_spans(get_tenant_id(), spans)
    return spans


async def _chart(client, metric: str, start: datetime, end: datetime, resolution: str, operation: str = "") -> dict:
    """A service chart as the page asks for it: its points and meta."""
    resp = await client.get(f"/api/metrics/{SERVICE}/timeseries", params={
        "metric": metric, "start": start.isoformat(), "end": end.isoformat(), "resolution": resolution,
        "operation": operation,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _pin(meta: dict, first: datetime, last: datetime | None = None) -> dict:
    """The pin for the buckets from ``first`` to ``last`` (their starts) of a chart, as the panel takes it
    from the chart's meta: the last one's end, but never past the chart's to."""
    step = timedelta(seconds=meta["step_seconds"])
    end = min((last or first) + step, _time(meta["to"]))
    return {
        "from": _iso(first), "to": _iso(end), "step": meta["step_seconds"],
        "resolution": meta["resolution_seconds"], "as_of": meta["as_of"],
    }


def _value(chart: dict, start: datetime) -> float:
    return next(p["value"] for p in chart["data"] if _time(p["timestamp"]) == start)


async def _drill(client, pin: dict, rank: str = "total", headers: dict | None = None, **params) -> dict:
    resp = await client.get(f"/api/services/{SERVICE}/breakdown", params={**pin, "rank": rank, **params}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"]


async def _requests(client, pin: dict, match: str, **params) -> tuple[dict, dict]:
    resp = await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": match, **params})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"], body["meta"]


def _by_time_adds_up(data: dict) -> None:
    """By time's bars tile the selection, at most 60, and add up to its requests and errors."""
    bars = data["by_time"]["bars"]
    assert 1 <= len(bars) <= 60
    assert bars[0]["start"] == data["from"]
    assert _time(bars[-1]["end"]) == _time(data["to"])
    assert all(_time(a["end"]) == _time(b["start"]) for a, b in zip(bars, bars[1:]))
    for field in ("total", "errors"):
        assert data["figures"][field] == pytest.approx(sum(bar[field] for bar in bars)), field


def _ids(data: dict) -> list[str]:
    return [row["span_id"] for row in data["spans"]]


def _newest(spans: list[SpanRecord]) -> list[str]:
    return [s.span_id for s in sorted(spans, key=lambda s: (s.end_time, s.trace_id), reverse=True)]


# --- every page range: a bucket reads as each chart's bar ------------------------------------


@pytest.mark.parametrize("page_range", list(RANGES))
async def test_the_first_a_middle_and_the_last_bucket_read_as_each_charts_bar(
    client, memory_telemetry_store, clock, page_range,
):
    """Each of the four charts plans its own read and gives its own meta: drilled with that pin, the
    figures are that chart's value at the bucket. The last bucket is still filling, and its requests a
    minute are over the whole step, as the chart's last bar is."""
    length, resolution, bar_seconds, bars = RANGES[page_range]
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    charts = {metric: await _chart(client, metric, clock.at - length, clock.at, resolution) for metric in METRICS}
    meta = charts["throughput_rpm"]["meta"]
    assert meta["source"] == "spans"
    step = timedelta(seconds=meta["step_seconds"])
    starts = [_time(point["timestamp"]) for point in charts["throughput_rpm"]["data"]]
    middle = floor_to(clock.at - length / 2, step)

    for start in (starts[0], middle, starts[-1]):
        for metric, chart in charts.items():
            pin = _pin(chart["meta"], start)
            data = await _drill(client, pin)
            figures = data["figures"]
            assert figures["total"] > 0
            if metric in ("latency_p99_ms", "latency_p50_ms"):
                assert figures[metric] == _value(chart, start)  # the same histogram bucket, so the same value
            else:
                assert figures[metric] == pytest.approx(_value(chart, start), rel=1e-12)
            assert [_time(data[f]) for f in ("from", "to", "as_of")] == [_time(pin["from"]), _time(pin["to"]), clock.at]
            assert (data["in_progress"], data["settling"]) == (start == starts[-1], False)
            _by_time_adds_up(data)
        assert figures["errors"] == pytest.approx(figures["total"] * figures["error_rate"])
        if start == middle:
            assert (data["by_time"]["bar_seconds"], len(data["by_time"]["bars"])) == (bar_seconds, bars)


async def test_an_operations_chart_reads_as_its_bar(client, memory_telemetry_store, clock):
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, "error_rate", clock.at - DAY, clock.at, "15m", operation=CALL_OUT)
    start = floor_to(clock.at - DAY / 2, QUARTER)

    data = await _drill(client, _pin(chart["meta"], start), operation=CALL_OUT)

    assert data["figures"]["error_rate"] == _value(chart, start) == 1.0
    assert [row["operation"] for row in data["operations"]["rows"]] == [CALL_OUT]


@pytest.mark.parametrize("operation", ["", "all"], ids=["empty", "all"])
async def test_a_drill_reads_the_operation_its_chart_was_asked_with(client, memory_telemetry_store, clock, operation):
    """The service page asks its charts with operation='' for the whole service, and the timeseries reads
    'all' the same: drilled with the chart's own value, the figures are its bar's and the list is the whole
    service's, what it served: its call out is a row that counts nothing, and isn't listed."""
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, "throughput_rpm", clock.at - DAY, clock.at, "15m", operation=operation)
    start = floor_to(clock.at - DAY / 2, QUARTER)
    pin = {**_pin(chart["meta"], start), "operation": operation}

    data = await _drill(client, pin)
    every, _ = await _requests(client, pin, "all")

    assert data["figures"]["throughput_rpm"] == pytest.approx(_value(chart, start), rel=1e-12)
    assert {row["operation"]: row["total"] > 0 for row in data["operations"]["rows"]} == {OPERATION: True, CALL_OUT: False}
    assert every["matched"] == data["figures"]["total"] > 0
    assert {row["operation"] for row in every["spans"]} == {OPERATION}
    assert (every["traces_link"]["operation"], every["traces_link"]["entry"]) == (None, "served")


async def test_a_browser_clock_ahead_of_the_servers_still_drills_the_last_bucket(client, memory_telemetry_store, clock):
    """The page asks for its range by the browser's clock, two minutes ahead here: the chart reads up to the
    server's now and says so, so the last bucket's pin, never past meta.to, is never past as_of either, and
    reads as its bar. It was a 422, "to can't be after the chart's as_of"."""
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    end = clock.at + 2 * MINUTE
    chart = await _chart(client, "throughput_rpm", end - DAY, end, "15m")
    meta = chart["meta"]
    last = _time(chart["data"][-1]["timestamp"])

    data = await _drill(client, _pin(meta, last))

    assert _time(meta["to"]) == _time(meta["as_of"]) == clock.at
    assert last == floor_to(clock.at, QUARTER)
    assert (data["figures"]["throughput_rpm"], data["in_progress"]) == (pytest.approx(_value(chart, last), rel=1e-12), True)


# --- a drag ----------------------------------------------------------------------------------


async def test_a_drags_rate_is_the_mean_of_its_bars(client, memory_telemetry_store, clock):
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, "throughput_rpm", clock.at - DAY, clock.at, "15m")
    first = floor_to(clock.at - DAY / 2, QUARTER) - QUARTER
    picked = [_value(chart, first + k * QUARTER) for k in range(3)]

    data = await _drill(client, _pin(chart["meta"], first, first + 2 * QUARTER))

    assert data["figures"]["throughput_rpm"] == pytest.approx(sum(picked) / 3)
    assert data["figures"]["total"] == pytest.approx(sum(picked) * 15)
    assert (data["by_time"]["bar_seconds"], len(data["by_time"]["bars"])) == (60, 45)
    _by_time_adds_up(data)


async def test_a_drag_over_60_buckets_has_wider_bars_each_at_its_own_rate(client, memory_telemetry_store, clock):
    """101 hourly buckets: bars of 6 hours from the selection's start, the last one 5 hours, each bar's
    requests a minute over its own length."""
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, "throughput_rpm", clock.at - 7 * DAY, clock.at, "1h")
    first = _time(chart["data"][0]["timestamp"])

    data = await _drill(client, _pin(chart["meta"], first, first + 100 * HOUR))

    by_time = data["by_time"]
    assert (by_time["bar_seconds"], by_time["anchored"], len(by_time["bars"])) == (21600, "from", 17)
    _by_time_adds_up(data)
    for bar in by_time["bars"]:
        minutes = (_time(bar["end"]) - _time(bar["start"])) / MINUTE
        assert minutes == (300 if bar is by_time["bars"][-1] else 360)
        assert bar["throughput_rpm"] == pytest.approx(bar["total"] / minutes)
    assert data["figures"]["throughput_rpm"] == pytest.approx(data["figures"]["total"] / (101 * 60))
    assert any(bar["total"] > 0 for bar in by_time["bars"])


# --- the Latency chart: the p99's bucket, and what lies above it -------------------------------


async def test_over_p99_counts_what_lies_above_the_p99s_bucket_and_the_slow_list_lists_it(
    client, memory_telemetry_store, clock,
):
    """1,000 requests: the 990th by duration is in 450 ms's histogram bucket, so the p99 is there, and the 9
    slower ones are over it: the slow list's population, slowest first."""
    await _service()
    at = clock.at - 10 * MINUTE
    slow = [_span(at - n * SECOND, ms=900.0) for n in range(5)] + [_span(at, ms=2000.0, error=True) for _ in range(4)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(at, ms=50.0, weight=985.0), *[_span(at, ms=450.0) for _ in range(6)], *slow,
    ])
    chart = await _chart(client, "latency_p99_ms", clock.at - HOUR, clock.at, "1m")
    start = floor_to(at, MINUTE)
    pin = _pin(chart["meta"], start)

    figures = (await _drill(client, pin))["figures"]
    p99 = histogram.bucket_index(450.0)
    assert figures["latency_p99_ms"] == _value(chart, start) == histogram.bucket_value(p99)
    assert (figures["total"], figures["over_p99"]) == (1000.0, 9.0)

    data, meta = await _requests(client, pin, "slow")
    assert (data["matched"], data["order"]) == (figures["over_p99"], "slowest")
    assert sorted(_ids(data)[:4]) == sorted(s.span_id for s in slow[5:])  # the 2 s ones first
    assert sorted(_ids(data)) == sorted(s.span_id for s in slow)
    assert (data["stored"], data["limited_by"], meta["has_more"]) == ({"spans": 9, "weight": 9.0, "capped": False}, [], False)
    link = data["traces_link"]
    assert (link["service"], link["operation"], link["entry"], link["tab"]) == (SERVICE, None, "served", "slow")
    assert link["min_duration"] == histogram.bucket_upper(p99)  # at full precision
    assert (_time(link["from"]), _time(link["to"])) == (_time(pin["from"]), _time(pin["to"]))

    newest, _ = await _requests(client, pin, "slow", order="newest")
    assert _ids(newest) == _newest(slow)


# --- By operation ----------------------------------------------------------------------------


@pytest.mark.parametrize(("rank", "named", "folded"), [
    ("errors", [f"op-{n:02d}" for n in range(54, 4, -1)], 5),  # the most errors first: op-00 to op-04 folded
    ("total", [f"op-{n:02d}" for n in range(50)], 5),  # the most requests first: op-50 to op-54 folded
])
async def test_by_operation_ranks_by_errors_or_requests_and_adds_up(
    client, memory_telemetry_store, clock, rank, named, folded,
):
    await _service()
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        span
        for n in range(55)
        for span in (
            _span(at, operation=f"op-{n:02d}", ms=40.0 + n, weight=(60 - n) * 10.0),
            _span(at, operation=f"op-{n:02d}", ms=900.0, error=True, weight=n + 0.5),
        )
    ])
    chart = await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m")

    data = await _drill(client, _pin(chart["meta"], floor_to(at, MINUTE)), rank=rank)

    operations = data["operations"]
    assert operations["rank"] == rank
    assert [row["operation"] for row in operations["rows"]] == named
    row = next(row for row in operations["rows"] if row["operation"] == "op-07")
    assert row == {
        "operation": "op-07", "total": 537.5, "errors": 7.5, "error_rate": pytest.approx(7.5 / 537.5),
        "latency_p99_ms": histogram.bucket_value(histogram.bucket_index(900.0)),
    }
    others = operations["others"]
    assert others["operations"] == folded
    figures = data["figures"]
    for field in ("total", "errors"):
        assert figures[field] == pytest.approx(sum(row[field] for row in operations["rows"]) + others[field])


# --- the request lists -----------------------------------------------------------------------


async def test_the_errors_and_all_lists_hold_every_span_the_bars_count(client, memory_telemetry_store, clock):
    """Every request the service served, of each of its operations, newest first, and none of its call
    outs, which the bars don't count. Sampled spans weigh the bar's requests, so the all list says so; the
    failed ones here weigh one each, and the errors list covers its bar."""
    await _service()
    start = floor_to(clock.at, QUARTER) - 4 * QUARTER
    failed = [_span(start + m * MINUTE + 10 * SECOND, ms=1300.0, error=True) for m in range(12)]
    failed += [_span(start + m * MINUTE + 20 * SECOND, operation="GET /cart", error=True) for m in range(12)]
    fine = [_span(start + m * MINUTE + 30 * SECOND, weight=4.0) for m in range(15)]
    calls = [_span(start + m * MINUTE + 25 * SECOND, operation=CALL_OUT, kind="CLIENT", error=True) for m in range(12)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*failed, *fine, *calls])
    chart = await _chart(client, "error_rate", clock.at - DAY, clock.at, "15m")
    pin = _pin(chart["meta"], start)
    figures = (await _drill(client, pin, rank="errors"))["figures"]
    assert (figures["total"], figures["errors"]) == (84.0, 24.0)

    errors, meta = await _requests(client, pin, "errors")
    assert (errors["matched"], errors["order"], errors["groups"]) == (figures["errors"], "newest", None)
    assert _ids(errors) == _newest(failed)[:20]
    assert (errors["stored"], errors["limited_by"]) == ({"spans": 24, "weight": 24.0, "capped": False}, [])
    assert (meta["limit"], meta["has_more"]) == (20, True)
    assert {row["operation"] for row in errors["spans"]} == {OPERATION, "GET /cart"}
    assert (errors["traces_link"]["tab"], errors["traces_link"]["entry"], errors["traces_link"]["min_duration"]) == (
        "errors", "served", None,
    )
    longer, meta = await _requests(client, pin, "errors", limit=40)
    assert (_ids(longer), meta["has_more"]) == (_newest(failed), False)

    every, _ = await _requests(client, pin, "all", limit=40)
    assert every["matched"] == figures["total"]
    assert _ids(every) == _newest([*failed, *fine])[:39]
    assert (every["stored"], every["limited_by"]) == ({"spans": 39, "weight": 84.0, "capped": False}, ["sampled"])
    assert every["traces_link"]["tab"] == "all"


@pytest.mark.parametrize(("length", "resolution"), [(DAY, "15m"), (30 * DAY, "6h")], ids=["in minutes", "in hours"])
@pytest.mark.parametrize("match", ["errors", "slow"])
async def test_a_live_buckets_list_holds_no_request_that_ended_after_the_chart(
    client, memory_telemetry_store, clock, length, resolution, match,
):
    """The chart's last bucket, still filling at its as_of. Slow failed requests that end after it, in as_of's
    own minute and later in its hour, are stored by the click two minutes on: the bar never counted them, and
    neither the Errors nor the Latency list lists or counts them, so a page of what it drew has no more. Open in
    Traces ends at as_of too. The p99's bucket (450 ms) stays where it was with them or without."""
    await _service()
    as_of = clock.at
    failed = [_span(as_of - (5 + n) * SECOND, ms=2000.0, error=True) for n in range(4)]
    failed += [_span(as_of - (10 + n) * SECOND, ms=50.0, error=True) for n in range(3)]
    slow = [_span(as_of - (20 + n) * SECOND, ms=900.0) for n in range(5)] + failed[:4]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(as_of - 40 * SECOND, ms=50.0, weight=2000.0), *(_span(as_of - (50 + n) * SECOND, ms=450.0) for n in range(15)),
        *failed, *slow[:5],
    ])
    chart = await _chart(client, "latency_p99_ms" if match == "slow" else "error_rate", as_of - length, as_of, resolution)
    pin = _pin(chart["meta"], _time(chart["data"][-1]["timestamp"]))
    assert _time(chart["meta"]["as_of"]) == _time(pin["to"]) == as_of
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(as_of + 10 * SECOND, ms=3000.0, error=True),
        _span(as_of + 20 * SECOND, ms=3000.0, error=True),
        _span(as_of + 20 * MINUTE, ms=3000.0, error=True),
    ])
    clock.at = as_of + 2 * MINUTE

    figures = (await _drill(client, pin, rank="errors" if match == "errors" else "total"))["figures"]
    data, meta = await _requests(client, pin, match)

    expected = failed if match == "errors" else slow
    assert sorted(_ids(data)) == sorted(span.span_id for span in expected)
    assert data["stored"] == {"spans": len(expected), "weight": float(len(expected)), "capped": False}
    assert (data["limited_by"], meta["has_more"]) == ([], False)
    assert _time(data["traces_link"]["to"]) == as_of
    if match == "slow":
        assert data["traces_link"]["min_duration"] == histogram.bucket_upper(histogram.bucket_index(450.0))
    in_the_bar = 2 if resolution == "15m" else 3
    assert data["matched"] == figures["errors" if match == "errors" else "over_p99"] == len(expected) + in_the_bar


@pytest.mark.parametrize("case", ["a past range's to inside its minute", "a to a little after as_of"])
async def test_open_in_traces_opens_the_requests_up_to_where_the_list_stops(client, memory_telemetry_store, clock, case):
    """As on an SLO's list: a past range ending 30 s into a minute opens the failure 10 s after its to, which
    its last bar counts, as the list does; a pin whose to is 30 s after as_of opens none that ended after
    as_of, which no bar drew."""
    await _service()
    as_of, past = clock.at, case.startswith("a past")
    end = floor_to(as_of, QUARTER) - 4 * QUARTER + 7 * MINUTE + 30 * SECOND if past else as_of
    counted = [_span(end - 20 * SECOND, error=True), _span(end - 40 * SECOND, error=True)]
    late = _span(end + 10 * SECOND, error=True)
    await memory_telemetry_store.write_spans(get_tenant_id(), [*counted, late] if past else counted)
    meta = (await _chart(client, "error_rate", end - DAY, end, "15m"))["meta"]
    pin = _pin(meta, floor_to(end, QUARTER))
    if past:
        counted.append(late)
        assert _time(meta["to"]) == _time(pin["to"]) == end
    else:
        pin["to"] = _iso(as_of + 30 * SECOND)
        await memory_telemetry_store.write_spans(get_tenant_id(), [late])
        clock.at = as_of + 2 * MINUTE

    data, _ = await _requests(client, pin, "errors")

    link = data["traces_link"]
    # The rollups count by the minute: matched holds the late one either way, so far in a live bucket.
    assert (_time(link["to"]), data["matched"]) == (ceil_to(end, MINUTE) if past else as_of, 3.0)
    assert sorted(_ids(data)) == sorted(s.span_id for s in counted)
    tab = await client.get("/api/traces/errors", params={
        "service_name": link["service"], "from": link["from"], "to": link["to"], "limit": 100,
    })
    assert tab.status_code == 200, tab.text
    assert sorted(row["span_id"] for row in tab.json()["data"]) == sorted(_ids(data))


async def test_an_operations_list_holds_its_own(client, memory_telemetry_store, clock):
    await _service()
    at = clock.at - 10 * MINUTE
    ours = [_span(at - n * SECOND, error=True) for n in range(3)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *ours, _span(at, operation=CALL_OUT, kind="CLIENT", error=True), _span(at, operation="GET /cart", error=True),
    ])
    chart = await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m")
    pin = _pin(chart["meta"], floor_to(at, MINUTE))

    figures = (await _drill(client, pin, operation=OPERATION))["figures"]
    data, _ = await _requests(client, pin, "errors", operation=OPERATION)

    assert data["matched"] == figures["errors"] == 3.0
    assert _ids(data) == _newest(ours)
    assert data["traces_link"]["operation"] == OPERATION

    # The Traces page's all tab keeps no operation (GET /api/traces): the link says it opens the whole service.
    every, _ = await _requests(client, pin, "all", operation=OPERATION)
    assert (every["matched"], _ids(every)) == (figures["total"], _newest(ours))
    assert (every["traces_link"]["tab"], every["traces_link"]["operation"]) == ("all", None)


async def test_a_whole_services_newest_list_reads_from_the_minute_its_limit_needs(
    client, memory_telemetry_store, clock, monkeypatch,
):
    """A whole service's spans can't be read in time order across its operations, so the Errors list's first
    read reads from the minute the rollups say, not from the 30-day chart's hourly cell: a failure every 5
    minutes, another operation's every other one, and the newest 20 from the 20th minute of the bucket's fifth
    hour."""
    await _service()
    start = floor_to(clock.at - 2 * DAY, 6 * HOUR)
    failed = [
        _span(start + i * 5 * MINUTE + 30 * SECOND, operation=(OPERATION, "GET /cart")[i % 2], error=True)
        for i in range(72)
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*failed, _span(start + HOUR)])
    pin = _pin((await _chart(client, "error_rate", clock.at - 30 * DAY, clock.at, "6h"))["meta"], start)
    real, finds = memory_telemetry_store.find_spans, []

    async def recorded(tenant_id, query, **kwargs):
        finds.append(query)
        return await real(tenant_id, query, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "find_spans", recorded)
    data, _ = await _requests(client, pin, "errors")

    assert _ids(data) == _newest(failed)[:20]
    assert [query.start for query in finds] == [start + 4 * HOUR + 20 * MINUTE]


async def test_open_in_traces_over_a_drag_past_7_days_starts_where_the_list_reads(client, memory_telemetry_store, clock):
    """Ten days of the 30-day Errors chart: the list reads the last 7, and so does Open in Traces, which the
    errors tab then takes (from the selection's start it was a 422, "at most 7 days")."""
    await _service()
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(clock.at - k * 6 * HOUR - 2 * HOUR, error=True) for k in range(60)
    ])
    chart = await _chart(client, "throughput_rpm", clock.at - 30 * DAY, clock.at, "6h")
    last = floor_to(clock.at, 6 * HOUR) - 6 * HOUR  # closed
    pin = _pin(chart["meta"], last - 39 * 6 * HOUR, last)

    data, _ = await _requests(client, pin, "errors")

    link = data["traces_link"]
    assert data["limited_by"] == ["expired_before"]
    assert (data["traces"]["kept_days"], data["traces"]["reach_days"], data["traces"]["cut_by"]) == (None, 7, "reach")
    assert (_time(link["from"]), _time(link["to"])) == (_time(data["traces"]["held_from"]), _time(pin["to"]))
    tab = await client.get("/api/traces/errors", params={
        "service_name": link["service"], "from": link["from"], "to": link["to"], "limit": 100,
    })
    assert tab.status_code == 200, tab.text
    assert len(tab.json()["data"]) == data["stored"]["spans"] == 28


async def test_nothing_to_list_reads_no_stored_spans(client, memory_telemetry_store, clock, monkeypatch):
    await _service()
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(at, weight=50.0)])
    chart = await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m")

    async def no_raw_read(*args, **kwargs):
        raise AssertionError("read a stored span")

    monkeypatch.setattr(memory_telemetry_store, "count_spans", no_raw_read)
    monkeypatch.setattr(memory_telemetry_store, "find_spans", no_raw_read)
    data, meta = await _requests(client, _pin(chart["meta"], floor_to(at, MINUTE)), "errors")
    assert (data["matched"], data["spans"], data["limited_by"], meta["has_more"]) == (0.0, [], [], False)
    empty, _ = await _requests(client, _pin(chart["meta"], floor_to(at, MINUTE) - MINUTE), "slow")
    assert (empty["matched"], empty["traces_link"]["min_duration"]) == (0.0, None)


async def test_every_series_read_of_a_drill_down_is_a_lookup(client, memory_telemetry_store, clock, monkeypatch):
    """By time's minutes inside the 30-day chart's hours, and each list's cells, are read as lookups: under
    the store's lookup limit, as the breakdown's own read is."""
    await _service()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, "error_rate", clock.at - 30 * DAY, clock.at, "6h")
    pin = _pin(chart["meta"], floor_to(clock.at - 15 * DAY, 6 * HOUR))
    real, lookups = memory_telemetry_store.sli_series, []

    async def recorded(*args, **kwargs):
        lookups.append(kwargs.get("lookup", False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", recorded)
    assert (await _drill(client, pin, rank="errors"))["by_time"]["bar_seconds"] == 900
    for match in ("errors", "slow", "all"):
        await _requests(client, pin, match)

    assert len(lookups) >= 4 and all(lookups)


@pytest.fixture
def gate(monkeypatch):
    """A gate of its own, waiting 50 ms rather than 2 s."""
    monkeypatch.setattr(drill, "_raw_gates", WeakKeyDictionary())
    monkeypatch.setattr(drill, "RAW_SLOT_WAIT", timedelta(milliseconds=50))
    return drill


async def test_a_list_waits_its_turn_at_the_gate(client, memory_telemetry_store, clock, gate, isolated_test_tenant):
    await _service()
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(at, error=True)])
    pin = _pin((await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m"))["meta"], floor_to(at, MINUTE))
    release = asyncio.Event()

    async def hold() -> None:
        async with drill.raw_slot(isolated_test_tenant):
            await release.wait()

    holding = [asyncio.create_task(hold()) for _ in range(2)]
    for _ in range(5):
        await asyncio.sleep(0)
    try:
        busy = await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": "errors"})
        assert (busy.status_code, busy.headers["retry-after"]) == (429, "2")
        assert (await client.get(f"/api/services/{SERVICE}/breakdown", params={**pin, "rank": "errors"})).status_code == 200
    finally:
        release.set()
        await asyncio.gather(*holding)
    assert len((await _requests(client, pin, "errors"))[0]["spans"]) == 1


# --- the envelope, and refusals --------------------------------------------------------------


async def test_the_answers_are_in_the_envelope(client, memory_telemetry_store, clock):
    await _service()
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(clock.at - 10 * MINUTE, error=True)])
    meta = (await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m"))["meta"]
    pin = _pin(meta, floor_to(clock.at - 10 * MINUTE, MINUTE))

    body = (await client.get(f"/api/services/{SERVICE}/breakdown", params={**pin, "rank": "errors"})).json()
    assert set(body) == {"data", "error", "meta"}
    assert "timestamp" in body["meta"]
    assert set(body["data"]) == {
        "service", "from", "to", "as_of", "in_progress", "settling", "figures", "by_time", "operations", "traces",
        "activity_from",
    }
    assert set(body["data"]["figures"]) == {
        "total", "errors", "error_rate", "throughput_rpm", "latency_p50_ms", "latency_p99_ms", "over_p99",
    }
    assert set(body["data"]["by_time"]["bars"][0]) == {
        "start", "end", "total", "errors", "error_rate", "throughput_rpm", "latency_p50_ms", "latency_p99_ms",
    }
    assert set(body["data"]["operations"]) == {"rank", "rows", "others"}
    assert set(body["data"]["operations"]["rows"][0]) == {"operation", "total", "errors", "error_rate", "latency_p99_ms"}
    assert set(body["data"]["traces"]) == {
        "kept_days", "reach_days", "held_from", "expired", "partly_expired", "cut_by",
    }

    body = (await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": "errors"})).json()
    assert set(body) == {"data", "error", "meta"}
    assert set(body["meta"]) >= {"limit", "has_more", "timestamp"}
    assert set(body["data"]) == {
        "from", "to", "as_of", "order", "matched", "spans", "stored", "groups", "traces", "limited_by", "traces_link",
    }


async def test_a_chart_drawn_from_metric_points_is_a_422(client, memory_telemetry_store, clock):
    """No spans: the chart is the service's OTLP metric points, which nothing drills into."""
    await _service()
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_metric_points(get_tenant_id(), [
        MetricPoint(service_name=SERVICE, operation_name=OPERATION, metric_name="latency_p99_ms", timestamp=at, value=250.0),
    ])
    chart = await _chart(client, "latency_p99_ms", clock.at - HOUR, clock.at, "1m")
    assert chart["meta"]["source"] == "metric_points"
    pin = {**_pin(chart["meta"], floor_to(at, MINUTE)), "source": chart["meta"]["source"]}

    for route, params in (("breakdown", {"rank": "total"}), ("requests", {"match": "slow"})):
        resp = await client.get(f"/api/services/{SERVICE}/{route}", params={**pin, **params})
        assert resp.status_code == 422
        assert resp.json() == {"detail": "This chart is drawn from metric points: there are no spans to break down"}
    assert (await _drill(client, {**pin, "source": "spans"}))["figures"]["total"] == 0.0


async def test_a_service_that_isnt_there_is_a_404(client, memory_telemetry_store, clock, isolated_test_tenant):
    await _service()
    pin = _pin((await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m"))["meta"], floor_to(clock.at, MINUTE))
    set_tenant_id(f"other_{uuid.uuid4().hex[:8]}")
    await _service("theirs")
    set_tenant_id(isolated_test_tenant)

    for name in ("nope", "theirs"):
        for route, params in (("breakdown", {"rank": "total"}), ("requests", {"match": "all"})):
            resp = await client.get(f"/api/services/{name}/{route}", params={**pin, **params})
            assert resp.status_code == 404
            assert resp.json() == {"detail": f"Service {name} not found"}


async def test_a_pin_no_chart_sent_or_a_list_no_page_has_is_a_422(client, memory_telemetry_store, clock):
    await _service()
    meta = (await _chart(client, "throughput_rpm", clock.at - DAY, clock.at, "15m"))["meta"]
    pin = _pin(meta, floor_to(clock.at, QUARTER) - 4 * QUARTER)

    off_grid = {**pin, "from": _iso(_time(pin["from"]) + MINUTE), "rank": "total"}
    resp = await client.get(f"/api/services/{SERVICE}/breakdown", params=off_grid)
    assert (resp.status_code, resp.json()) == (422, {"detail": "from must be the start of one of the chart's buckets"})

    clock.at += HOUR + MINUTE
    resp = await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": "errors"})
    assert resp.status_code == 422
    assert "out of date" in resp.json()["detail"]
    clock.at -= HOUR + MINUTE

    for route, params in (
        ("breakdown", {}),  # no rank
        ("breakdown", {"rank": "slow"}),
        ("requests", {}),  # no match
        ("requests", {"match": "errors", "limit": 30}),
        ("requests", {"match": "errors", "order": "oldest"}),
    ):
        resp = await client.get(f"/api/services/{SERVICE}/{route}", params={**pin, **params})
        assert resp.status_code == 422, (route, params)


async def test_a_store_that_cant_answer_or_wont_is_a_503_or_a_422_in_the_envelope(
    client, memory_telemetry_store, clock, monkeypatch,
):
    await _service()
    pin = _pin((await _chart(client, "error_rate", clock.at - HOUR, clock.at, "1m"))["meta"], floor_to(clock.at, MINUTE))

    memory_telemetry_store.available = False
    resp = await client.get(f"/api/services/{SERVICE}/breakdown", params={**pin, "rank": "total"})
    assert resp.status_code == 503
    assert resp.json()["data"] is None and resp.json()["error"]
    memory_telemetry_store.available = True

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("over the reader's limit")

    monkeypatch.setattr(memory_telemetry_store, "sli_breakdown", too_costly)
    resp = await client.get(f"/api/services/{SERVICE}/breakdown", params={**pin, "rank": "total"})
    assert resp.status_code == 422
    assert resp.json()["data"] is None and resp.json()["error"]


# --- who can read it -----------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["viewer", "viewer's API key", "read-only demo visitor"])
async def test_whoever_reads_the_chart_reads_its_breakdown_and_requests(
    client, memory_telemetry_store, as_role, isolated_test_tenant, monkeypatch, caller,
):
    """As on the charts: any signed-in role, an API key, and on a read-only demo a visitor without
    credentials. Another tenant's viewer finds no such service (test_a_service_that_isnt_there_is_a_404)."""
    await _service()
    failed = _span(datetime.now(timezone.utc) - 10 * SECOND, error=True)
    await memory_telemetry_store.write_spans(get_tenant_id(), [failed])
    if caller == "viewer":
        headers = await as_role(Role.VIEWER)
    elif caller == "viewer's API key":
        await as_role(Role.VIEWER)  # auth on
        headers = await _api_key(Role.VIEWER, isolated_test_tenant)
    else:
        await as_role(Role.VIEWER)
        monkeypatch.setattr(settings, "read_only_demo", True)
        monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the demo shows this test's tenant
        headers = {}

    now = datetime.now(timezone.utc)
    resp = await client.get(f"/api/metrics/{SERVICE}/timeseries", headers=headers, params={
        "metric": "error_rate", "start": (now - HOUR).isoformat(), "end": now.isoformat(), "resolution": "1m",
    })
    assert resp.status_code == 200, resp.text
    chart = resp.json()
    start = floor_to(failed.end_time, MINUTE)
    pin = _pin(chart["meta"], start)
    figures = (await _drill(client, pin, headers=headers))["figures"]
    assert figures["error_rate"] == _value(chart, start) == 1.0
    resp = await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": "errors"}, headers=headers)
    assert resp.status_code == 200, resp.text
    assert _ids(resp.json()["data"]) == [failed.span_id]
