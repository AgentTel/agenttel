"""GET /api/slos/{id}/bad-requests: the stored requests behind a selection of an SLO chart's bars.

    GET /series ──────────▶ the pin, as the panel takes it (test_slo_drill.py)
    GET /breakdown ───────▶ figures.bad: the panel's "of N"
    GET /bad-requests ────▶ matched == figures.bad; the stored spans by the bars' own rule, newest or
                            slowest first; stored, By status and limited_by say how much of it they cover

Everything held means the count weighs the bars' bad, and By status's rows add up to it. Each reason the
stored spans can't cover it is a case here: sampled, expired, partly expired, uncounted, capped, not kept.
The server's clock is held still, as in test_slo_drill.py.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.auth import dependencies
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import RetentionSettings, SpanRecord
from agenttel_server.platform import drill
from agenttel_server.platform import time_range as time_range_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.drill import link_to
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, ceil_to, floor_to
from tests.test_slo_drill import (
    OPERATION,
    SERVICE,
    Clock,
    _api_key,
    _by_time_adds_up,
    _chart,
    _drill,
    _index,
    _iso,
    _pin,
    _same_figures,
    _time,
)

SECOND = timedelta(seconds=1)
QUARTER = 15 * MINUTE  # the 24-hour chart's step
VERSION = "2.3.1"


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (time_range_module, slos_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


def _request(
    at: datetime, *, operation: str = OPERATION, ms: float = 80.0, error: bool = False, weight: float = 1.0,
    kind: str = "SERVER", http: int | None = None, grpc: int | None = None, message: str = "",
    exception: dict[str, str] | None = None,
) -> SpanRecord:
    attributes: dict = {}
    if http is not None:
        attributes["http.response.status_code"] = http
    if grpc is not None:
        attributes["rpc.grpc.status_code"] = grpc
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=SERVICE, operation_name=operation,
        span_kind=kind, start_time=at - timedelta(milliseconds=ms), end_time=at, duration_ms=ms,
        status_code=2 if error else 1, status_message=message, is_error=error, sample_weight=weight,
        attributes=attributes, resource_attributes={"service.version": VERSION},
        events=[{"name": "exception", "time": _iso(at), "attributes": exception}] if exception else [],
    )


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.995, operation: str | None = OPERATION,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} {slo_type.value}", service_name=SERVICE, operation_name=operation,
        slo_type=slo_type, target=target,
    )
    await storage.save_slo(slo)
    return slo


def _quarter(clock: Clock, back: int = 4) -> datetime:
    """The start of the 24-hour chart's bucket ``back`` before the one still filling: closed and settled."""
    return floor_to(clock.at, QUARTER) - back * QUARTER


async def _pinned(client, slo: SloDefinition, start: datetime, since: str = "now-24h") -> dict:
    chart = await _chart(client, slo, since)
    return _pin(chart, _index(chart, start))


async def _figures(client, slo: SloDefinition, pin: dict) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["figures"]


async def _requests(client, slo: SloDefinition, pin: dict, headers: dict | None = None, **params) -> tuple[dict, dict]:
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, **params}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"], body["meta"]


def _newest(spans: list[SpanRecord], n: int) -> list[str]:
    return [s.span_id for s in sorted(spans, key=lambda s: (s.end_time, s.trace_id), reverse=True)[:n]]


def _ids(data: dict) -> list[str]:
    return [row["span_id"] for row in data["spans"]]


def _by_status_adds_up(data: dict, bad: float) -> None:
    """By status's rows and what it can't attribute add up to the bars' bad count."""
    groups = data["groups"]
    rest = groups["unattributed"]["weight"] if groups["unattributed"] else 0.0
    assert sum(row["weight"] for row in groups["rows"]) + rest == pytest.approx(bad)


async def _errors_each_minute(store, start: datetime, *, per_minute: int = 2, weight: float = 1.0) -> list[SpanRecord]:
    """``per_minute`` failed requests in every minute of the 15-minute bucket at ``start``, with a fast one."""
    errors = [
        _request(start + m * MINUTE + (10 + n) * SECOND, error=True, weight=weight, http=502)
        for m in range(15) for n in range(per_minute)
    ]
    await store.write_spans(get_tenant_id(), [*errors, *(_request(start + m * MINUTE) for m in range(15))])
    return errors


# --- everything held -------------------------------------------------------------------------------


async def test_every_request_the_bar_counts_is_listed_newest_first_and_by_status(client, memory_telemetry_store, clock):
    """An operation's availability SLO, nothing sampled or expired: the count weighs the bar's bad, By status's
    rows add up to it, and the list holds every failed request the bar counts, newest first. A call out, an
    error of another operation and a span weighing nothing aren't in the bar, so they aren't listed."""
    slo = await _slo()
    start = _quarter(clock)
    errors = [
        _request(start + m * MINUTE + 20 * SECOND, error=True, ms=300.0, http=504 if m % 3 == 2 else 502)
        for m in range(14)
    ]
    newest = _request(
        start + 14 * MINUTE + 20 * SECOND, error=True, ms=1211.4, http=504,
        exception={"exception.type": "TimeoutError", "exception.message": "payment-gateway: upstream timed out"},
    )
    errors += [
        newest,
        _request(start + 7 * MINUTE + 30 * SECOND, error=True, grpc=14, message="unavailable"),
        _request(start + 8 * MINUTE + 30 * SECOND, error=True, message="x" * 200),
        _request(start + 9 * MINUTE + 30 * SECOND, error=True, exception={"exception.type": "ConnectionResetError"}),
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *errors,
        *(_request(start + m * MINUTE + 10 * SECOND) for m in range(15)),
        _request(start + 5 * MINUTE, error=True, kind="CLIENT", http=503),  # a call out: not what it served
        _request(start + 5 * MINUTE, error=True, operation="GET /cart", http=500),
        _request(start + 6 * MINUTE, error=True, weight=0.0, http=500),  # stands for no request
    ])
    pin = await _pinned(client, slo, start)
    figures = await _figures(client, slo, pin)

    data, meta = await _requests(client, slo, pin, group="status")

    assert figures["bad"] == 18.0
    assert (data["from"], _time(data["to"]), data["as_of"]) == (pin["from"], _time(pin["to"]), pin["as_of"])
    assert (data["order"], data["matched"]) == ("newest", figures["bad"])
    assert data["stored"] == {"spans": 18, "weight": 18.0, "capped": False}
    assert data["limited_by"] == []
    assert data["groups"] == {
        "by": "status",
        "rows": [
            {"scheme": "http", "code": 502, "spans": 10, "weight": 10.0},
            {"scheme": "http", "code": 504, "spans": 5, "weight": 5.0},
            {"scheme": None, "code": None, "spans": 2, "weight": 2.0},
            {"scheme": "grpc", "code": 14, "spans": 1, "weight": 1.0},
        ],
        "unattributed": None,
    }
    _by_status_adds_up(data, figures["bad"])
    assert _ids(data) == _newest(errors, 20)
    assert (meta["limit"], meta["has_more"]) == (20, False)
    assert "timestamp" in meta

    row = data["spans"][0]
    assert {k: v for k, v in row.items() if not k.endswith("_time")} == {
        "trace_id": newest.trace_id, "span_id": newest.span_id, "operation": OPERATION, "span_kind": "SERVER",
        "duration_ms": 1211.4, "status": "error", "scheme": "http", "code": 504,
        "error": "payment-gateway: upstream timed out", "version": VERSION, "weight": 1.0,
    }
    assert (_time(row["start_time"]), _time(row["end_time"])) == (newest.start_time, newest.end_time)
    by_id = {r["span_id"]: r for r in data["spans"]}
    grpc, long, reset = (by_id[span.span_id] for span in errors[-3:])
    assert (grpc["scheme"], grpc["code"], grpc["error"]) == ("grpc", 14, "unavailable")
    assert long["error"] == "x" * 138 + "…" and len(long["error"]) < 140
    assert reset["error"] == "ConnectionResetError"
    assert by_id[errors[0].span_id]["error"] is None

    assert data["traces"] == {  # a store deleting nothing: kept_days null, and a list reaches 7 days back
        "kept_days": None, "reach_days": 7, "held_from": data["traces"]["held_from"], "expired": False,
        "partly_expired": False, "cut_by": None,
    }
    assert data["traces_link"] == {
        "service": SERVICE, "operation": OPERATION, "entry": "served", "tab": "errors", "min_duration": None,
        "from": pin["from"], "to": data["traces_link"]["to"],
    }
    assert _time(data["traces_link"]["to"]) == _time(pin["to"])


