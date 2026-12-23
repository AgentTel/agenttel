"""GET /api/slos/{id}/breakdown: a selection of an SLO chart's bars, broken down.

    GET /series ─────▶ as_of, step_seconds, resolution_seconds, the buckets
         │  the pin, as the panel takes it: the selected buckets' from and to, and the chart's plan
         ▼
    GET /breakdown ──▶ figures == the selected bars added up, the p99 in the same histogram bucket;
                       By time, By operation and By duration add up to figures.bad

The server's clock is held still (``clock``), at 29.5 s past a minute and 37 past an hour, so a test
knows which of each chart's buckets a request lands in and none is on a step's edge.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.auth import dependencies
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import APIKeyCreate, Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import RetentionSettings, SpanRecord
from agenttel_server.platform import time_range as time_range_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.retention import ControlPlaneRetention, retention_policy
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    histogram,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, floor_to

SERVICE, OPERATION = "checkout", "POST /payments"
SECOND = timedelta(seconds=1)

# The time control's ranges: (from, its length, step_seconds, resolution_seconds).
RANGES = {
    "1h": ("now-1h", HOUR, 60, 60),
    "6h": ("now-6h", 6 * HOUR, 300, 60),
    "24h": ("now-24h", DAY, 900, 60),
    "7d": ("now-7d", 7 * DAY, 3600, 60),
    "30d": ("now-30d", 30 * DAY, 21600, 3600),
    "90d": ("now-90d", 90 * DAY, 86400, 3600),
}


class Clock:
    """The server's now, held at ``at`` until a test moves it: what /series plans against, and a drill
    request's own clock."""

    def __init__(self, at: datetime) -> None:
        self.at = at
        clock = self

        class Held(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.at.astimezone(tz) if tz is not None else clock.at.replace(tzinfo=None)

        self.datetime = Held


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (time_range_module, slos_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _iso(value: datetime) -> str:
    """A time as the frontend writes one."""
    return value.isoformat().replace("+00:00", "Z")


def _span(
    at: datetime, *, operation: str = OPERATION, ms: float = 80.0, error: bool = False, weight: float = 1.0,
    kind: str = "SERVER",
) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=SERVICE, operation_name=operation,
        span_kind=kind, start_time=at - timedelta(milliseconds=ms), end_time=at, duration_ms=ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


def _marks(now: datetime) -> list[datetime]:
    """A time in the first, a middle and the last bucket of every range's chart as of ``now``. In the first,
    one just after the range starts, which the chart counts, and the bucket's middle, which it counts only
    when that's after the range's start too."""
    marks = []
    for _, length, step_seconds, _ in RANGES.values():
        step = timedelta(seconds=step_seconds)
        marks += [now - length + SECOND, floor_to(now - length, step) + step / 2, floor_to(now - length / 2, step) + step / 3, now - SECOND]
    return marks


async def _traffic(store, now: datetime) -> None:
    """At every mark, sampled requests: fast ones, slow ones (450 ms) and failed ones (1.3 s), with
    fractional weights."""
    spans = []
    for i, at in enumerate(_marks(now)):
        spans += [
            _span(at, ms=80.0, weight=10.5 + i),
            _span(at, ms=450.0, weight=2.25),
            _span(at, ms=1300.0, error=True, weight=1.5 + i % 3),
        ]
    await store.write_spans(get_tenant_id(), spans)


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.995, operation: str | None = OPERATION,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} {slo_type.value}", service_name=SERVICE, operation_name=operation,
        slo_type=slo_type, target=target,
    )
    await storage.save_slo(slo)
    return slo


async def _chart(client, slo: SloDefinition, since: str) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/series", params={"from": since})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _pin(chart: dict, first: int, last: int | None = None) -> dict:
    """The pin for buckets ``first`` to ``last`` of a chart, as the panel takes it: the first one's start, or
    the chart's from for its first bucket, which counts from there; the last one's end, but never past the
    chart's to."""
    buckets, step = chart["buckets"], timedelta(seconds=chart["step_seconds"])
    end = _time(buckets[first if last is None else last]["start"]) + step
    return {
        "from": buckets[first]["start"] if first else chart["from"], "to": _iso(min(end, _time(chart["to"]))),
        "step": chart["step_seconds"], "resolution": chart["resolution_seconds"], "as_of": chart["as_of"],
    }


