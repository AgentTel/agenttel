"""GET /api/traces/errors and /api/traces/slow on an SLO's spans: Open in Traces lands on the drill's list.

    GET /bad-requests ──▶ the stored requests a selection of an SLO chart's bars counts, and traces_link
         │  service, operation, entry, from, to; tab, and on the slow tab min_duration
         ▼
    GET /traces/errors or /traces/slow ──▶ the same spans, in the same order; the slow tab, from the SLO's
                                           own threshold, also those its histogram bucket counts as under

``operation`` keeps one operation of ``service_name``. ``entry=served`` keeps what a served key's SLI counts:
SERVER, CONSUMER and unknown-kind spans and INTERNAL roots, never a call out or an INTERNAL child. The lists
are read from the memory store and from Postgres; the store contract suite has the filters on ClickHouse too.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform import time_range as time_range_module
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import histogram, telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from tests.test_slo_drill import Clock, _chart, _index, _pin

SERVICE, OPERATION, CART = "checkout", "POST /payments", "GET /cart"
SECOND = timedelta(seconds=1)
QUARTER = 15 * MINUTE  # the 24-hour chart's step
THRESHOLD_MS = 300.0
DURATIONS = (40.0, 302.0, 304.0, 320.0, 650.0, 1300.0)  # 302 and 304 ms are in 300 ms's histogram bucket
LISTS = ("/api/traces/errors", "/api/traces/slow")  # the slow tab's default threshold is 1,000 ms


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (time_range_module, slos_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


@pytest.fixture(params=["memory", "postgres"])
def store(request, _pg_storage):
    """The store the routes read: in memory, or Postgres over the tests' pool."""
    chosen = MemoryTelemetryStore() if request.param == "memory" else PostgresTelemetryStore(_pg_storage, build_index=False)
    telemetry_store.set_backend(chosen)
    return chosen


def _span(
    at: datetime, *, service: str = SERVICE, operation: str = OPERATION, kind: str = "SERVER", parent: str = "",
    ms: float = 1300.0, error: bool = True,
) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id=parent, service_name=service,
        operation_name=operation, span_kind=kind, start_time=at - timedelta(milliseconds=ms), end_time=at,
        duration_ms=ms, status_code=2 if error else 1, is_error=error,
    )


async def _slo(slo_type: SloType, operation: str | None) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} {slo_type.value}", service_name=SERVICE, operation_name=operation,
        slo_type=slo_type, target=THRESHOLD_MS if slo_type == SloType.LATENCY else 0.995,
    )
    await storage.save_slo(slo)
    return slo


def _bad(slo: SloDefinition):
    """The SLO's rule for one span, as its bars count it: failed, or over the top of 300 ms's histogram bucket."""
    if slo.slo_type == SloType.LATENCY:
        return lambda span: histogram.bucket_index(span.duration_ms) > histogram.bucket_index(THRESHOLD_MS)
    return lambda span: span.is_error


def _ids(rows: list[dict]) -> list[str]:
    return [row["span_id"] for row in rows]


async def _bad_requests(client, slo: SloDefinition, pin: dict, **params) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/bad-requests", params={**pin, **params})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _open_in_traces(client, link: dict, limit: int) -> list[dict]:
    """The Traces page's tab on a traces_link, as the page asks for it: what's null isn't sent."""
    params = {"service_name": link["service"], "from": link["from"], "to": link["to"], "limit": limit}
    for name, value in (("operation", link["operation"]), ("entry", link["entry"]), ("min_duration_ms", link["min_duration"])):
        if value is not None:
            params[name] = value
    resp = await client.get(f"/api/traces/{link['tab']}", params=params)
    assert resp.status_code == 200, resp.text
    assert resp.json()["error"] is None
    return resp.json()["data"]