async def test_a_row_names_the_status_by_status_counts_it_under(client, memory_telemetry_store, clock):
    """A request that answered HTTP 503 and carries gRPC 14 (a gateway in front of a gRPC backend) is counted
    under gRPC 14 in By status, and its row says gRPC 14 too, not 503: each row's scheme and code are a By status
    row's, and the rows add up to By status's counts. HTTP alone, gRPC alone and no code at all are as they are."""
    slo = await _slo()
    start = _quarter(clock)
    both = [_request(start + m * MINUTE + 20 * SECOND, error=True, http=503, grpc=14) for m in range(6)]
    others = [
        _request(start + 7 * MINUTE + 20 * SECOND, error=True, http=503),
        _request(start + 8 * MINUTE + 20 * SECOND, error=True, grpc=4),
        _request(start + 9 * MINUTE + 20 * SECOND, error=True),
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*both, *others, _request(start + 10 * MINUTE)])
    pin = await _pinned(client, slo, start)

    data, _ = await _requests(client, slo, pin, group="status")

    assert data["groups"]["rows"] == [
        {"scheme": "grpc", "code": 14, "spans": 6, "weight": 6.0},
        {"scheme": "http", "code": 503, "spans": 1, "weight": 1.0},
        {"scheme": "grpc", "code": 4, "spans": 1, "weight": 1.0},
        {"scheme": None, "code": None, "spans": 1, "weight": 1.0},
    ]
    by_id = {row["span_id"]: (row["scheme"], row["code"]) for row in data["spans"]}
    assert {by_id[span.span_id] for span in both} == {("grpc", 14)}
    assert [by_id[span.span_id] for span in others] == [("http", 503), ("grpc", 4), (None, None)]
    rows = Counter(by_id.values())
    assert {(g["scheme"], g["code"]): g["spans"] for g in data["groups"]["rows"]} == rows


async def test_without_group_there_is_no_by_status(client, memory_telemetry_store, clock):
    slo = await _slo()
    start = _quarter(clock)
    await _errors_each_minute(memory_telemetry_store, start)
    data, _ = await _requests(client, slo, await _pinned(client, slo, start))
    assert data["groups"] is None
    assert data["stored"] == {"spans": 30, "weight": 30.0, "capped": False}


async def test_nothing_bad_reads_no_stored_spans(client, memory_telemetry_store, clock, monkeypatch):
    """No failed request in the bar, or an SLO that can't be measured: nothing to list or cover, and no
    read of the stored spans."""
    start = _quarter(clock)
    await memory_telemetry_store.write_spans(get_tenant_id(), [_request(start + m * MINUTE, ms=900.0) for m in range(15)])

    async def unread(*args, **kwargs):
        raise AssertionError("no stored span is read when nothing is bad")

    monkeypatch.setattr(memory_telemetry_store, "count_spans", unread)
    monkeypatch.setattr(memory_telemetry_store, "find_spans", unread)
    for slo in (await _slo(), await _slo(SloType.LATENCY, 300.0, operation=None)):
        data, meta = await _requests(client, slo, await _pinned(client, slo, start), group="status")
        assert (data["matched"], data["spans"], data["limited_by"]) == (0.0, [], [])
        assert data["stored"] == {"spans": 0, "weight": 0.0, "capped": False}
        assert data["groups"] == {"by": "status", "rows": [], "unattributed": None}
        assert meta["has_more"] is False


# --- slowest first, and the histogram's edge ----------------------------------------------------------


@pytest.mark.parametrize(("weight", "reasons"), [(1.0, []), (3.0, ["sampled"])])
async def test_a_latency_slos_slow_requests_come_slowest_first(client, memory_telemetry_store, clock, weight, reasons):
    """Slow is over the top of the threshold's histogram bucket, as the bar counts it: 302 ms isn't listed at
    300 ms. The 20 slowest are the list, however their weights guide the read. Open in Traces goes to the slow
    tab at the SLO's own threshold, the number its user set, not that edge."""
    slo = await _slo(SloType.LATENCY, 300.0)
    start = _quarter(clock)
    slow = [
        _request(start + (i % 15) * MINUTE + (i // 15) * SECOND, ms=320.0 + 97.5 * i, weight=weight, error=i % 7 == 0)
        for i in range(40)
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *slow, *(_request(start + m * MINUTE + 30 * SECOND, ms=302.0) for m in range(15)),
        *(_request(start + m * MINUTE + 40 * SECOND, ms=40.0) for m in range(15)),
    ])
    pin = await _pinned(client, slo, start)
    figures = await _figures(client, slo, pin)

    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
    data, meta = resp.json()["data"], resp.json()["meta"]

    assert figures["bad"] == 40 * weight == data["matched"]
    assert data["order"] == "slowest"
    assert data["stored"] == {"spans": 40, "weight": 40 * weight, "capped": False}
    assert data["limited_by"] == reasons
    assert _ids(data) == [s.span_id for s in sorted(slow, key=lambda s: s.duration_ms, reverse=True)[:20]]
    assert meta["has_more"] is True
    assert data["traces_link"]["tab"] == "slow"
    assert data["traces_link"]["min_duration"] == 300.0


async def test_failed_requests_can_come_slowest_first(client, memory_telemetry_store, clock):
    """An availability SLO's list by duration: the chart's histogram holds every request, the fast and the
    failed, so a read guided by it can come up short; the list is still the slowest failures."""
    slo = await _slo()
    start = _quarter(clock)
    failed = [_request(start + (i % 15) * MINUTE + 5 * SECOND, ms=100.0 + 10 * i, error=True) for i in range(30)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *failed, *(_request(start + m * MINUTE + 50 * SECOND, ms=9000.0 + m) for m in range(15)),
    ])
    data, _ = await _requests(client, slo, await _pinned(client, slo, start), order="slowest")

    assert data["order"] == "slowest"
    assert _ids(data) == [s.span_id for s in sorted(failed, key=lambda s: s.duration_ms, reverse=True)[:20]]


# --- where the first read looks --------------------------------------------------------------------


def _finds(store, monkeypatch) -> list:
    """The queries the list's reads of stored spans ask, in order."""
    real, asked = store.find_spans, []

    async def recorded(tenant_id, query, **kwargs):
        asked.append(query)
        return await real(tenant_id, query, **kwargs)

    monkeypatch.setattr(store, "find_spans", recorded)
    return asked


async def test_a_whole_services_newest_list_reads_from_the_minute_its_limit_needs(
    client, memory_telemetry_store, clock, monkeypatch,
):
    """A whole service's spans can't be read in time order across its operations, so the newest list's
    first read reads from the minute the rollups say, not the hour: a failure every 5 minutes over the
    30-day chart's 6-hour bucket, whose cells are hours. The newest 20 are the last hour's 12 and 8 of the
    hour before, from its 20th minute on."""
    slo = await _slo(operation=None)
    start = floor_to(clock.at - 2 * DAY, 6 * HOUR)
    errors = [
        _request(start + i * 5 * MINUTE + 30 * SECOND, operation=("POST /payments", "GET /cart")[i % 2], error=True)
        for i in range(72)
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), errors)
    chart = await _chart(client, slo, "now-30d")
    pin = _pin(chart, _index(chart, start))
    finds = _finds(memory_telemetry_store, monkeypatch)

    data, _ = await _requests(client, slo, pin)

    assert _ids(data) == _newest(errors, 20)
    assert [query.start for query in finds] == [start + 4 * HOUR + 20 * MINUTE]


async def test_a_slowest_list_past_7_days_reads_above_what_its_held_days_need(
    client, memory_telemetry_store, clock, monkeypatch,
):
    """Ten days of the 30-day chart on a latency SLO: the slowest requests are 9 days back, outside the 7 the
    list reads. Its first read reads above the histogram bucket the 7 days' own slow requests need, and
    finds the 20 slowest of them at once, where one above the 9-day-old ones' found none."""
    slo = await _slo(SloType.LATENCY, 300.0)
    chart = await _chart(client, slo, "now-30d")
    last = len(chart["buckets"]) - 2  # closed
    pin = _pin(chart, last - 39, last)  # 40 six-hour buckets: 10 days
    end = _time(pin["to"])
    old = [_request(end - 9 * DAY + i * MINUTE, ms=5000.0) for i in range(30)]
    held = [_request(end - 2 * DAY + i * MINUTE, ms=400.0 + 20 * i) for i in range(25)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *old, *held, *(_request(end - 2 * DAY + i * MINUTE + SECOND, ms=50.0) for i in range(25)),
    ])
    finds = _finds(memory_telemetry_store, monkeypatch)

    data, _ = await _requests(client, slo, pin)

    assert (data["matched"], data["limited_by"]) == (55.0, ["expired_before"])
    assert _ids(data) == [s.span_id for s in sorted(held, key=lambda s: s.duration_ms, reverse=True)[:20]]
    assert len(finds) == 1