async def _drill(client, slo: SloDefinition, pin: dict, headers: dict | None = None) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"]


def _p99_bucket(value: float | None) -> int | None:
    return None if value is None else histogram.bucket_index(value)


def _same_figures(figures: dict, bucket: dict) -> None:
    """A drill's figures are the bar's: counts within float order, SLI and burn rate as rounded, the p99 in
    the same histogram bucket."""
    for field, rounding in (("total", 1e-9), ("errors", 1e-9), ("bad", 1e-9), ("sli", 1e-6), ("burn_rate", 1e-4)):
        if bucket[field] is None:
            assert figures[field] is None, field
        else:
            assert figures[field] == pytest.approx(bucket[field], abs=rounding), field
    assert _p99_bucket(figures["p99_ms"]) == _p99_bucket(bucket["p99_ms"])


def _added_up(rows: list[dict], *fields: str) -> dict:
    return {field: pytest.approx(sum(row[field] for row in rows)) for field in fields}


def _by_time_adds_up(data: dict) -> None:
    """By time's bars tile the selection, at most 60, and add up to its figures."""
    bars = data["by_time"]["bars"]
    assert 1 <= len(bars) <= 60
    assert bars[0]["start"] == data["from"]
    assert _time(bars[-1]["end"]) == _time(data["to"])
    assert all(_time(a["end"]) == _time(b["start"]) for a, b in zip(bars, bars[1:]))
    figures = data["figures"]
    assert {f: figures[f] for f in ("total", "errors", "bad")} == _added_up(bars, "total", "errors", "bad")


def _index(chart: dict, start: datetime) -> int:
    return next(i for i, b in enumerate(chart["buckets"]) if _time(b["start"]) == start)


# --- every page range: a bucket reads as its bar ---------------------------------------------


@pytest.mark.parametrize("page_range", list(RANGES))
async def test_the_first_a_middle_and_the_last_bucket_read_as_their_bars(client, memory_telemetry_store, clock, page_range):
    since, length, step_seconds, resolution_seconds = RANGES[page_range]
    slo = await _slo()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, since)
    assert (chart["step_seconds"], chart["resolution_seconds"]) == (step_seconds, resolution_seconds)
    step = timedelta(seconds=step_seconds)
    assert _time(chart["buckets"][0]["start"]) == floor_to(clock.at - length, step)

    last = len(chart["buckets"]) - 1
    for i in (0, _index(chart, floor_to(clock.at - length / 2, step)), last):
        bucket = chart["buckets"][i]
        assert bucket["total"] > 0
        pin = _pin(chart, i)
        data = await _drill(client, slo, pin)

        assert (data["from"], _time(data["to"]), data["as_of"]) == (pin["from"], _time(pin["to"]), chart["as_of"])
        _same_figures(data["figures"], bucket)
        _by_time_adds_up(data)
        assert (data["in_progress"], data["settling"]) == (i == last, False)
        assert data["rule"] == {"slow_over_ms": None, "sli_set": "served", "entry_lookback_days": 90}
        assert (data["group_by"], data["operations"], data["durations"]) == ("status", None, None)
        assert data["slo_updated_at"] == chart["slo_updated_at"]