# --- Open in Traces ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("slo_type", "operation"), [
    (SloType.AVAILABILITY, OPERATION), (SloType.AVAILABILITY, None), (SloType.LATENCY, OPERATION),
], ids=["an operation's availability", "a whole service's availability", "an operation's latency"])
async def test_open_in_traces_lists_what_the_drill_lists(client, store, clock, slo_type, operation):
    """A settled bucket of the 24-hour chart, everything held. Its bars count what checkout served: entry spans
    and an INTERNAL root, of the SLO's operation or of every one. A call out, an INTERNAL child, another
    service's operation of the same name and requests either side of the bucket aren't counted, so neither
    list has them. The tab holds the drill's spans in its order, a page of 20 and the whole of them; the
    latency SLO's slow tab, asking from its own 300 ms, also holds the 302 and 304 ms requests its histogram
    bucket counts as under it. (A latency SLO is always an operation's: one saved on a whole service can't be
    measured.)"""
    slo = await _slo(slo_type, operation)
    start = floor_to(clock.at, QUARTER) - 4 * QUARTER
    payments = [
        _span(start + i * 19 * SECOND + 3 * SECOND, ms=DURATIONS[i % 6], error=i % 3 == 0) for i in range(45)
    ]
    cart = [
        _span(start + i * 80 * SECOND + 7 * SECOND, operation=CART, ms=60.0 if i % 2 else 500.0, error=i % 2 == 0)
        for i in range(10)
    ]
    root = _span(start + 100.5 * SECOND, kind="INTERNAL", ms=900.0)  # a scheduled job's run
    await store.write_spans(get_tenant_id(), [
        *payments, *cart, root,
        _span(start + 200.5 * SECOND, kind="INTERNAL", parent="p"),  # an INTERNAL child
        _span(start + 300.5 * SECOND, kind="CLIENT"),  # a call out
        _span(start + 400.5 * SECOND, operation=CART, kind="PRODUCER"),
        _span(start + 500.5 * SECOND, service="accounts"),
        _span(start - 30 * SECOND),  # before the bucket
        _span(start + QUARTER + 30 * SECOND),  # after it
    ])
    counted = [*payments, root, *(cart if operation is None else [])]
    expected = sorted(span.span_id for span in counted if _bad(slo)(span))
    chart = await _chart(client, slo, "now-24h")
    pin = _pin(chart, _index(chart, start))

    whole = await _bad_requests(client, slo, pin, limit=100)
    first = await _bad_requests(client, slo, pin)

    assert whole["limited_by"] == []
    assert sorted(_ids(whole["spans"])) == expected
    assert len(expected) > 15
    link = whole["traces_link"]
    assert (link["service"], link["operation"], link["entry"]) == (SERVICE, operation, "served")
    assert link["tab"] == ("slow" if slo_type == SloType.LATENCY else "errors")
    opened = await _open_in_traces(client, link, 100)
    if slo_type == SloType.LATENCY:
        # The slow tab asks from the SLO's own 300 ms, the number its user set, so it also holds the 302 and
        # 304 ms requests, which the bars count as under it (in its histogram bucket): the drill's are the rest
        assert link["min_duration"] == THRESHOLD_MS
        listed = set(_ids(whole["spans"]))
        assert [row["span_id"] for row in opened if row["span_id"] in listed] == _ids(whole["spans"])
        assert sorted(row["duration_ms"] for row in opened if row["span_id"] not in listed) == [302.0] * 8 + [304.0] * 8
    else:
        assert link["min_duration"] is None
        assert _ids(opened) == _ids(whole["spans"])
    # The slowest 20 are all well over the bucket, so a page of 20 is the drill's on either list
    assert _ids(await _open_in_traces(client, first["traces_link"], 20)) == _ids(first["spans"])