async def _live_hours(client, store, clock, slo: SloDefinition, held: list[SpanRecord], after: list[SpanRecord]) -> dict:
    """The 30-day chart's last three 6-hour buckets, the last still filling, whose cells are hours: ``held``
    stored before the chart, ``after`` (ending after as_of, in its hour) by the click, 15 minutes on."""
    as_of = clock.at
    await store.write_spans(get_tenant_id(), held)
    chart = await _chart(client, slo, "now-30d")
    last = len(chart["buckets"]) - 1
    pin = _pin(chart, last - 2, last)
    assert _time(pin["to"]) == as_of and all(as_of <= s.end_time < floor_to(as_of, HOUR) + HOUR for s in after)
    await store.write_spans(get_tenant_id(), after)
    clock.at = as_of + 15 * MINUTE
    return pin


@pytest.mark.parametrize(("operation", "first"), [(OPERATION, 0 * MINUTE), (None, 40 * MINUTE)],
                         ids=["an operation's SLO", "a whole service's, to the minute"])
async def test_a_live_buckets_newest_list_reads_once_though_its_hour_holds_more_after_the_chart(
    client, memory_telemetry_store, clock, monkeypatch, operation, first,
):
    """The live hour holds 5 failures before as_of and 20 after it: its cell alone reaches the page's 20, but
    the list stops at as_of. Only cells whose every span the list's window holds guide it, so the first read
    starts in the hour where the 4 before the live one reach 20 (a whole service's at the minute they do), and
    finds the newest 20 at once."""
    slo = await _slo(operation=operation)
    hour = floor_to(clock.at, HOUR)
    before = [_request(hour + (i + 1) * MINUTE, error=True, http=502) for i in range(5)]
    older = [_request(hour - h * HOUR + 10 * MINUTE * i, error=True, http=502) for h in range(1, 17) for i in range(6)]
    after = [_request(clock.at + (10 + 30 * i) * SECOND, error=True, http=503) for i in range(20)]
    pin = await _live_hours(client, memory_telemetry_store, clock, slo, [*before, *older], after)
    finds = _finds(memory_telemetry_store, monkeypatch)

    data, _ = await _requests(client, slo, pin)

    assert _ids(data) == _newest([*before, *older], 20)
    assert [query.start for query in finds] == [hour - 4 * HOUR + first]


async def test_a_live_buckets_slowest_list_reads_once_though_its_hour_holds_slower_after_the_chart(
    client, memory_telemetry_store, clock, monkeypatch,
):
    """A latency SLO: the 20 slowest requests of the live hour end after as_of. The first read reads above the
    histogram bucket the hours the window wholly holds need, so it finds the slowest 20 the list holds at once,
    where one above the late ones' found none."""
    slo = await _slo(SloType.LATENCY, 300.0)
    hour = floor_to(clock.at, HOUR)
    before = [_request(hour + (i + 1) * MINUTE, ms=900.0 + i) for i in range(5)]
    older = [_request(hour - h * HOUR + 10 * MINUTE * i, ms=400.0 + 10 * (6 * h + i)) for h in range(1, 5) for i in range(6)]
    after = [_request(clock.at + (10 + 30 * i) * SECOND, ms=5000.0) for i in range(20)]
    pin = await _live_hours(client, memory_telemetry_store, clock, slo, [*before, *older], after)
    finds = _finds(memory_telemetry_store, monkeypatch)

    data, _ = await _requests(client, slo, pin)

    assert data["order"] == "slowest"
    assert _ids(data) == [s.span_id for s in sorted([*before, *older], key=lambda s: s.duration_ms, reverse=True)[:20]]
    assert len(finds) == 1


# --- what the stored spans can't cover --------------------------------------------------------------


async def test_sampled_spans_weigh_the_bar_and_the_newest_are_still_listed(client, memory_telemetry_store, clock):
    """Each kept span stands for 2.5 requests: the count still weighs the bar's bad, and says sampled. The
    rollup's newest 20 requests are in the last 4 minutes, but only 8 spans: the list reads the whole bucket
    again and holds the newest 20 spans."""
    slo = await _slo()
    start = _quarter(clock)
    errors = await _errors_each_minute(memory_telemetry_store, start, weight=2.5)
    pin = await _pinned(client, slo, start)
    figures = await _figures(client, slo, pin)

    data, meta = await _requests(client, slo, pin, group="status")

    assert figures["bad"] == 75.0 == data["matched"]
    assert data["stored"] == {"spans": 30, "weight": 75.0, "capped": False}
    assert data["limited_by"] == ["sampled"]
    assert data["groups"]["unattributed"] == {"weight": 0.0, "reason": "sampled"}
    _by_status_adds_up(data, figures["bad"])
    assert _ids(data) == _newest(errors, 20)
    assert {row["weight"] for row in data["spans"]} == {2.5}
    assert meta["has_more"] is True


@pytest.mark.parametrize("kept", ["memory after a retention pass", "postgres keeping 7 days"])
async def test_a_bucket_the_traces_horizon_cuts_through_lists_what_is_kept(client, clock, _pg_storage, kept):
    """The 7-day chart's first bucket, drilled later: on the request's clock the stored traces start inside
    what the bar counted. The list holds what's kept, and By status puts the rest under expired_before."""
    now = clock.at
    edge = now - 7 * DAY
    if kept.startswith("memory"):
        store, later = MemoryTelemetryStore(now=lambda: clock.at), 30 * MINUTE  # its pass cut at the old horizon
    else:
        store, later = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7), 10 * MINUTE
    telemetry_store.set_backend(store)
    slo = await _slo()
    gone = [_request(edge + 2 * MINUTE + i * SECOND, error=True, http=502) for i in range(3)]
    held = [_request(edge + 20 * MINUTE + i * SECOND, error=True, http=503) for i in range(5)]
    await store.write_spans(get_tenant_id(), [*gone, *held, _request(edge + 3 * MINUTE)])
    if isinstance(store, MemoryTelemetryStore):
        await store.apply_retention(RetentionSettings(raw_days=7, minute_rollup_days=7, hourly_rollup_days=7))
    chart = await _chart(client, slo, "now-7d")
    pin = _pin(chart, 0)
    assert chart["buckets"][0]["bad"] == 8.0

    clock.at = now + later
    data, _ = await _requests(client, slo, pin, group="status")

    assert data["traces"]["partly_expired"] is True and data["traces"]["expired"] is False
    assert (data["traces"]["kept_days"], data["traces"]["cut_by"]) == (settings.retention_raw_days, "kept")
    assert data["matched"] == 8.0
    assert data["stored"] == {"spans": 5, "weight": 5.0, "capped": False}
    assert data["limited_by"] == ["expired_before"]
    assert sorted(_ids(data)) == sorted(s.span_id for s in held)
    assert data["groups"]["rows"] == [{"scheme": "http", "code": 503, "spans": 5, "weight": 5.0}]
    assert data["groups"]["unattributed"] == {"weight": 3.0, "reason": "expired_before"}
    _by_status_adds_up(data, 8.0)