@pytest.mark.parametrize("page_range", ["24h", "30d"])
async def test_a_latency_slos_buckets_read_as_its_bars_and_its_bands_add_up(
    client, memory_telemetry_store, clock, page_range,
):
    since, length, step_seconds, _ = RANGES[page_range]
    slo = await _slo(SloType.LATENCY, 300.0)
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, since)

    step = timedelta(seconds=step_seconds)
    for i in (0, _index(chart, floor_to(clock.at - length / 2, step)), len(chart["buckets"]) - 1):
        data = await _drill(client, slo, _pin(chart, i))
        _same_figures(data["figures"], chart["buckets"][i])
        assert data["figures"]["bad"] > 0  # the 450 ms and 1.3 s requests
        _by_time_adds_up(data)
        assert data["group_by"] == "duration"
        assert data["figures"]["bad"] == _added_up(data["durations"], "bad")["bad"]
        assert data["rule"]["slow_over_ms"] == histogram.bucket_upper(histogram.bucket_index(300.0))


async def test_the_bands_hold_what_their_histogram_edges_hold(client, memory_telemetry_store, clock):
    """A 300 ms SLO's slow requests are slower than the top of 300's histogram bucket (304.437 ms): 302 ms
    is on time in the bar and in the bands. Every band is there, an empty one at 0."""
    slo = await _slo(SloType.LATENCY, 300.0)
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(at, ms=100.0, weight=10.0), _span(at, ms=302.0, weight=4.0),
        _span(at, ms=500.0, weight=3.0), _span(at, ms=5000.0, error=True, weight=1.0),
    ])
    chart = await _chart(client, slo, "now-1h")
    data = await _drill(client, slo, _pin(chart, _index(chart, floor_to(at, MINUTE))))

    assert (data["figures"]["total"], data["figures"]["errors"], data["figures"]["bad"]) == (18.0, 1.0, 4.0)
    edge = [histogram.bucket_upper(histogram.bucket_index(ms)) for ms in (300.0, 1000.0, 3000.0)]
    assert edge[0] == pytest.approx(304.437, abs=1e-3)
    assert data["rule"]["slow_over_ms"] == edge[0]
    assert data["durations"] == [
        {"label_from_ms": 300.0, "label_to_ms": 1000.0, "from_ms": edge[0], "to_ms": edge[1], "bad": 3.0},
        {"label_from_ms": 1000.0, "label_to_ms": 3000.0, "from_ms": edge[1], "to_ms": edge[2], "bad": 0.0},
        {"label_from_ms": 3000.0, "label_to_ms": None, "from_ms": edge[2], "to_ms": None, "bad": 1.0},
    ]
    assert (data["group_by"], data["operations"]) == ("duration", None)


# --- the 7-day chart's first bucket, with retention, drilled later -------------------------------


@pytest.mark.parametrize("kept", ["memory after a retention pass", "postgres keeping 7 days"])
async def test_the_7_day_charts_first_bucket_reads_as_its_bar_with_retention_and_a_later_clock(
    client, clock, _pg_storage, kept,
):
    """The 7-day chart's first bucket starts before its range does, and counts minutes from where the store
    keeps them. Drilled half an hour later, its pin plans as the chart did, so it counts the same: planned
    on the later clock, a store keeping 7 days would start counting half an hour into it. The stored traces
    are on the later clock: the list can read part of that bucket, or none of it."""
    now = clock.at
    edge = now - 7 * DAY
    if kept.startswith("memory"):
        store = MemoryTelemetryStore(now=lambda: clock.at)
    else:
        store = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7)
    telemetry_store.set_backend(store)
    slo = await _slo()
    middle = floor_to(now - 3 * DAY, HOUR)
    await store.write_spans(get_tenant_id(), [
        _span(edge - 2 * MINUTE, error=True, weight=100.0),  # older than 7 days: not counted
        _span(edge + 2 * MINUTE, error=True, weight=3.0),
        _span(edge + 2 * MINUTE, weight=7.0),
        _span(middle + 10 * MINUTE, error=True, weight=5.0),
        _span(now - MINUTE, weight=11.0),
    ])
    if isinstance(store, MemoryTelemetryStore):
        await store.apply_retention(RetentionSettings(raw_days=7, minute_rollup_days=7, hourly_rollup_days=7))
    chart = await _chart(client, slo, "now-7d")
    first = chart["buckets"][0]
    assert _time(first["start"]) < edge
    assert (first["total"], first["errors"]) == (10.0, 3.0)  # its minutes from the horizon on

    clock.at = now + 30 * MINUTE
    for i in (0, _index(chart, middle)):
        data = await _drill(client, slo, _pin(chart, i))
        _same_figures(data["figures"], chart["buckets"][i])
        _by_time_adds_up(data)
    data = await _drill(client, slo, _pin(chart, 0))
    if kept.startswith("memory"):  # its pass cut at the old horizon: the traces after it, and a margin
        assert (data["traces"]["expired"], data["traces"]["partly_expired"]) == (False, True)
    else:  # the horizon moves with the clock, past the bucket's end
        assert (data["traces"]["expired"], data["traces"]["partly_expired"]) == (True, False)
    assert (data["traces"]["kept_days"], data["traces"]["cut_by"]) == (settings.retention_raw_days, "kept")