async def test_a_key_that_serves_nothing_opens_every_span_of_it(client, store, clock):
    """An operation with no SERVER, CONSUMER or unknown-kind span: its SLI counts every span, a call out and an
    INTERNAL child too, so traces_link names no entry and the tab lists them all."""
    slo = await _slo(SloType.AVAILABILITY, "sync-ledger")
    start = floor_to(clock.at, QUARTER) - 4 * QUARTER
    spans = [
        _span(start + i * 50 * SECOND + 3 * SECOND, operation="sync-ledger", kind=kind, parent=parent, error=i % 2 == 0)
        for i, (kind, parent) in enumerate([("CLIENT", ""), ("INTERNAL", "p"), ("PRODUCER", "p")] * 5)
    ]
    await store.write_spans(get_tenant_id(), [*spans, _span(start + 20 * SECOND)])
    chart = await _chart(client, slo, "now-24h")

    data = await _bad_requests(client, slo, _pin(chart, _index(chart, start)), limit=100)

    assert data["traces_link"]["entry"] is None
    assert sorted(_ids(data["spans"])) == sorted(span.span_id for span in spans if span.is_error)
    assert _ids(await _open_in_traces(client, data["traces_link"], 100)) == _ids(data["spans"])


# --- the filters ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", LISTS)
async def test_an_operation_and_the_requests_it_served(client, store, path):
    """operation= keeps one operation of the service, entry=served what a served key counts, and together the
    operation's served requests. Without them the list is the whole service's, as before. Another service's
    operation of the same name, and another tenant's, are never in it."""
    ended = datetime.now(timezone.utc) - 10 * MINUTE
    pay = {
        "server": _span(ended),
        "consumer": _span(ended - SECOND, kind="CONSUMER"),
        "unknown kind": _span(ended - 2 * SECOND, kind="UNSPECIFIED"),
        "internal root": _span(ended - 3 * SECOND, kind="INTERNAL"),
        "internal child": _span(ended - 4 * SECOND, kind="INTERNAL", parent="p"),
        "call out": _span(ended - 5 * SECOND, kind="CLIENT"),
        "producer": _span(ended - 6 * SECOND, kind="PRODUCER"),
    }
    refund = {"refund served": _span(ended - 7 * SECOND, operation="refund"), "refund call out": _span(
        ended - 8 * SECOND, operation="refund", kind="CLIENT",
    )}
    await store.write_spans(get_tenant_id(), [*pay.values(), *refund.values(), _span(ended, service="accounts")])
    await store.write_spans(f"test_{uuid.uuid4().hex[:8]}", [_span(ended)])
    names = {span.span_id: name for name, span in {**pay, **refund}.items()}

    async def listed(**params) -> set[str]:
        resp = await client.get(path, params={"service_name": SERVICE, "from": "now-1h", **params})
        assert resp.status_code == 200, resp.text
        return {names[row["span_id"]] for row in resp.json()["data"]}

    served = {"server", "consumer", "unknown kind", "internal root"}
    assert await listed() == {*pay, *refund}
    assert await listed(operation=OPERATION) == set(pay)
    assert await listed(entry="served") == {*served, "refund served"}
    assert await listed(operation=OPERATION, entry="served") == served
    assert await listed(operation="refund", entry="served") == {"refund served"}
    assert await listed(operation="nothing by this name") == set()


@pytest.mark.parametrize("path", LISTS)
async def test_without_a_range_an_operations_older_requests_are_still_found(client, store, path):
    """The list with no range looks back an hour, then a day, until it has enough: newer requests of another
    operation don't fill it, since the operation is filtered in the store's read."""
    now = datetime.now(timezone.utc)
    older = _span(now - 3 * HOUR)
    await store.write_spans(get_tenant_id(), [older, *(_span(now - (2 + n) * MINUTE, operation=CART) for n in range(25))])
    resp = await client.get(path, params={"service_name": SERVICE, "operation": OPERATION, "entry": "served"})
    assert resp.status_code == 200, resp.text
    assert _ids(resp.json()["data"]) == [older.span_id]


@pytest.mark.parametrize("path", LISTS)
async def test_an_operation_without_its_service_is_a_422(client, path):
    resp = await client.get(path, params={"operation": OPERATION})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "give operation with its service_name"


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("params", [
    {"service_name": SERVICE, "entry": "all"},
    {"service_name": SERVICE, "entry": "SERVED"},
    {"service_name": SERVICE, "operation": ""},
], ids=["entry=all", "entry=SERVED", "operation="])
async def test_what_the_filters_dont_take_is_a_422(client, path, params):
    assert (await client.get(path, params=params)).status_code == 422