async def test_a_list_over_an_hourly_bar_the_horizon_cuts_through_weighs_what_the_bar_counted(
    client, clock, _pg_storage,
):
    """Postgres keeping 7 days: the 30-day chart's 6-hour bar the 7-day horizon cuts through counts whole
    hours from the first the store holds as of the chart. The list starts there too, not at the horizon's
    next minute, so the 40 minutes of failures before that hour, which the bar left out, aren't listed, and
    nothing the bar counted is expired. The chart is read 80 minutes into a 6-hour bucket."""
    now = clock.at = floor_to(clock.at, 6 * HOUR) - 6 * HOUR + 80 * MINUTE + 15 * SECOND
    bucket_start = floor_to(now - 7 * DAY, 6 * HOUR)
    store = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7)
    telemetry_store.set_backend(store)
    slo = await _slo()
    left_out = [_request(now - 7 * DAY + 20 * MINUTE + i * SECOND, error=True, http=500) for i in range(3)]
    counted = [_request(bucket_start + 150 * MINUTE + i * SECOND, error=True, http=502) for i in range(5)]
    await store.write_spans(get_tenant_id(), [*left_out, *counted, _request(bucket_start + 4 * HOUR)])
    chart = await _chart(client, slo, "now-30d")
    pin = _pin(chart, _index(chart, bucket_start))
    assert (chart["resolution_seconds"], chart["buckets"][_index(chart, bucket_start)]["bad"]) == (3600, 5.0)

    clock.at = now + 2 * MINUTE
    data, _ = await _requests(client, slo, pin, group="status")

    assert data["matched"] == 5.0
    assert data["stored"] == {"spans": 5, "weight": 5.0, "capped": False}
    assert (data["traces"]["expired"], data["traces"]["partly_expired"]) == (False, False)
    assert _time(data["traces"]["held_from"]) == bucket_start + 2 * HOUR
    assert data["limited_by"] == []
    assert sorted(_ids(data)) == sorted(s.span_id for s in counted)
    assert data["groups"] == {
        "by": "status", "rows": [{"scheme": "http", "code": 502, "spans": 5, "weight": 5.0}], "unattributed": None,
    }


def _opened(link: dict) -> dict:
    """The Traces tab's query Open in Traces builds from a list's traces_link."""
    params = {"service_name": link["service"], "from": link["from"], "to": link["to"], "limit": 100}
    for name, value in (("operation", link["operation"]), ("entry", link["entry"]), ("min_duration_ms", link["min_duration"])):
        if value is not None:
            params[name] = value
    return params


async def _open_in_traces(client, data: dict) -> list[str]:
    link = data["traces_link"]
    resp = await client.get(f"/api/traces/{link['tab']}", params=_opened(link))
    assert resp.status_code == 200, resp.text
    return sorted(row["span_id"] for row in resp.json()["data"])


async def test_open_in_traces_over_a_drag_past_7_days_opens_the_days_the_list_reads(client, memory_telemetry_store, clock):
    """Ten days of the 30-day chart: the list reads the last 7 (expired_before), and Open in Traces starts
    where it does, so the Traces tab takes the link (from the selection's start it was a 422, "at most 7
    days") and holds the list's population."""
    slo = await _slo()
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(clock.at - k * 6 * HOUR - 2 * HOUR, error=True, http=502) for k in range(60)
    ])
    chart = await _chart(client, slo, "now-30d")
    last = len(chart["buckets"]) - 2  # closed
    pin = _pin(chart, last - 39, last)  # 40 six-hour buckets: 10 days

    data, _ = await _requests(client, slo, pin)

    link = data["traces_link"]
    assert data["limited_by"] == ["expired_before"]
    # Nothing deletes spans here: the 7 days one list reaches back start it, not retention.
    assert (data["traces"]["kept_days"], data["traces"]["reach_days"], data["traces"]["cut_by"]) == (None, 7, "reach")
    assert (_time(link["from"]), _time(link["to"])) == (_time(data["traces"]["held_from"]), _time(pin["to"]))
    assert _time(link["to"]) - _time(link["from"]) == 7 * DAY
    opened = await _open_in_traces(client, data)
    assert len(opened) == data["stored"]["spans"] == 28
    assert set(_ids(data)) < set(opened)


@pytest.mark.parametrize(("cut", "kept_days"), [("kept", 7), ("reach", 30)])
async def test_open_in_traces_starts_where_the_list_does_whichever_limit_cut_it(
    client, memory_telemetry_store, clock, monkeypatch, cut, kept_days,
):
    """Ten days of the 30-day chart, whose bars count every request (rollups kept longer than raw spans, as on
    ClickHouse). A store keeping raw spans 7 days starts the list at its horizon ("Traces are kept for 7 days, so
    this list starts at …"); one keeping 30 days starts it at the 7 days one list reaches back from the
    selection's end ("A list covers at most the last 7 days of a range, so this one starts at …"). Either way
    Open in Traces starts where the list does, at the time that line names, so the Traces tab holds the
    requests the list chooses from and none from before it."""

    async def horizon(*, now: datetime | None = None) -> datetime:
        return (now or clock.at) - kept_days * DAY

    monkeypatch.setattr(settings, "retention_raw_days", kept_days)
    monkeypatch.setattr(memory_telemetry_store, "span_retention_horizon", horizon)
    slo = await _slo()
    failures = [_request(clock.at - k * 6 * HOUR - 2 * HOUR, error=True, http=502) for k in range(60)]
    await memory_telemetry_store.write_spans(get_tenant_id(), failures)
    chart = await _chart(client, slo, "now-30d")
    last = len(chart["buckets"]) - 2  # closed
    pin = _pin(chart, last - 39, last)  # 40 six-hour buckets: 10 days

    data, _ = await _requests(client, slo, pin)

    traces, link = data["traces"], data["traces_link"]
    held_from, end = _time(traces["held_from"]), _time(pin["to"])
    assert (traces["cut_by"], traces["kept_days"], data["limited_by"]) == (cut, kept_days, ["expired_before"])
    if cut == "kept":
        assert held_from == ceil_to(clock.at - 7 * DAY + drill.OPEN_MARGIN, MINUTE)
    else:
        assert held_from == end - 7 * DAY
    assert (_time(link["from"]), _time(link["to"])) == (held_from, end)
    population = sorted(s.span_id for s in failures if held_from <= s.end_time < end)
    assert data["stored"]["spans"] == len(population) > 20
    assert set(_ids(data)) <= set(population)
    assert await _open_in_traces(client, data) == population


def test_open_in_traces_ends_where_the_list_stops_reading():
    """As the list does: at as_of for a pin whose to is a little after it, from a clock a little off, and at
    the end of to's minute for a past range's to inside it."""
    as_of = datetime(2026, 11, 12, 16, 2, 13, 418000, tzinfo=timezone.utc)
    ahead = drill.Pin(start=datetime(2026, 11, 12, 16, 0, tzinfo=timezone.utc), end=as_of + 30 * SECOND,
                      step=QUARTER, resolution=MINUTE, as_of=as_of)
    past = drill.Pin(start=datetime(2026, 11, 12, 14, 30, tzinfo=timezone.utc),
                     end=datetime(2026, 11, 12, 14, 44, 30, tzinfo=timezone.utc), step=QUARTER, resolution=MINUTE,
                     as_of=as_of)

    assert link_to(ahead) == as_of == drill.raw_end(ahead)
    assert link_to(past) == datetime(2026, 11, 12, 14, 45, tzinfo=timezone.utc) == drill.raw_end(past)


@pytest.mark.parametrize("case", ["a past to inside its minute", "a to a little after as_of"])
async def test_open_in_traces_opens_the_requests_up_to_where_the_list_stops(client, memory_telemetry_store, clock, case):
    """A pin whose to is 30 s into a minute of a closed bucket (an SLO chart's own to is on its resolution, but
    a pin can say any): the bar counts a failure 10 s after to, in that minute, and the list and the Traces tab
    both hold it. A pin whose to is 30 s after as_of: a failure 10 s after as_of is neither the bar's nor the
    list's, and the Traces tab doesn't hold it either."""
    slo = await _slo()
    as_of, past = clock.at, case.startswith("a past")
    end = _quarter(clock) + 7 * MINUTE + 30 * SECOND if past else as_of
    counted = [_request(end - 20 * SECOND, error=True, http=502), _request(end - 40 * SECOND, error=True, http=502)]
    late = _request(end + 10 * SECOND, error=True, http=503)
    await memory_telemetry_store.write_spans(get_tenant_id(), [*counted, late] if past else counted)
    chart = await _chart(client, slo, "now-24h")
    pin = {**_pin(chart, _index(chart, floor_to(end, QUARTER))), "to": _iso(end if past else as_of + 30 * SECOND)}
    if past:
        counted.append(late)
    else:
        await memory_telemetry_store.write_spans(get_tenant_id(), [late])
        clock.at = as_of + 2 * MINUTE

    data, _ = await _requests(client, slo, pin)

    # The rollups count by the minute, but a live bucket's matched counts its last minute to as_of, as the bar did
    stops = ceil_to(end, MINUTE) if past else as_of
    assert (_time(data["traces_link"]["to"]), data["matched"]) == (stops, float(len(counted)))
    assert sorted(_ids(data)) == sorted(s.span_id for s in counted)
    assert await _open_in_traces(client, data) == sorted(_ids(data))