# --- a drag, and By time ---------------------------------------------------------------------


@pytest.mark.parametrize(("page_range", "start", "buckets", "bar_seconds", "bars", "anchored"), [
    ("24h", "middle", 3, 60, 45, "epoch"),  # three 15-minute buckets: 45 one-minute bars
    ("7d", "first", 100, 21600, 17, "from"),  # over 60 buckets: 6 hours a bar, from the selection's start
    ("90d", "first", None, 2 * 86400, 46, "from"),  # the whole chart: 91 days, the last bar one day
])
async def test_a_drag_adds_up_its_bars(
    client, memory_telemetry_store, clock, page_range, start, buckets, bar_seconds, bars, anchored,
):
    since, length, step_seconds, _ = RANGES[page_range]
    slo = await _slo()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, since)
    step = timedelta(seconds=step_seconds)
    first = _index(chart, floor_to(clock.at - length / 2, step)) - 1 if start == "middle" else 0
    last = len(chart["buckets"]) - 1 if buckets is None else first + buckets - 1
    picked = chart["buckets"][first:last + 1]

    data = await _drill(client, slo, _pin(chart, first, last))

    figures = data["figures"]
    assert figures["bad"] > 0
    assert {f: figures[f] for f in ("total", "errors", "bad")} == _added_up(picked, "total", "errors", "bad")
    assert (data["by_time"]["bar_seconds"], len(data["by_time"]["bars"]), data["by_time"]["anchored"]) == (
        bar_seconds, bars, anchored,
    )
    _by_time_adds_up(data)
    assert data["in_progress"] is (last == len(chart["buckets"]) - 1)


@pytest.mark.parametrize(("page_range", "bucket", "bar_seconds", "bars"), [
    ("7d", "middle", 60, 60),  # an hour by minute
    ("30d", "middle", 900, 24),  # 6 hours by 15 minutes, read again in minutes
    ("90d", "middle", 3600, 24),  # a day by hour
    ("30d", "last", 3600, None),  # still filling: it doesn't end on the hour, so by hour
])
async def test_by_time_splits_the_selection_a_step_finer(
    client, memory_telemetry_store, clock, page_range, bucket, bar_seconds, bars,
):
    since, length, step_seconds, _ = RANGES[page_range]
    slo = await _slo()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, since)
    step = timedelta(seconds=step_seconds)
    i = _index(chart, floor_to(clock.at - length / 2, step)) if bucket == "middle" else len(chart["buckets"]) - 1

    data = await _drill(client, slo, _pin(chart, i))

    assert data["by_time"]["bar_seconds"] == bar_seconds
    assert data["by_time"]["anchored"] == "epoch"
    expected = bars or -(-(clock.at - _time(chart["buckets"][i]["start"])) // HOUR)
    assert len(data["by_time"]["bars"]) == expected
    _same_figures(data["figures"], chart["buckets"][i])
    _by_time_adds_up(data)


async def test_by_time_stays_in_hours_when_its_minutes_dont_add_up(
    client, memory_telemetry_store, clock, monkeypatch, caplog,
):
    """The second read is kept only if it counts what the chart's hours did; else By time is by hour."""
    since, length, step_seconds, _ = RANGES["30d"]
    slo = await _slo()
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, since)
    real = memory_telemetry_store.sli_series

    async def one_more(*args, **kwargs):
        found = await real(*args, **kwargs)
        return {
            key: series.model_copy(update={"buckets": [b.model_copy(update={"total": b.total + 1}) for b in series.buckets]})
            for key, series in found.items()
        }

    monkeypatch.setattr(memory_telemetry_store, "sli_series", one_more)
    i = _index(chart, floor_to(clock.at - length / 2, timedelta(seconds=step_seconds)))
    with caplog.at_level(logging.WARNING, logger="agenttel_server.platform.slo.drill"):
        data = await _drill(client, slo, _pin(chart, i))

    assert (data["by_time"]["bar_seconds"], len(data["by_time"]["bars"])) == (3600, 6)
    _same_figures(data["figures"], chart["buckets"][i])
    _by_time_adds_up(data)
    assert "By time stays in hours" in caplog.text


