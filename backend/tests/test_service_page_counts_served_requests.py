"""A service's page counts the requests it served, as its SLOs do: its headline, charts and drill-downs.

    the service has a SERVER, CONSUMER or unknown-kind span ──▶ its entry spans: those, and an INTERNAL
                                                                root (a scheduled job's run)
    it has none (a worker that only calls out) ───────────────▶ every span

The headline, the service charts and their drill-downs counted every span of the service. An Express
app's middleware are INTERNAL spans inside each request, about five of them, well under a millisecond
each, so a service serving 3.5 requests a second at about 30 ms read 18.4/s with a P50 of 0.09 ms.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import services as services_api
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from tests.test_service_drill import SERVICE, _chart, _drill, _pin, _requests, _value
from tests.test_slo_drill import Clock

ROUTE = "GET /users/:id"
MIDDLEWARE = ("middleware - query", "middleware - expressInit", "middleware - jsonParser", "router - /users", "request handler - /users/:id")
CALL_OUT = "GET"  # the client span of a call to another service
JOB = "nightly-export"  # a scheduled job's runs: INTERNAL roots
PER_MINUTE = 210.0  # 3.5 a second


@pytest.fixture
def clock(monkeypatch) -> Clock:
    """The server's clock held still, half a minute into a minute, as in test_service_drill.py."""
    held = Clock(floor_to(datetime.now(timezone.utc), MINUTE) - timedelta(seconds=29.5))
    for module in (metrics_module, services_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


def _span(
    at: datetime, operation: str, kind: str, ms: float, *, parent: str = "", trace: str = "", error: bool = False,
    weight: float = PER_MINUTE,
) -> SpanRecord:
    return SpanRecord(
        trace_id=trace or uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id=parent,
        service_name=SERVICE, operation_name=operation, span_kind=kind,
        start_time=at - timedelta(milliseconds=ms), end_time=at, duration_ms=ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


def _request(at: datetime, *, error: bool = False) -> list[SpanRecord]:
    """One minute's requests as an instrumented Express app sends them: the route's SERVER span, its
    middleware's INTERNAL spans inside it, and a call out to another service."""
    server = _span(at, ROUTE, "SERVER", 30.0, error=error)
    inner = [_span(at, name, "INTERNAL", 0.05, parent=server.span_id, trace=server.trace_id) for name in MIDDLEWARE]
    call = _span(at, CALL_OUT, "CLIENT", 12.0, parent=server.span_id, trace=server.trace_id, error=error)
    return [server, *inner, call]


async def _express_app(store, now: datetime) -> list[SpanRecord]:
    await storage.save_service(Service(name=SERVICE, tier="critical", first_seen=now - 30 * HOUR, last_seen=now))
    start = floor_to(now, MINUTE) - HOUR
    spans = []
    for minute in range(60):
        spans += _request(start + minute * MINUTE + timedelta(seconds=20), error=minute % 10 == 0)
    await store.write_spans(get_tenant_id(), spans)
    return spans


async def test_the_headline_counts_the_requests_served_not_the_spans_inside_them(client, memory_telemetry_store, clock):
    await _express_app(memory_telemetry_store, clock.at)
    to = floor_to(clock.at, MINUTE)

    data = (await client.get(f"/api/services/{SERVICE}", params={
        "from": (to - HOUR).isoformat(), "to": to.isoformat(),
    })).json()["data"]

    assert data["requests_per_second"] == pytest.approx(3.5)  # not 24.5, the requests' seven spans each
    assert data["error_rate"] == pytest.approx(0.1)
    assert data["p50_ms"] == pytest.approx(30.0, rel=0.025)  # not the middleware's 0.05 ms
    assert data["p99_ms"] == pytest.approx(30.0, rel=0.025)


@pytest.mark.parametrize(("metric", "value"), [
    ("throughput_rpm", PER_MINUTE), ("error_rate", 1.0), ("latency_p50_ms", 30.0), ("latency_p99_ms", 30.0),
])
async def test_the_charts_and_their_drill_down_count_the_same_requests(
    client, memory_telemetry_store, clock, metric, value,
):
    spans = await _express_app(memory_telemetry_store, clock.at)
    chart = await _chart(client, metric, clock.at - HOUR, clock.at, "1m")
    failed_minute = floor_to(clock.at, MINUTE) - HOUR + 30 * MINUTE

    assert _value(chart, failed_minute) == pytest.approx(value, rel=0.025)
    data = await _drill(client, _pin(chart["meta"], failed_minute))
    assert data["figures"][metric] == _value(chart, failed_minute)
    assert (data["figures"]["total"], data["figures"]["errors"]) == (PER_MINUTE, PER_MINUTE)
    # The middleware and the call out are rows that count nothing (the page lists only rows with some), so
    # the route's adds up to the figures.
    counted = {row["operation"]: row["total"] for row in data["operations"]["rows"] if row["total"]}
    assert counted == {ROUTE: PER_MINUTE}

    listed, _ = await _requests(client, _pin(chart["meta"], failed_minute), "all")
    assert listed["matched"] == PER_MINUTE
    served = [s.span_id for s in spans if s.span_kind == "SERVER" and failed_minute <= s.end_time < failed_minute + MINUTE]
    assert [row["span_id"] for row in listed["spans"]] == served
    assert listed["traces_link"]["entry"] == "served"


async def test_an_operations_own_chart_still_counts_its_own_spans(client, memory_telemetry_store, clock):
    """A middleware step's own chart: the operation serves nothing, so every span of it counts."""
    await _express_app(memory_telemetry_store, clock.at)
    chart = await _chart(client, "throughput_rpm", clock.at - HOUR, clock.at, "1m", operation=MIDDLEWARE[0])
    minute = floor_to(clock.at, MINUTE) - HOUR + 30 * MINUTE

    assert _value(chart, minute) == PER_MINUTE
    data = await _drill(client, _pin(chart["meta"], minute), operation=MIDDLEWARE[0])
    assert data["figures"]["total"] == PER_MINUTE


async def test_a_service_that_only_calls_out_counts_its_calls(client, memory_telemetry_store, clock):
    """A worker that serves nothing: its calls are all it has to count, as an SLO on it counts them."""
    now = clock.at
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=now - 30 * HOUR, last_seen=now))
    to = floor_to(now, MINUTE)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(to - HOUR + minute * MINUTE + timedelta(seconds=20), CALL_OUT, "CLIENT", 12.0) for minute in range(60)
    ])

    data = (await client.get(f"/api/services/{SERVICE}", params={
        "from": (to - HOUR).isoformat(), "to": to.isoformat(),
    })).json()["data"]
    assert data["requests_per_second"] == pytest.approx(3.5)
    chart = await _chart(client, "throughput_rpm", now - HOUR, now, "1m")
    assert _value(chart, to - 30 * MINUTE) == PER_MINUTE