async def test_open_in_traces_on_an_hourly_bar_the_horizon_cuts_through_opens_what_the_bar_counted(client, clock):
    """A store keeping 7 days, after a retention pass: the 30-day chart's 6-hour bar the horizon cuts through
    counts whole hours from the first one held, and the list starts there. Open in Traces starts there too,
    so the Traces tab doesn't hold the failures of the 40 minutes before it, which the bar left out."""
    now = clock.at = floor_to(clock.at, 6 * HOUR) - 6 * HOUR + 80 * MINUTE + 15 * SECOND
    bucket_start = floor_to(now - 7 * DAY, 6 * HOUR)
    store = MemoryTelemetryStore(now=lambda: clock.at)
    telemetry_store.set_backend(store)
    slo = await _slo()
    left_out = [_request(now - 7 * DAY + 20 * MINUTE + i * SECOND, error=True, http=500) for i in range(3)]
    counted = [_request(bucket_start + 150 * MINUTE + i * SECOND, error=True, http=502) for i in range(5)]
    await store.write_spans(get_tenant_id(), [*left_out, *counted, _request(bucket_start + 4 * HOUR)])
    await store.apply_retention(RetentionSettings(raw_days=7, minute_rollup_days=7, hourly_rollup_days=7))
    chart = await _chart(client, slo, "now-30d")
    pin = _pin(chart, _index(chart, bucket_start))
    assert chart["buckets"][_index(chart, bucket_start)]["bad"] == 5.0

    clock.at = now + 2 * MINUTE
    data, _ = await _requests(client, slo, pin)

    assert (data["matched"], data["limited_by"]) == (5.0, [])
    assert _time(data["traces_link"]["from"]) == _time(data["traces"]["held_from"]) == bucket_start + 2 * HOUR
    assert await _open_in_traces(client, data) == sorted(_ids(data)) == sorted(s.span_id for s in counted)


async def test_a_bucket_older_than_the_traces_kept_lists_none_of_it(client, clock, _pg_storage):
    """Postgres keeping 7 days, half an hour after the 7-day chart loaded: its first bucket's bar still counts
    (the pin plans as the chart did), but no trace of it is held. Nothing is read, and By status's rest is
    all of it, expired."""
    now = clock.at
    edge = now - 7 * DAY
    store = PostgresTelemetryStore(_pg_storage, build_index=False, retention_days=7)
    telemetry_store.set_backend(store)
    slo = await _slo()
    await store.write_spans(get_tenant_id(), [_request(edge + 2 * MINUTE + i * SECOND, error=True) for i in range(4)])
    chart = await _chart(client, slo, "now-7d")
    pin = _pin(chart, 0)

    clock.at = now + 30 * MINUTE
    data, meta = await _requests(client, slo, pin, group="status")

    assert (data["traces"]["expired"], data["matched"], data["spans"]) == (True, 4.0, [])
    assert data["stored"] == {"spans": 0, "weight": 0.0, "capped": False}
    assert data["limited_by"] == ["expired"]
    assert data["groups"] == {"by": "status", "rows": [], "unattributed": {"weight": 4.0, "reason": "expired"}}
    assert meta["has_more"] is False


async def test_a_count_out_of_time_is_uncounted_and_the_list_still_shows(client, memory_telemetry_store, clock, monkeypatch):
    slo = await _slo()
    start = _quarter(clock)
    errors = await _errors_each_minute(memory_telemetry_store, start)
    pin = await _pinned(client, slo, start)

    async def out_of_time(*args, **kwargs):
        raise TelemetryQueryLimitError("the count ran out of its 3 s")

    monkeypatch.setattr(memory_telemetry_store, "count_spans", out_of_time)
    data, meta = await _requests(client, slo, pin, group="status")

    assert data["stored"] == {"spans": None, "weight": None, "capped": False}
    assert data["limited_by"] == ["uncounted"]
    assert data["groups"] == {"by": "status", "rows": [], "unattributed": {"weight": 30.0, "reason": "uncounted"}}
    assert _ids(data) == _newest(errors, 20)
    assert meta["has_more"] is True  # the page came back full

    data, meta = await _requests(client, slo, pin, limit=40)
    assert (len(data["spans"]), meta["has_more"]) == (30, False)


async def test_a_count_at_its_cap_is_capped(client, memory_telemetry_store, clock, monkeypatch):
    slo = await _slo()
    start = _quarter(clock)
    errors = await _errors_each_minute(memory_telemetry_store, start)
    pin = await _pinned(client, slo, start)
    real = memory_telemetry_store.count_spans

    async def capped_at_10(tenant_id, query, **kwargs):
        return await real(tenant_id, query, **{**kwargs, "cap": 10})

    monkeypatch.setattr(memory_telemetry_store, "count_spans", capped_at_10)
    data, meta = await _requests(client, slo, pin, group="status")

    assert data["stored"] == {"spans": 10, "weight": 10.0, "capped": True}
    assert data["limited_by"] == ["capped"]
    assert data["groups"]["unattributed"] == {"weight": 20.0, "reason": "capped"}
    _by_status_adds_up(data, 30.0)
    assert _ids(data) == _newest(errors, 20)
    assert meta["has_more"] is True


@pytest.mark.parametrize("bucket", ["closed", "still filling"])
async def test_requests_the_bar_counted_with_no_stored_span_are_not_kept(
    client, memory_telemetry_store, clock, monkeypatch, bucket,
):
    """Two failed requests the rollup counted have no stored span (a row from before the store kept entry
    spans apart, say). A closed bucket says not_kept, and By status puts them under it. So does a bucket
    still filling, now that matched counts its last minute to as_of from the stored spans, as the list reads
    them: only its earlier minutes' rollups can count a request with no stored span."""
    slo = await _slo()
    start = _quarter(clock) if bucket == "closed" else floor_to(clock.at, QUARTER)
    errors = [_request(start + i * 20 * SECOND, error=True, http=500) for i in range(12)]
    await memory_telemetry_store.write_spans(get_tenant_id(), errors)
    pin = await _pinned(client, slo, start)
    lost = {errors[0].trace_id, errors[5].trace_id}
    real = memory_telemetry_store._spans_matching

    def without_the_lost(*args):
        return (span for span in real(*args) if span.trace_id not in lost)

    monkeypatch.setattr(memory_telemetry_store, "_spans_matching", without_the_lost)
    data, _ = await _requests(client, slo, pin, group="status")

    assert data["matched"] == 12.0
    assert data["stored"] == {"spans": 10, "weight": 10.0, "capped": False}
    assert data["limited_by"] == ["not_kept"]
    assert not lost & {row["trace_id"] for row in data["spans"]}
    assert data["groups"]["unattributed"] == {"weight": 2.0, "reason": "not_kept"}
    _by_status_adds_up(data, 12.0)