# --- By operation ----------------------------------------------------------------------------


async def test_by_operation_counts_each_operation_by_the_slos_rule(client, memory_telemetry_store, clock):
    """A whole service's SLO: each operation as the service counts it, so one that only calls out counts
    nothing, as it adds nothing to the bar. The rows add up to the figures."""
    slo = await _slo(operation=None)
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(at, operation="POST /payments", weight=100.0), _span(at, operation="POST /payments", error=True, weight=5.5),
        _span(at, operation="GET /cart", weight=300.0), _span(at, operation="GET /cart", error=True, weight=2.0),
        _span(at, operation="reserve-stock", kind="CLIENT", error=True, weight=4.0),
    ])
    chart = await _chart(client, slo, "now-1h")
    i = _index(chart, floor_to(at, MINUTE))
    data = await _drill(client, slo, _pin(chart, i))

    _same_figures(data["figures"], chart["buckets"][i])
    assert data["group_by"] == "operation"
    assert data["operations"] == {
        "rows": [
            {"operation": "POST /payments", "total": 105.5, "bad": 5.5, "sli": pytest.approx(0.947867, abs=1e-6)},
            {"operation": "GET /cart", "total": 302.0, "bad": 2.0, "sli": pytest.approx(0.993377, abs=1e-6)},
            {"operation": "reserve-stock", "total": 0.0, "bad": 0.0, "sli": None},
        ],
        "others": None,
    }
    figures = data["figures"]
    assert (figures["total"], figures["bad"]) == (407.5, 7.5)


async def test_by_operation_names_50_and_adds_up_the_rest(client, memory_telemetry_store, clock):
    slo = await _slo(operation=None)
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        span
        for n in range(55)
        for span in (_span(at, operation=f"op-{n:02d}", weight=10.0), _span(at, operation=f"op-{n:02d}", error=True, weight=n + 0.5))
    ])
    chart = await _chart(client, slo, "now-1h")
    data = await _drill(client, slo, _pin(chart, _index(chart, floor_to(at, MINUTE))))

    rows, others = data["operations"]["rows"], data["operations"]["others"]
    assert [row["operation"] for row in rows] == [f"op-{n:02d}" for n in range(54, 4, -1)]  # by bad
    assert others["operations"] == 5
    assert (others["total"], others["bad"]) == (50.0 + 12.5, 12.5)  # op-00 to op-04
    figures = data["figures"]
    assert figures["total"] == pytest.approx(sum(row["total"] for row in rows) + others["total"])
    assert figures["bad"] == pytest.approx(sum(row["bad"] for row in rows) + others["bad"])


# --- nothing to break down, and an SLO that can't be measured ---------------------------------