async def test_a_by_operation_rows_list_counts_as_the_row_does(client, memory_telemetry_store, clock):
    """A scheduled job inside the serving service: each run is an INTERNAL root, which the service's rule
    counts, with a failed step under the job's own name inside it, which it doesn't. Its By operation row
    counts the runs, and so does that row's list (``row``), where the operation's own chart counts both."""
    spans = await _express_app(memory_telemetry_store, clock.at)
    start = floor_to(clock.at, MINUTE) - HOUR
    runs = []
    for minute in range(60):
        run = _span(start + minute * MINUTE + timedelta(seconds=40), JOB, "INTERNAL", 500.0, weight=1.0)
        step = _span(run.end_time, JOB, "INTERNAL", 200.0, parent=run.span_id, trace=run.trace_id, error=True, weight=1.0)
        runs.append(run)
        spans += [run, step]
    await memory_telemetry_store.write_spans(get_tenant_id(), [span for span in spans if span.operation_name == JOB])
    chart = await _chart(client, "throughput_rpm", clock.at - HOUR, clock.at, "1m")
    minute = start + 30 * MINUTE
    pin = _pin(chart["meta"], minute)

    row = next(row for row in (await _drill(client, pin))["operations"]["rows"] if row["operation"] == JOB)
    listed, _ = await _requests(client, pin, "all", row=JOB)
    failed, _ = await _requests(client, pin, "errors", row=JOB)
    own_chart = await _chart(client, "throughput_rpm", clock.at - HOUR, clock.at, "1m", operation=JOB)
    own = await _drill(client, _pin(own_chart["meta"], minute), operation=JOB)

    assert (row["total"], row["errors"]) == (1.0, 0.0)
    assert listed["matched"] == row["total"]
    assert [r["span_id"] for r in listed["spans"]] == [runs[30].span_id]
    assert (failed["matched"], failed["spans"]) == (0.0, [])
    assert (failed["traces_link"]["operation"], failed["traces_link"]["entry"]) == (JOB, "served")
    assert (own["figures"]["total"], own["figures"]["errors"]) == (2.0, 1.0)


@pytest.mark.parametrize(("params", "says"), [
    ({"row": JOB, "operation": ROUTE}, "give no operation"),
    ({"row": "nothing of this service"}, "By operation names"),
])
async def test_a_row_it_cant_list_is_a_422(client, memory_telemetry_store, clock, params, says):
    await _express_app(memory_telemetry_store, clock.at)
    chart = await _chart(client, "throughput_rpm", clock.at - HOUR, clock.at, "1m")
    pin = _pin(chart["meta"], floor_to(clock.at, MINUTE) - 30 * MINUTE)

    resp = await client.get(f"/api/services/{SERVICE}/requests", params={**pin, "match": "all", **params})

    assert resp.status_code == 422
    assert says in resp.text