@pytest.mark.parametrize("since", ["now-24h", "now-30d"], ids=["15 minutes in minutes", "6 hours in hours"])
@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY])
async def test_a_live_bucket_counts_nothing_that_ended_after_the_chart(
    client, memory_telemetry_store, clock, since, slo_type,
):
    """The chart's last bucket, still filling at its as_of. Three failed, slow requests and a fine one end after
    it, in as_of's own minute and later in its hour, and are stored by the click two minutes on: the bar never
    counted them, and the list neither lists nor counts them, nor puts them in By status, so a page of exactly
    the 20 it drew has no more. Open in Traces ends at as_of too. The rollups count by the minute or hour, and
    hold the ones in as_of's minute (its hour, on an hourly chart), but the breakdown counts that cell to as_of
    from the stored spans, as the bar was drawn: the figures, SLI and burn are the bar's, By time's last bar
    holds that cell as counted, and matched and By status add up to the same figure."""
    slo = await _slo(slo_type, target=0.995 if slo_type == SloType.AVAILABILITY else 300.0)
    as_of = clock.at
    drawn = [_request(as_of - (5 + 5 * n) * SECOND, error=True, ms=900.0, http=502) for n in range(20)]
    fine = [_request(as_of - (7 + 5 * n) * SECOND) for n in range(10)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*drawn, *fine])
    chart = await _chart(client, slo, since)
    last = len(chart["buckets"]) - 1
    pin = _pin(chart, last)
    assert _time(chart["as_of"]) == as_of and _time(pin["to"]) == as_of
    assert chart["buckets"][last]["bad"] == 20.0
    after = [
        _request(as_of + 10 * SECOND, error=True, ms=900.0, http=503),
        _request(as_of + 15 * SECOND),
        _request(as_of + 20 * SECOND, error=True, ms=900.0, http=504),
        _request(as_of + 20 * MINUTE, error=True, ms=900.0, http=500),
    ]
    await memory_telemetry_store.write_spans(get_tenant_id(), after)
    clock.at = as_of + 2 * MINUTE

    breakdown = await _drill(client, slo, pin)
    data, meta = await _requests(client, slo, pin, group="status")

    figures = breakdown["figures"]
    assert breakdown["in_progress"] and (figures["total"], figures["bad"]) == (30.0, 20.0)
    _same_figures(figures, chart["buckets"][last])
    _by_time_adds_up(breakdown)
    cell = floor_to(as_of, MINUTE if since == "now-24h" else HOUR)
    assert breakdown["by_time"]["bars"][-1]["total"] == sum(1.0 for s in [*drawn, *fine] if s.end_time >= cell)
    assert _ids(data) == _newest(drawn, 20)
    assert data["stored"] == {"spans": 20, "weight": 20.0, "capped": False}
    assert meta["has_more"] is False
    assert data["groups"]["rows"] == [{"scheme": "http", "code": 502, "spans": 20, "weight": 20.0}]
    assert (data["limited_by"], data["groups"]["unattributed"]) == ([], None)
    assert _time(data["traces_link"]["to"]) == as_of
    assert data["matched"] == figures["bad"] == sum(row["weight"] for row in data["groups"]["rows"])
    longer, _ = await _requests(client, slo, pin, limit=40)
    assert _ids(longer) == _newest(drawn, 20)


async def test_by_status_puts_none_of_what_ended_after_the_chart_under_its_reason(client, memory_telemetry_store, clock):
    """Ten days of the 30-day chart up to its live bucket, on a store deleting nothing: the 7 days one list
    reaches start it late (expired_before). Six failures end after as_of, in its hour, and are stored by the
    click. The rollups count by the hour, but matched counts that hour to as_of, as the bar did, and the list
    stops there too: By status's rest is what the list can't reach, and not those six as well."""
    slo = await _slo()
    as_of = clock.at
    old = [_request(as_of - k * 6 * HOUR - 2 * HOUR, error=True, http=502) for k in range(60)]
    await memory_telemetry_store.write_spans(get_tenant_id(), old)
    chart = await _chart(client, slo, "now-30d")
    last = len(chart["buckets"]) - 1
    pin = _pin(chart, last - 39, last)
    assert _time(pin["to"]) == as_of
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(as_of + (5 + n) * SECOND, error=True, http=503) for n in range(6)
    ])
    clock.at = as_of + 2 * MINUTE

    data, _ = await _requests(client, slo, pin, group="status")

    start, held_from = _time(pin["from"]), _time(data["traces"]["held_from"])
    listed = [s for s in old if held_from <= s.end_time < as_of]
    unreached = [s for s in old if start <= s.end_time < held_from]
    # 11 or 12 before the list's start, by where as_of falls in its 6 hours
    assert (len(listed), data["matched"]) == (28, 28.0 + len(unreached)) and len(unreached) in (11, 12)
    assert (data["limited_by"], data["traces"]["cut_by"]) == (["expired_before"], "reach")
    assert data["groups"] == {
        "by": "status", "rows": [{"scheme": "http", "code": 502, "spans": 28, "weight": 28.0}],
        "unattributed": {"weight": float(len(unreached)), "reason": "expired_before"},
    }
    _by_status_adds_up(data, data["matched"])


async def test_by_status_in_a_live_minute_leaves_out_what_ended_after_the_chart(client, memory_telemetry_store, clock):
    """The 24-hour chart's live bucket, each kept span standing for 2.5 requests (sampled). Two failures end
    after as_of in its minute and are stored by the click: the rollups count them, but matched counts that
    minute to as_of, as the bar did, and the list stops there too. By status's rest under sampled is what
    the kept spans weigh over their count: nothing, and nothing for those two."""
    slo = await _slo()
    as_of = clock.at
    drawn = [_request(as_of - (5 + 10 * n) * SECOND, error=True, weight=2.5, http=502) for n in range(8)]
    await memory_telemetry_store.write_spans(get_tenant_id(), drawn)
    chart = await _chart(client, slo, "now-24h")
    pin = _pin(chart, len(chart["buckets"]) - 1)
    assert _time(pin["to"]) == as_of and floor_to(as_of + 6 * SECOND, MINUTE) == floor_to(as_of, MINUTE)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(as_of + (5 + n) * SECOND, error=True, weight=2.5, http=503) for n in range(2)
    ])
    clock.at = as_of + 2 * MINUTE

    data, _ = await _requests(client, slo, pin, group="status")

    assert (data["matched"], data["limited_by"]) == (20.0, ["sampled"])
    assert data["stored"] == {"spans": 8, "weight": 20.0, "capped": False}
    assert data["groups"] == {
        "by": "status", "rows": [{"scheme": "http", "code": 502, "spans": 8, "weight": 20.0}],
        "unattributed": {"weight": 0.0, "reason": "sampled"},
    }
    assert _ids(data) == _newest(drawn, 20)


@pytest.mark.parametrize(("why", "counted"), [
    # Every count of the minute holding as_of: its rollups less the stored spans past as_of in it, still as of as_of
    ("out of time", (3.0, 4.0, 3.0)),
    ("at its cap", (3.0, 4.0, 3.0)),
    # Every request's only, as an hour's cell of a busy service caps: the bad ones counted, the total as of as_of too
    ("every request out of time", (3.0, 4.0, 3.0)),
    ("every request at its cap", (3.0, 4.0, 3.0)),
    # Nor what came after: the rollups as read, past as_of, in the figures and matched alike
    ("after as_of too", (5.0, 10.0, 5.0)),
    ("every request after as_of too", (3.0, 10.0, 3.0)),
])
async def test_a_live_cell_the_stored_spans_cant_count_is_its_rollups_less_what_came_after(
    client, memory_telemetry_store, clock, monkeypatch, why, counted,
):
    """The 24-hour chart's live bucket, whose minute holding as_of has 3 failures and a fine request before it,
    and 2 failures and 4 fine requests after it, stored by the click. When the stored spans of that minute can't
    be counted (out of time, or at the cap, where part would read as the whole), a number is its rollups as read
    less the stored spans that ended after as_of in it, as of as_of all the same. Only when those can't be
    counted either is it the rollups' as read, past as_of, in the figures and matched alike, and that's never
    not_kept."""
    slo = await _slo()
    as_of = clock.at
    cell = floor_to(as_of, MINUTE)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *(_request(as_of - (3 + 4 * n) * SECOND, error=True, http=502) for n in range(3)), _request(as_of - SECOND),
    ])
    chart = await _chart(client, slo, "now-24h")
    pin = _pin(chart, len(chart["buckets"]) - 1)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *(_request(as_of + (5 + n) * SECOND, error=True, http=503) for n in range(2)),
        *(_request(as_of + (8 + n) * SECOND) for n in range(4)),
    ])
    clock.at = as_of + 2 * MINUTE
    real = memory_telemetry_store.count_spans

    async def cant_count(tenant_id, query, **kwargs):
        whole = query.start == cell or (why.endswith("after as_of too") and query.start == as_of)
        if whole and (not why.startswith("every request") or not query.errors_only):
            if why.endswith("at its cap"):
                return await real(tenant_id, query, **{**kwargs, "cap": 1})
            raise TelemetryQueryLimitError("the count ran out of its 3 s")
        return await real(tenant_id, query, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "count_spans", cant_count)
    figures = await _figures(client, slo, pin)
    data, _ = await _requests(client, slo, pin, group="status")

    assert (figures["bad"], figures["total"], data["matched"]) == counted
    assert data["stored"] == {"spans": 3, "weight": 3.0, "capped": False}
    assert (data["limited_by"], data["groups"]["unattributed"]) == ([], None)