async def test_nothing_bad_has_nothing_to_group_and_no_requests_no_ratios(client, memory_telemetry_store, clock):
    slo = await _slo(operation=None)
    at = clock.at - 10 * MINUTE
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(at, weight=50.0)])
    chart = await _chart(client, slo, "now-1h")

    quiet = await _drill(client, slo, _pin(chart, _index(chart, floor_to(at, MINUTE))))
    assert (quiet["figures"]["total"], quiet["figures"]["bad"], quiet["figures"]["sli"]) == (50.0, 0.0, 1.0)
    assert quiet["operations"] == {"rows": [], "others": None}

    empty = await _drill(client, slo, _pin(chart, _index(chart, floor_to(at, MINUTE)) - 1))
    assert empty["figures"] == {"total": 0.0, "errors": 0.0, "bad": 0.0, "sli": None, "burn_rate": None, "p99_ms": None}
    assert empty["operations"] == {"rows": [], "others": None}


async def test_an_slo_that_cant_be_measured_reads_as_its_chart(client, memory_telemetry_store, clock):
    """A latency SLO saved on a whole service counts nothing bad, as its chart does: no bands, no edge."""
    slo = await _slo(SloType.LATENCY, 300.0, operation=None)
    await _traffic(memory_telemetry_store, clock.at)
    chart = await _chart(client, slo, "now-1h")
    i = len(chart["buckets"]) - 1

    data = await _drill(client, slo, _pin(chart, i))

    _same_figures(data["figures"], chart["buckets"][i])
    assert data["figures"]["total"] > 0
    assert (data["figures"]["bad"], data["figures"]["sli"], data["figures"]["p99_ms"]) == (0.0, None, None)
    assert (data["group_by"], data["durations"], data["rule"]["slow_over_ms"]) == ("duration", [], None)


# --- what the panel's other sections need to know --------------------------------------------


async def test_activity_from_says_where_the_audit_log_starts(
    client, memory_telemetry_store, clock, monkeypatch, isolated_test_tenant,
):
    """Null while the audit log reaches back to from; else where it starts, the install's or a plugin's
    limit for the tenant, on the request's own clock."""
    slo = await _slo()
    chart = await _chart(client, slo, "now-90d")
    oldest, newest = _pin(chart, 0), _pin(chart, len(chart["buckets"]) - 1)

    assert (await _drill(client, slo, oldest))["activity_from"] is None  # 365 days kept

    monkeypatch.setattr(settings, "retention_audit_days", 30)
    assert _time((await _drill(client, slo, oldest))["activity_from"]) == clock.at - 30 * DAY
    assert (await _drill(client, slo, newest))["activity_from"] is None

    async def ten_days(tenant_id: str, limits: ControlPlaneRetention) -> ControlPlaneRetention:
        return limits.model_copy(update={"audit_entries_days": 10}) if tenant_id == isolated_test_tenant else limits

    monkeypatch.setattr(retention_policy, "_tenant_retention", ten_days)
    assert _time((await _drill(client, slo, oldest))["activity_from"]) == clock.at - 10 * DAY


async def test_the_answer_is_in_the_envelope(client, memory_telemetry_store, clock):
    slo = await _slo()
    chart = await _chart(client, slo, "now-1h")
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=_pin(chart, 0))

    body = resp.json()
    assert set(body) == {"data", "error", "meta"}
    assert "timestamp" in body["meta"]
    assert set(body["data"]) == {
        "slo_id", "from", "to", "as_of", "in_progress", "settling", "figures", "rule", "by_time", "group_by",
        "operations", "durations", "traces", "activity_from", "slo_updated_at",
    }
    assert set(body["data"]["traces"]) == {
        "kept_days", "reach_days", "held_from", "expired", "partly_expired", "cut_by",
    }


# --- refusals ----------------------------------------------------------------------------------


async def test_an_slo_that_isnt_there_is_a_404(client, memory_telemetry_store, clock, isolated_test_tenant):
    slo = await _slo()
    pin = _pin(await _chart(client, slo, "now-1h"), 0)

    assert (await client.get("/api/slos/nope/breakdown", params=pin)).status_code == 404

    set_tenant_id(f"other_{uuid.uuid4().hex[:8]}")
    theirs = await _slo()
    set_tenant_id(isolated_test_tenant)
    resp = await client.get(f"/api/slos/{theirs.id}/breakdown", params=pin)
    assert resp.status_code == 404
    assert "removed_at" not in resp.json()

    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.status_code == 404
    assert resp.json()["detail"] == f"SLO {slo.name} was removed"
    assert resp.json()["removed_at"]


async def test_a_pin_no_chart_sent_or_an_old_one_is_a_422(client, memory_telemetry_store, clock):
    slo = await _slo()
    chart = await _chart(client, slo, "now-24h")
    pin = _pin(chart, 3)

    off_grid = {**pin, "from": _iso(_time(pin["from"]) + 30 * SECOND)}  # no chart's from: it's on the minute
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=off_grid)
    assert resp.status_code == 422
    assert resp.json() == {"detail": "from must be the start of one of the chart's buckets"}

    clock.at += HOUR + MINUTE
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.status_code == 422
    assert "out of date" in resp.json()["detail"]

    assert (await client.get(f"/api/slos/{slo.id}/breakdown", params={**pin, "step": None})).status_code == 422


async def test_a_store_that_cant_answer_or_wont_is_a_503_or_a_422_in_the_envelope(
    client, memory_telemetry_store, clock, monkeypatch,
):
    slo = await _slo()
    pin = _pin(await _chart(client, slo, "now-1h"), 0)

    memory_telemetry_store.available = False
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.status_code == 503
    assert resp.json()["data"] is None and resp.json()["error"]
    memory_telemetry_store.available = True

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("over the reader's limit")

    monkeypatch.setattr(memory_telemetry_store, "sli_breakdown", too_costly)
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.status_code == 422
    assert resp.json()["data"] is None and resp.json()["error"]


# --- who can read it -----------------------------------------------------------------------------


async def _api_key(role: Role, tenant_id: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant_id,
    ))
    _, raw_key = await auth_storage.create_api_key(user.id, APIKeyCreate(name="drill", role=role))
    return {"X-API-Key": raw_key}


@pytest.mark.parametrize("caller", ["viewer", "viewer's API key", "read-only demo visitor", "another tenant's viewer"])
async def test_whoever_reads_the_chart_reads_its_breakdown(
    client, memory_telemetry_store, as_role, isolated_test_tenant, monkeypatch, caller,
):
    """Any signed-in role, an API key, and on a read-only demo a visitor without credentials, as on /series;
    a viewer of another tenant finds neither."""
    slo = await _slo()
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(datetime.now(timezone.utc) - 10 * SECOND, error=True)])
    if caller == "viewer":
        headers = await as_role(Role.VIEWER)
    elif caller == "viewer's API key":
        await as_role(Role.VIEWER)  # auth on
        headers = await _api_key(Role.VIEWER, isolated_test_tenant)
    elif caller == "read-only demo visitor":
        await as_role(Role.VIEWER)
        monkeypatch.setattr(settings, "read_only_demo", True)
        monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the demo shows this test's tenant
        headers = {}
    else:
        await as_role(Role.VIEWER)
        other = f"other_{uuid.uuid4().hex[:8]}"
        name = f"u{uuid.uuid4().hex[:10]}"
        user = await auth_storage.create_user(UserCreate(
            username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=other,
        ))
        token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, other)
        headers = {"Authorization": f"Bearer {token}"}

    series = await client.get(f"/api/slos/{slo.id}/series", headers=headers)
    if caller == "another tenant's viewer":
        assert series.status_code == 404
        assert (await client.get(f"/api/slos/{slo.id}/breakdown", headers=headers, params={
            "from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:01:00Z", "step": 60, "resolution": 60,
            "as_of": _iso(datetime.now(timezone.utc)),
        })).status_code == 404
        return
    assert series.status_code == 200, series.text
    chart = series.json()["data"]
    i = len(chart["buckets"]) - 1
    data = await _drill(client, slo, _pin(chart, i), headers)
    _same_figures(data["figures"], chart["buckets"][i])