async def test_a_live_pin_to_a_little_past_as_of_counts_nothing_in_the_minute_after(client, memory_telemetry_store, clock):
    """The 24-hour chart's live bucket, its to a little after the chart's as_of (a clock a little ahead), into
    the next minute. A failure and a fine request end in that minute, stored by the click, and a failure later
    in as_of's own: the rollups hold them all, but every one ended after as_of, so none is in the figures, By
    time (its last bar counts none), matched or By status."""
    slo = await _slo()
    as_of = clock.at
    drawn = [_request(as_of - (5 + 10 * n) * SECOND, error=True, http=502) for n in range(3)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*drawn, _request(as_of - 2 * SECOND)])
    chart = await _chart(client, slo, "now-24h")
    last = len(chart["buckets"]) - 1
    pin = {**_pin(chart, last), "to": _iso(as_of + 50 * SECOND)}
    after = ceil_to(as_of, MINUTE)
    assert as_of + 50 * SECOND > after
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(as_of + 10 * SECOND, error=True, http=503),
        _request(after + 5 * SECOND, error=True, http=504),
        _request(after + 8 * SECOND),
    ])
    clock.at = as_of + 2 * MINUTE

    breakdown = await _drill(client, slo, pin)
    data, _ = await _requests(client, slo, pin, group="status")

    figures = breakdown["figures"]
    assert breakdown["in_progress"] and (figures["total"], figures["bad"]) == (4.0, 3.0)
    _same_figures(figures, chart["buckets"][last])
    _by_time_adds_up(breakdown)
    bar = breakdown["by_time"]["bars"][-1]
    assert (_time(bar["start"]), bar["total"], bar["bad"]) == (after, 0.0, 0.0)
    assert data["matched"] == figures["bad"] == 3.0
    assert data["groups"] == {
        "by": "status", "rows": [{"scheme": "http", "code": 502, "spans": 3, "weight": 3.0}], "unattributed": None,
    }
    assert data["limited_by"] == []


async def test_a_settled_buckets_breakdown_is_its_rollups_and_reads_no_stored_span(
    client, memory_telemetry_store, clock, monkeypatch,
):
    """A closed bucket's figures are its rollups' as they always were: two failed requests they count with no
    stored span are in them, and its breakdown reads no stored span. The bucket still filling reads them."""
    slo = await _slo()
    start = _quarter(clock)
    errors = [_request(start + i * 20 * SECOND, error=True, http=500) for i in range(12)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [*errors, _request(clock.at - 5 * SECOND, error=True)])
    chart = await _chart(client, slo, "now-24h")
    lost = {errors[0].trace_id, errors[5].trace_id}
    real, count, counts = memory_telemetry_store._spans_matching, memory_telemetry_store.count_spans, []

    def without_the_lost(*args):
        return (span for span in real(*args) if span.trace_id not in lost)

    async def counted(tenant_id, query, **kwargs):
        counts.append(query)
        return await count(tenant_id, query, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "_spans_matching", without_the_lost)
    monkeypatch.setattr(memory_telemetry_store, "count_spans", counted)
    settled = await _figures(client, slo, _pin(chart, _index(chart, start)))

    assert (settled["bad"], settled["total"], counts) == (12.0, 12.0, [])
    await _figures(client, slo, _pin(chart, len(chart["buckets"]) - 1))
    assert counts


async def test_a_settled_buckets_list_reads_to_the_end_of_its_last_minute_as_before(client, memory_telemetry_store, clock):
    """A closed bucket's list still reads through its last minute: a request ending in it is the bar's, and
    listed, whenever the chart was read."""
    slo = await _slo()
    start = _quarter(clock)
    errors = [_request(start + QUARTER - (1 + 3 * n) * SECOND, error=True, http=502) for n in range(5)]
    await memory_telemetry_store.write_spans(get_tenant_id(), errors)
    pin = await _pinned(client, slo, start)

    data, _ = await _requests(client, slo, pin)

    assert _ids(data) == _newest(errors, 20) and data["matched"] == 5.0
    assert _time(data["traces_link"]["to"]) == _time(pin["to"]) == start + QUARTER


# --- an operation of a whole service's SLO ------------------------------------------------------------


async def test_a_named_operation_of_a_service_wide_slo_lists_its_own(client, memory_telemetry_store, clock):
    """operation= takes one named row of By operation: its requests, counted by the service's rule as the row
    is, so a call out lists nothing. Without it, the whole service's."""
    slo = await _slo(operation=None)
    start = _quarter(clock)
    payments = [_request(start + i * 30 * SECOND, error=True, http=502) for i in range(6)]
    cart = [_request(start + i * 40 * SECOND, operation="GET /cart", error=True, http=500) for i in range(3)]
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        *payments, *cart, _request(start + MINUTE, operation="GET /cart"),
        *(_request(start + i * MINUTE, operation="reserve-stock", kind="CLIENT", error=True) for i in range(4)),
    ])
    pin = await _pinned(client, slo, start)
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    rows = {row["operation"]: row for row in resp.json()["data"]["operations"]["rows"]}

    data, _ = await _requests(client, slo, pin, operation="GET /cart")
    assert data["matched"] == rows["GET /cart"]["bad"] == 3.0
    assert data["stored"] == {"spans": 3, "weight": 3.0, "capped": False}
    assert sorted(_ids(data)) == sorted(s.span_id for s in cart)
    assert {row["operation"] for row in data["spans"]} == {"GET /cart"}
    assert data["traces_link"]["operation"] == "GET /cart"
    assert data["limited_by"] == []

    data, _ = await _requests(client, slo, pin, operation="reserve-stock")
    assert (rows["reserve-stock"]["bad"], data["matched"], data["spans"], data["limited_by"]) == (0.0, 0.0, [], [])

    data, _ = await _requests(client, slo, pin)
    assert data["matched"] == 9.0
    assert sorted(_ids(data)) == sorted(s.span_id for s in [*payments, *cart])
    assert data["traces_link"]["operation"] is None


async def test_an_operation_by_operation_doesnt_name_is_a_422(client, memory_telemetry_store, clock):
    """Past the 50 named rows, operations are folded into others, which can't open its requests. An SLO on one
    operation has no By operation to name one from."""
    slo = await _slo(operation=None)
    start = _quarter(clock)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(start + MINUTE, operation=f"op-{n:02d}", error=True, weight=n + 1.0) for n in range(52)
    ])
    pin = await _pinned(client, slo, start)

    assert (await _requests(client, slo, pin, operation="op-51"))[0]["matched"] == 52.0
    for operation in ("op-00", "op-01", "nothing-by-this-name"):  # op-00 and op-01 are folded: the fewest errors
        resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, "operation": operation})
        assert resp.status_code == 422, operation
        assert "By operation" in resp.json()["detail"]

    on_one = await _slo()
    resp = await client.get(f"/api/slos/{on_one.id}/bad-requests", params={**pin, "operation": OPERATION})
    assert resp.status_code == 422
    assert "single operation" in resp.json()["detail"]

    # Longer than any name an operation can be saved with: refused before the breakdown is read for it.
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, "operation": "x" * 513})
    assert resp.status_code == 422
    assert [error["type"] for error in resp.json()["detail"]] == ["string_too_long"]


@pytest.mark.parametrize("operation", [OPERATION, None], ids=["an operation's SLO", "a whole service's"])
async def test_an_empty_operation_lists_the_slos_own_key(client, memory_telemetry_store, clock, operation):
    """An empty operation= is no operation, as the page's query templates send it: the SLO's own list, on an
    SLO on one operation too, where naming one is a 422."""
    slo = await _slo(operation=operation)
    start = _quarter(clock)
    errors = await _errors_each_minute(memory_telemetry_store, start)
    pin = await _pinned(client, slo, start)

    data, _ = await _requests(client, slo, pin, operation="", group="status")

    assert data == (await _requests(client, slo, pin, group="status"))[0]
    assert (data["matched"], data["limited_by"]) == (30.0, [])
    assert _ids(data) == _newest(errors, 20)
    assert data["traces_link"]["operation"] == operation


async def test_every_series_read_of_a_drill_down_is_a_lookup(client, memory_telemetry_store, clock, monkeypatch):
    """By time's minutes inside the 30-day chart's hours, and a list's cells, are read as lookups: under the
    store's lookup limit, as the breakdown's own read is (on Postgres, its statement timeout), since whoever
    waits on the panel can move on before they finish."""
    slo = await _slo(operation=None)
    start = floor_to(clock.at - 2 * DAY, 6 * HOUR)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _request(start + i * 10 * MINUTE + SECOND, error=True) for i in range(30)
    ])
    chart = await _chart(client, slo, "now-30d")
    pin = _pin(chart, _index(chart, start))
    real, lookups = memory_telemetry_store.sli_series, []

    async def recorded(*args, **kwargs):
        lookups.append(kwargs.get("lookup", False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", recorded)
    resp = await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)
    assert resp.json()["data"]["by_time"]["bar_seconds"] == 900  # minutes, read again inside the chart's hours
    for order in ("newest", "slowest"):
        data, _ = await _requests(client, slo, pin, order=order)
        assert data["matched"] == 30.0

    assert len(lookups) >= 3 and all(lookups)


# --- the page ------------------------------------------------------------------------------------------


async def test_show_20_more_steps_the_limit_up_to_100(client, memory_telemetry_store, clock):
    slo = await _slo()
    start = _quarter(clock)
    errors = await _errors_each_minute(memory_telemetry_store, start, per_minute=3)
    pin = await _pinned(client, slo, start)

    first, meta = await _requests(client, slo, pin)
    assert (_ids(first), meta) == (_newest(errors, 20), {**meta, "limit": 20, "has_more": True})
    longer, meta = await _requests(client, slo, pin, limit=40)
    assert _ids(longer)[:20] == _ids(first) and len(longer["spans"]) == 40 and meta["has_more"] is True
    for limit in (60, 80, 100):
        data, meta = await _requests(client, slo, pin, limit=limit)
        assert (_ids(data), meta["limit"], meta["has_more"]) == (_newest(errors, 45), limit, False)

    for limit in (0, 10, 30, 120, -20):
        resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, "limit": limit})
        assert resp.status_code == 422, limit
        assert resp.json() == {"detail": "limit must be a multiple of 20 from 20 to 100"}
    for bad in ({"order": "oldest"}, {"group": "operation"}, {"limit": "twenty"}):
        assert (await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, **bad})).status_code == 422, bad


# --- the gate, refusals and the envelope ---------------------------------------------------------------


@pytest.fixture
def gate(monkeypatch):
    """A gate of its own, waiting 50 ms rather than 2 s."""
    monkeypatch.setattr(drill, "_raw_gates", WeakKeyDictionary())
    monkeypatch.setattr(drill, "RAW_SLOT_WAIT", timedelta(milliseconds=50))
    return drill


async def test_a_tenant_whose_raw_reads_are_all_taken_gets_a_429(
    client, memory_telemetry_store, clock, gate, isolated_test_tenant,
):
    """Only the reads of stored spans wait for the gate: a settled bucket's breakdown still loads, as does a
    list with nothing bad to read. A bucket still filling's breakdown counts its minute holding as_of from the
    stored spans, so it waits too."""
    slo = await _slo()
    start = _quarter(clock)
    await _errors_each_minute(memory_telemetry_store, start)
    await memory_telemetry_store.write_spans(get_tenant_id(), [_request(clock.at - 5 * SECOND, error=True)])
    pin = await _pinned(client, slo, start)
    quiet = await _pinned(client, slo, start - QUARTER)
    live = await _pinned(client, slo, floor_to(clock.at, QUARTER))
    release = asyncio.Event()

    async def hold() -> None:
        async with drill.raw_slot(isolated_test_tenant):
            await release.wait()

    holding = [asyncio.create_task(hold()) for _ in range(2)]
    for _ in range(5):
        await asyncio.sleep(0)
    try:
        busy = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
        assert busy.status_code == 429
        assert busy.headers["retry-after"] == "2"
        assert busy.json() == {"data": None, "error": "Too many drill-down reads at once; try again shortly"}
        assert (await client.get(f"/api/slos/{slo.id}/breakdown", params=pin)).status_code == 200
        assert (await _requests(client, slo, quiet))[0]["matched"] == 0.0
        filling = await client.get(f"/api/slos/{slo.id}/breakdown", params=live)
        assert (filling.status_code, filling.headers["retry-after"]) == (429, "2")
    finally:
        release.set()
        await asyncio.gather(*holding)
    assert len((await _requests(client, slo, pin))[0]["spans"]) == 20


async def test_the_answer_is_in_the_envelope(client, memory_telemetry_store, clock):
    slo = await _slo()
    start = _quarter(clock)
    await _errors_each_minute(memory_telemetry_store, start)
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=await _pinned(client, slo, start))

    body = resp.json()
    assert set(body) == {"data", "error", "meta"}
    assert set(body["meta"]) >= {"limit", "has_more", "timestamp"}
    assert set(body["data"]) == {
        "from", "to", "as_of", "order", "matched", "spans", "stored", "groups", "traces", "limited_by", "traces_link",
    }
    assert set(body["data"]["traces"]) == {
        "kept_days", "reach_days", "held_from", "expired", "partly_expired", "cut_by",
    }
    assert set(body["data"]["traces_link"]) == {"service", "operation", "entry", "tab", "min_duration", "from", "to"}
    assert set(body["data"]["spans"][0]) == {
        "trace_id", "span_id", "operation", "span_kind", "start_time", "end_time", "duration_ms", "status",
        "scheme", "code", "error", "version", "weight",
    }


async def test_an_slo_that_isnt_there_is_a_404(client, memory_telemetry_store, clock, isolated_test_tenant):
    slo = await _slo()
    pin = _pin(await _chart(client, slo, "now-1h"), 0)

    assert (await client.get("/api/slos/nope/bad-requests", params=pin)).status_code == 404

    set_tenant_id(f"other_{uuid.uuid4().hex[:8]}")
    theirs = await _slo()
    set_tenant_id(isolated_test_tenant)
    resp = await client.get(f"/api/slos/{theirs.id}/bad-requests", params=pin)
    assert resp.status_code == 404
    assert "removed_at" not in resp.json()

    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
    assert resp.status_code == 404
    assert resp.json()["removed_at"]


async def test_a_pin_no_chart_sent_or_an_old_one_is_a_422(client, memory_telemetry_store, clock):
    slo = await _slo()
    pin = _pin(await _chart(client, slo, "now-24h"), 3)

    off_grid = {**pin, "from": _iso(_time(pin["from"]) + 30 * SECOND)}  # no chart's from: it's on the minute
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=off_grid)
    assert resp.status_code == 422
    assert resp.json() == {"detail": "from must be the start of one of the chart's buckets"}

    clock.at += HOUR + MINUTE
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
    assert resp.status_code == 422
    assert "out of date" in resp.json()["detail"]


async def test_a_store_that_cant_answer_or_wont_is_a_503_or_a_422_in_the_envelope(
    client, memory_telemetry_store, clock, monkeypatch,
):
    slo = await _slo()
    start = _quarter(clock)
    await _errors_each_minute(memory_telemetry_store, start)
    pin = await _pinned(client, slo, start)

    memory_telemetry_store.available = False
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
    assert resp.status_code == 503
    assert resp.json()["data"] is None and resp.json()["error"]
    memory_telemetry_store.available = True

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("over the lookup's budget")

    monkeypatch.setattr(memory_telemetry_store, "find_spans", too_costly)
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params=pin)
    assert resp.status_code == 422
    assert resp.json()["data"] is None and resp.json()["error"]


# --- who can read it -----------------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["viewer", "viewer's API key", "read-only demo visitor", "another tenant's viewer"])
async def test_whoever_reads_the_chart_reads_its_requests(
    client, memory_telemetry_store, as_role, isolated_test_tenant, monkeypatch, caller,
):
    """As on /series and /breakdown: any signed-in role, an API key, and on a read-only demo a visitor without
    credentials; a viewer of another tenant finds nothing."""
    slo = await _slo()
    failed = _request(datetime.now(timezone.utc) - 10 * SECOND, error=True)
    await memory_telemetry_store.write_spans(get_tenant_id(), [failed])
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
        assert (await client.get(f"/api/slos/{slo.id}/bad-requests", headers=headers, params={
            "from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:01:00Z", "step": 60, "resolution": 60,
            "as_of": _iso(datetime.now(timezone.utc)),
        })).status_code == 404
        return
    assert series.status_code == 200, series.text
    chart = series.json()["data"]
    data, _ = await _requests(client, slo, _pin(chart, _index(chart, floor_to(failed.end_time, MINUTE))), headers)
    assert _ids(data) == [failed.span_id]
