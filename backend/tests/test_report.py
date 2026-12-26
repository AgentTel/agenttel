"""GET /api/report: every SLO's result over a range, built from the telemetry store.

    result ──▶ availability: met when sli ≥ target (correction windows removed)
               latency: met when the range's p99 ≤ target (correction windows kept)
               warming_up: requests, and the history starts less than 24 h before `to`
               no_data: no requests in [max(from, covered_from), to)
    days[] ──▶ each UTC day's real status, plus warming_up (the status bar's warm-up rule)
    budget_used_in_range ──▶ the range's errors ÷ the window budget at `to`
    note ──▶ the first that applies: first_span_after_range, no_requests_since,
             target_changed / window_changed, first_span, no_requests_after, created_in_range
    reads ──▶ 8 storage calls and 6 telemetry-store calls, whatever the number of SLOs
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import (
    CorrectionWindow,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
)
from agenttel_server.models.telemetry_store import RetentionSettings, SpanRecord
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.report import build_report
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError
from agenttel_server.platform.telemetry_store.series import ceil_to, floor_to
from agenttel_server.platform.time_range import TimeRange, parse_time_range
from tests.sli_traffic import OPERATION, write_history, write_traffic

MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


async def _service(
    name: str | None = None, *, first_seen: datetime | None = None, last_seen: datetime | None = None,
) -> str:
    name = name or f"svc-{uuid.uuid4().hex[:8]}"
    now = _now()
    await storage.save_service(Service(
        name=name, tier="critical", first_seen=first_seen or now - timedelta(days=60), last_seen=last_seen or now,
    ))
    return name


async def _operation(service: str, operation: str = OPERATION, *, last_seen: datetime) -> None:
    await storage.save_operation(Operation(name=operation, service_name=service, last_seen=last_seen))


async def _slo(
    service: str,
    slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
    *,
    operation: str | None = OPERATION,
    created_at: datetime | None = None,
    window_days: int = 30,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{slo_type.value}", service_name=service, operation_name=operation,
        slo_type=slo_type, target=target, window_days=window_days,
        created_at=created_at or _now() - timedelta(days=60),
    )
    await storage.save_slo(slo)
    return slo


async def _report(client: AsyncClient, start: datetime | None = None, end: datetime | None = None, **params) -> dict:
    if start is not None:
        params["from"] = _iso(start)
    if end is not None:
        params["to"] = _iso(end)
    response = await client.get("/api/report", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _row(data: dict, slo: SloDefinition) -> dict:
    return next(r for r in data["slos"] if r["slo_id"] == slo.id)


def _day(data: dict, row: dict, when: datetime) -> dict:
    return row["days"][data["days"].index(when.date().isoformat())]


# --- 1. availability ------------------------------------------------------------------------------


async def test_an_sli_at_the_target_is_met_and_just_under_it_is_missed(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    service = await _service()
    at_target = await _slo(service, operation="GET /a")
    under = await _slo(service, operation="GET /b")
    for operation in ("GET /a", "GET /b"):  # past warming up, which counts from each one's first request
        await write_history(memory_telemetry_store, service, operation)
    await write_traffic(memory_telemetry_store, service, "GET /a", requests=1000, errors=1, at=to - 3 * HOUR)
    await write_traffic(memory_telemetry_store, service, "GET /b", requests=1000, errors=1.001, at=to - 3 * HOUR)

    data = await _report(client, to - DAY, to)

    met, missed = _row(data, at_target), _row(data, under)
    assert (met["result"], met["sli"], met["requests"], met["errors"]) == ("met", 0.999, 1000, 1)
    assert (missed["result"], missed["sli"]) == ("missed", 0.998999)
    assert met["p99_ms"] is None and "hours_over_target" not in met and "hours_measured" not in met
    assert (met["objective"], met["statement"], met["statement_short"], met["bad"]) == (
        0.999, "99.9% availability", "99.9%", 1,
    )


async def test_correction_windows_leave_the_sli_and_the_budget_used_but_not_the_days(
    client: AsyncClient, memory_telemetry_store,
):
    to = floor_to(_now(), HOUR)
    service = await _service()
    slo = await _slo(service, target=0.99, window_days=7)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5, at=to - 2 * DAY)
    outage = to - DAY
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=500, at=outage)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=outage - HOUR, end=outage + HOUR, reason="planned failover",
    ))

    data = await _report(client, to - 7 * DAY, to)

    row = _row(data, slo)
    assert (row["requests"], row["errors"], row["sli"], row["result"]) == (1000, 5, 0.995, "met")
    assert row["budget_used_in_range"] == 0.5  # 5 ÷ (1% of the window's 1,000 requests)
    assert _day(data, row, outage)["status"] == "breached"  # days[] keep correction windows


# --- 2. latency -----------------------------------------------------------------------------------


async def test_latency_is_met_by_the_share_under_its_threshold(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    service = await _service()
    slo = await _slo(service, SloType.LATENCY, 300.0)
    slow_slo = await _slo(service, SloType.LATENCY, 300.0, operation="GET /slow")
    for operation in (OPERATION, "GET /slow"):  # past warming up, which counts from each one's first request
        await write_history(memory_telemetry_store, service, operation)
    for k in range(2, 12):  # ten good hours
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, latency_ms=100.0,
                            at=to - k * HOUR + 10 * MINUTE)
    slow_hour = to - 15 * HOUR + 10 * MINUTE  # that hour's p99 is over, but 5 of 10,005 requests isn't 1 %
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=5, latency_ms=1000.0, at=slow_hour)
    await write_traffic(memory_telemetry_store, service, "GET /slow", requests=980, latency_ms=100.0, at=to - 2 * HOUR)
    await write_traffic(memory_telemetry_store, service, "GET /slow", requests=20, latency_ms=1000.0, at=to - 2 * HOUR)

    data = await _report(client, to - DAY, to)

    row = _row(data, slo)
    assert row["result"] == "met"
    assert (row["requests"], row["bad"], row["errors"]) == (10_005, 5, None)
    assert row["sli"] == pytest.approx(1 - 5 / 10_005, abs=1e-6)
    assert row["budget_used_in_range"] == pytest.approx(5 / (10_005 * 0.01), abs=1e-4)
    assert row["p99_ms"] == pytest.approx(100.0, rel=0.025)
    assert (row["objective"], row["threshold_ms"], row["statement_short"]) == (0.99, 300.0, "99% under 300 ms")
    assert "hours_over_target" not in row and "hours_measured" not in row
    slow = _row(data, slow_slo)
    assert slow["result"] == "missed"
    assert slow["sli"] == 0.98
    assert slow["p99_ms"] == pytest.approx(1000.0, rel=0.025)

    # A correction window over the slow hour takes its slow requests out; a p99 can't be recomputed.
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=slow_hour - 30 * MINUTE, end=slow_hour + 30 * MINUTE,
        reason="load test",
    ))
    again = _row(await _report(client, to - DAY, to), slo)
    assert (again["result"], again["requests"], again["bad"], again["sli"]) == ("met", 10_000, 0, 1.0)
    assert again["p99_ms"] == row["p99_ms"]


# --- 3. warming up --------------------------------------------------------------------------------


async def test_a_first_span_within_a_day_of_to_is_warming_up_and_not_counted(
    client: AsyncClient, memory_telemetry_store,
):
    to = floor_to(_now(), HOUR)
    service = await _service(first_seen=to - 10 * HOUR)
    slo = await _slo(service, created_at=to - 9 * HOUR)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=to - 5 * HOUR)

    data = await _report(client, to - DAY, to)

    row = _row(data, slo)
    assert row["result"] == "warming_up"
    assert data["summary"]["not_counted"] == [{"slo_id": slo.id, "reason": "warming_up"}]
    assert data["summary"]["met"] == data["summary"]["missed"] == 0
    assert _day(data, row, to - 5 * HOUR) == {"status": "healthy", "warming_up": True}
    assert row["note"] == {"code": "first_span", "at": _iso(to - 10 * HOUR)}


async def test_a_past_range_ending_a_day_after_the_history_start_is_measured(
    client: AsyncClient, memory_telemetry_store,
):
    first = floor_to(_now(), DAY) - 5 * DAY + 6 * HOUR
    service = await _service(first_seen=first)
    slo = await _slo(service, created_at=first)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=first + HOUR)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=first + 49 * HOUR)

    data = await _report(client, first - DAY, first + 50 * HOUR)

    row = _row(data, slo)
    assert row["result"] == "met"  # the warm-up hours are measured too
    assert [d["warming_up"] for d in row["days"]] == [False, True, False, False]
    assert [d["status"] for d in row["days"]] == ["no_data", "healthy", "no_data", "healthy"]


async def test_after_a_store_switch_warm_up_follows_the_saved_budget_not_the_range(
    client: AsyncClient, memory_telemetry_store,
):
    today = floor_to(_now(), DAY)
    switch = today - 5 * DAY + 6 * HOUR
    memory_telemetry_store._horizon = switch  # the store's history starts here
    service = await _service()
    slo = await _slo(service)
    # Saved over the window ending now, the budget covers its whole window.
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.9, burn_rate=0.1, status="healthy", status_reason="within_target",
    ))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=switch + 2 * HOUR)

    data = await _report(client, switch - 12 * HOUR, switch + 10 * HOUR)

    assert _time(data["covered_from"]) == switch
    row = _row(data, slo)
    assert row["result"] == "met"  # by the range's coverage it would read warming_up
    bar = (await client.get(f"/api/services/{service}/status-history", params={
        "from": _iso(today - 10 * DAY), "to": _iso(today), "slices": 10,
    })).json()["data"]["segments"]
    by_day = {seg["start"][:10]: seg["status"] for seg in bar}
    for day, found in zip(data["days"], row["days"], strict=True):
        assert by_day[day] == ("warming_up" if found["warming_up"] else found["status"]), day
    assert [d["status"] for d in row["days"]] == ["no_data", "healthy"]


async def test_retention_doesnt_warm_a_long_lived_service_up(client: AsyncClient, memory_telemetry_store):
    start = floor_to(_now(), HOUR) - 10 * HOUR
    memory_telemetry_store._horizon = start
    service = await _service()
    availability = await _slo(service)
    latency = await _slo(service, SloType.LATENCY, 300.0)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=_now() - 5 * HOUR)

    data = await _report(client)

    assert _time(data["covered_from"]) == start
    assert _row(data, availability)["result"] == "met"
    assert _row(data, latency)["result"] == "met"


async def test_a_store_switched_to_lately_warms_up(client: AsyncClient, memory_telemetry_store):
    memory_telemetry_store._started_at = floor_to(_now(), HOUR) - 10 * HOUR
    service = await _service()
    availability = await _slo(service)
    latency = await _slo(service, SloType.LATENCY, 300.0)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=_now() - 5 * HOUR)

    data = await _report(client)

    assert _row(data, availability)["result"] == "warming_up"
    assert _row(data, latency)["result"] == "warming_up"


# --- 4. notes -------------------------------------------------------------------------------------


async def test_no_requests_in_the_range_and_a_first_span_after_it(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR) - 2 * DAY
    start = to - DAY
    late = await _service(first_seen=to + 3 * HOUR)
    late_slo = await _slo(late, created_at=to - 5 * DAY)
    gone = await _service()
    await _operation(gone, last_seen=start - 5 * HOUR)
    gone_slo = await _slo(gone)
    back = await _service()
    await _operation(back, last_seen=_now() - HOUR)  # sent again after `to`
    back_slo = await _slo(back)

    data = await _report(client, start, to)

    assert _row(data, late_slo)["result"] == "no_data"
    assert _row(data, late_slo)["note"] == {"code": "first_span_after_range", "at": _iso(to + 3 * HOUR)}
    assert late not in {s["name"] for s in data["services"]}
    assert _row(data, gone_slo)["note"] == {"code": "no_requests_since", "at": _iso(start - 5 * HOUR)}
    assert _row(data, back_slo)["note"] == {"code": "no_requests_since", "at": None}
    assert {r["result"] for r in data["slos"]} == {"no_data"}


async def test_partial_data_says_when_the_operation_stopped(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    service = await _service(last_seen=_now())  # another operation is busy
    stopped = to - 30 * HOUR + 17 * MINUTE
    await _operation(service, "GET /quiet", last_seen=stopped)
    await _operation(service, "GET /busy", last_seen=_now())
    slo = await _slo(service, operation="GET /quiet")
    await write_traffic(memory_telemetry_store, service, "GET /quiet", requests=100, at=stopped)
    await write_traffic(memory_telemetry_store, service, "GET /busy", requests=100, at=to - HOUR)

    data = await _report(client, to - 3 * DAY, to)

    # The operation's last request: not the service's, and not the end of an hour.
    assert _row(data, slo)["note"] == {"code": "no_requests_after", "at": _iso(stopped)}


async def test_an_operation_that_stopped_serving_says_when_though_its_calls_go_on(client: AsyncClient, memory_telemetry_store):
    """It served until 30 hours before `to`, and its calls out under its name went on until 2 hours
    before it, so the operation's last span is in the range and recent. Its SLO counts only what it
    served, and so does the note: the start of the last hour it served, where it said nothing."""
    to = floor_to(_now(), HOUR)
    service = await _service()
    served, called = to - 30 * HOUR + 17 * MINUTE, to - 2 * HOUR + 5 * MINUTE
    await _operation(service, last_seen=called)
    slo = await _slo(service)

    def span(end: datetime, kind: str, weight: float) -> SpanRecord:
        return SpanRecord(
            trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="p", service_name=service,
            operation_name=OPERATION, span_kind=kind, start_time=end, end_time=end, duration_ms=10.0, sample_weight=weight,
        )

    await memory_telemetry_store.write_spans(get_tenant_id(), [
        span(served, "SERVER", 100.0), span(to - 20 * HOUR, "CLIENT", 50.0), span(called, "CLIENT", 50.0),
    ])

    data = await _report(client, to - 3 * DAY, to)

    row = _row(data, slo)
    assert (row["requests"], row["result"]) == (100, "met")
    assert row["note"] == {"code": "no_requests_after", "at": _iso(to - 30 * HOUR)}


def _span(service: str, end: datetime, kind: str, weight: float = 1.0) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="p", service_name=service,
        operation_name=OPERATION, span_kind=kind, start_time=end, end_time=end, duration_ms=10.0, sample_weight=weight,
    )


@pytest.mark.parametrize(("seen_after", "noted_at"), [
    (timedelta(seconds=2), "last_seen"),  # ingest saw its last span 5 s after it ended, past the hour
    (timedelta(seconds=40), "the hour"),  # past a few seconds' slack: a later span, its SLI left it out
])
async def test_no_requests_after_gives_last_seen_a_few_seconds_past_the_last_hour_counted(
    seen_after, noted_at, client: AsyncClient, memory_telemetry_store,
):
    """A server operation's last request at 03:59:57 of its hour. Its last_seen, ingest's wall clock when
    it first saw a span, can be a few seconds later, in the next hour: that's still its last request, to
    the second, as it always was. Further on, it's a span its SLI didn't count, so the hour's start."""
    to = floor_to(_now(), HOUR)
    hour = to - 31 * HOUR
    service = await _service()
    last_seen = hour + HOUR + seen_after
    await _operation(service, last_seen=last_seen)
    slo = await _slo(service)
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(service, hour + HOUR - timedelta(seconds=3), "SERVER", 100.0)])

    data = await _report(client, to - 3 * DAY, to)

    assert _row(data, slo)["note"] == {"code": "no_requests_after", "at": _iso(last_seen if noted_at == "last_seen" else hour)}


async def test_status_now_says_when_an_operation_that_stopped_serving_last_served(client: AsyncClient, memory_telemetry_store):
    """It served 30 hours ago and its calls out go on: from a day after, its row says it served nothing
    since the end of the last hour its SLI counted, not since its last call, nor since the start of that
    hour, when its last request may have come later in it. One serving now, and one gone quiet
    altogether, say nothing new."""
    now = _now()
    service = await _service()
    await _operation(service, last_seen=now - 10 * MINUTE)
    slo = await _slo(service)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(service, now - 30 * HOUR, "SERVER", 100.0), _span(service, now - 10 * MINUTE, "CLIENT", 50.0),
    ])
    serving, quiet = await _service(), await _service()
    await _operation(serving, last_seen=now - 10 * MINUTE)
    await _operation(quiet, last_seen=now - 30 * HOUR)
    serving_slo, quiet_slo = await _slo(serving), await _slo(quiet)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(serving, now - 30 * HOUR, "SERVER", 100.0), _span(serving, now - 10 * MINUTE, "SERVER", 10.0),
        _span(quiet, now - 30 * HOUR, "SERVER", 100.0),
    ])

    data = await _report(client, now - 3 * DAY, now)

    row = _row(data, slo)
    assert (row["stopped_serving"], row["last_served"], row["quiet_since"]) == (True, _iso(floor_to(now - 30 * HOUR, HOUR) + HOUR), None)
    assert (_row(data, serving_slo)["stopped_serving"], _row(data, serving_slo)["last_served"]) == (False, None)
    quiet_row = _row(data, quiet_slo)
    assert (quiet_row["stopped_serving"], _time(quiet_row["quiet_since"])) == (False, now - 30 * HOUR)


async def test_status_now_says_it_served_none_without_a_date_when_the_store_cant_say_when(
    client: AsyncClient, memory_telemetry_store,
):
    """What it served is in the part hour where what the store holds begins, 10 days back, read in whole
    hours: it decides what the SLO counts, but no whole hour of it can be read, so there's no date to give."""
    now = _now()
    memory_telemetry_store._horizon = floor_to(now - 10 * DAY, HOUR) + 20 * MINUTE
    service = await _service()
    await _operation(service, last_seen=now - 10 * MINUTE)
    slo = await _slo(service)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(service, memory_telemetry_store._horizon + 5 * MINUTE, "SERVER", 100.0), _span(service, now - 10 * MINUTE, "CLIENT", 50.0),
    ])

    data = await _report(client, now - 3 * DAY, now)

    row = _row(data, slo)
    assert (row["stopped_serving"], row["last_served"]) == (True, None)


async def test_an_operation_that_sent_again_after_to_gets_its_last_hour_in_the_range(
    client: AsyncClient, memory_telemetry_store,
):
    to = floor_to(_now(), HOUR) - DAY
    service = await _service()
    await _operation(service, last_seen=_now() - HOUR)
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=to - 40 * HOUR + 20 * MINUTE)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=_now() - HOUR)

    data = await _report(client, to - 3 * DAY, to)

    assert _row(data, slo)["note"] == {"code": "no_requests_after", "at": _iso(to - 40 * HOUR)}


async def test_a_service_wide_slo_reads_the_services_last_request(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    stopped = to - 30 * HOUR + 5 * MINUTE
    service = await _service(last_seen=stopped)
    slo = await _slo(service, operation=None)
    await write_traffic(memory_telemetry_store, service, "GET /any", requests=100, at=stopped)

    data = await _report(client, to - 3 * DAY, to)

    row = _row(data, slo)
    assert row["operation"] is None and row["requests"] == 100
    assert row["note"] == {"code": "no_requests_after", "at": _iso(stopped)}


# --- 5. covered_from ------------------------------------------------------------------------------


async def test_covered_from_is_the_stores_history_start_inside_the_range(client: AsyncClient, memory_telemetry_store):
    start = floor_to(_now(), HOUR) - 2 * DAY
    memory_telemetry_store._horizon = start
    service = await _service()
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=_now() - DAY)

    assert _time((await _report(client))["covered_from"]) == start
    assert (await _report(client, **{"from": "now-1d"}))["covered_from"] is None  # fully covered
    before = await _report(client, **{"from": "now-5d", "to": "now-3d"})
    assert before["covered_from"] == before["to"]  # entirely before the history
    assert _row(before, slo)["result"] == "no_data"


async def test_covered_from_needs_a_service_but_no_slo(client: AsyncClient, memory_telemetry_store):
    start = floor_to(_now(), HOUR) - 2 * DAY
    memory_telemetry_store._horizon = start
    await _service()

    data = await _report(client)

    assert _time(data["covered_from"]) == start
    assert data["slos"] == [] and data["summary"]["not_counted"] == []


async def test_covered_from_is_null_without_services_or_a_store_start(client: AsyncClient, memory_telemetry_store):
    assert (await _report(client))["covered_from"] is None  # a fresh install
    # The Postgres store's behaviour: no start of its own, so an install younger than the
    # range reads as covering all of it.
    await _service(first_seen=_now() - 2 * DAY)
    assert (await _report(client))["covered_from"] is None


async def test_days_before_covered_from_are_no_data(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service)
    old, recent = _now() - 4 * DAY, _now() - DAY
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=old)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=recent)
    await memory_telemetry_store.apply_retention(RetentionSettings(raw_days=2))

    data = await _report(client)

    # The default range starts 7 days before the now it was parsed with, so it's read in whole minutes:
    # the store's history starts at the first whole minute after its retention cut.
    assert _time(data["covered_from"]) == ceil_to(memory_telemetry_store._horizon, MINUTE)
    row = _row(data, slo)
    assert _day(data, row, old)["status"] == "no_data"
    assert _day(data, row, recent)["status"] == "healthy"


# --- 6. days[] ------------------------------------------------------------------------------------


async def test_days_are_the_utc_calendar_days_the_range_touches(client: AsyncClient, memory_telemetry_store):
    today = floor_to(_now(), DAY)
    service = await _service()
    slo = await _slo(service, target=0.99)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, errors=50,
                        at=today - 2 * DAY - 10 * MINUTE)  # 23:50, the day before
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=today - 2 * DAY + 10 * MINUTE)

    data = await _report(client, today - 3 * DAY + 23 * HOUR + 30 * MINUTE, today - DAY + 30 * MINUTE)

    assert data["days"] == [(today - k * DAY).date().isoformat() for k in (3, 2, 1)]
    assert [d["status"] for d in _row(data, slo)["days"]] == ["breached", "healthy", "no_data"]
    whole_days = await _report(client, today - 3 * DAY, today - DAY)
    assert whole_days["days"] == [(today - k * DAY).date().isoformat() for k in (3, 2)]


async def test_a_days_status_is_its_real_status_in_warm_up_too(client: AsyncClient, memory_telemetry_store):
    today = floor_to(_now(), DAY)
    service = await _service(first_seen=today - 2 * DAY + HOUR)
    slo = await _slo(service, target=0.99)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, errors=50,
                        at=today - 2 * DAY + 2 * HOUR)

    data = await _report(client, today - 3 * DAY, today - DAY)

    assert _day(data, _row(data, slo), today - 2 * DAY) == {"status": "breached", "warming_up": True}


async def test_warm_up_days_match_the_service_status_bar(client: AsyncClient, memory_telemetry_store):
    today = floor_to(_now(), DAY)
    service = await _service(first_seen=today - 5 * DAY + 20 * HOUR)
    slo = await _slo(service, target=0.99, created_at=today - 9 * DAY)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.8, burn_rate=0.3, status="healthy"))
    for at, errors in ((today - 5 * DAY + 21 * HOUR, 0), (today - 4 * DAY + 12 * HOUR, 5),
                       (today - 3 * DAY + 12 * HOUR, 50), (today - 2 * DAY + 12 * HOUR, 0)):
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, errors=errors, at=at)

    data = await _report(client, today - 6 * DAY, today)
    bar = (await client.get(f"/api/services/{service}/status-history", params={
        "from": _iso(today - 10 * DAY), "to": _iso(today), "slices": 10,
    })).json()["data"]["segments"]

    by_day = {seg["start"][:10]: seg["status"] for seg in bar}
    row = _row(data, slo)
    for day, found in zip(data["days"], row["days"], strict=True):
        assert by_day[day] == ("warming_up" if found["warming_up"] else found["status"]), day
    warm = [day for day, found in zip(data["days"], row["days"], strict=True) if found["warming_up"]]
    assert warm == [(today - k * DAY).date().isoformat() for k in (5, 4)]


# --- 7. budget_used_in_range ----------------------------------------------------------------------


async def _measured(slo: SloDefinition) -> SloBudget:
    """The budget as the SLO agent saves it, now."""
    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget
    await storage.save_slo_budget(budget)
    return budget


async def test_budget_used_and_budget_left_add_up_when_the_range_holds_the_window(
    client: AsyncClient, memory_telemetry_store,
):
    service = await _service()
    slo = await _slo(service, target=0.99)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=4, at=_now() - 2 * DAY)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=2, at=_now() - DAY)
    await _measured(slo)

    row = _row(await _report(client), slo)

    assert row["budget_used_in_range"] == pytest.approx(0.3)
    assert min(row["budget_used_in_range"], 1) == pytest.approx(1 - row["budget_left_now"], abs=1e-4)


async def test_an_overspent_budget_reads_over_one_against_nothing_left(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service, target=0.99)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=50, at=_now() - DAY)
    await _measured(slo)

    row = _row(await _report(client), slo)

    assert row["budget_used_in_range"] == pytest.approx(5.0)
    assert row["budget_left_now"] == 0 and row["result"] == "missed" and row["status_now"] == "breached"


async def test_a_range_longer_than_the_window_counts_only_its_last_window(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    service = await _service()
    slo = await _slo(service, target=0.99, window_days=7)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=3, at=to - 3 * DAY)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=100, at=to - 20 * DAY)

    long = _row(await _report(client, to - 90 * DAY, to), slo)
    week = _row(await _report(client, to - 7 * DAY, to), slo)

    assert long["budget_used_in_range"] == week["budget_used_in_range"] == pytest.approx(0.3)
    assert long["result"] == "missed"  # the result is still over the whole range


async def test_a_short_range_spends_less_than_the_window_has(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service, target=0.99)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5, at=_now() - 20 * DAY)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=1, at=_now() - 2 * DAY)
    await _measured(slo)

    row = _row(await _report(client), slo)

    assert row["budget_used_in_range"] == pytest.approx(0.05)
    assert row["budget_used_in_range"] < 1 - row["budget_left_now"]


# --- 8. creation and edits ------------------------------------------------------------------------


async def test_an_slo_created_inside_the_range_is_measured_over_all_of_it(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR)
    service = await _service()
    created = to - DAY
    slo = await _slo(service, created_at=created)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=10, at=to - 3 * DAY)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=to - 2 * HOUR)

    row = _row(await _report(client, to - 5 * DAY, to), slo)

    assert row["result"] == "missed"  # errors from before it existed count
    assert row["note"] == {"code": "created_in_range", "at": _iso(created)}


async def test_an_slo_created_after_to_is_left_out(client: AsyncClient, memory_telemetry_store):
    to = floor_to(_now(), HOUR) - DAY
    service = await _service()
    await _slo(service, created_at=_now())  # after `to`
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=to - DAY)

    data = await _report(client, to - 3 * DAY, to)

    assert data["slos"] == [] and data["summary"]["slos"] == 0
    [row] = data["services"]
    assert row["slo_results"] == {"met": 0, "missed": 0, "warming_up": 0, "no_data": 0}


async def _edits(action_type: str) -> list:
    page = await storage.query_audit_entries(AuditQuery(action_types=(action_type,)), limit=10)
    return sorted(page.entries, key=lambda e: e.timestamp)


async def test_two_target_edits_note_the_target_the_range_started_with(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=_now() - HOUR)
    for target in (0.995, 0.99):
        response = await client.patch(f"/api/slos/{slo.id}", json={"target": target, "reason": "looser for now"})
        assert response.status_code == 200, response.text

    row = _row(await _report(client), slo)

    first = (await _edits("slo_target_edited"))[0]
    assert row["target"] == 0.99  # measured against today's target
    assert row["note"] == {"code": "target_changed", "at": _iso(first.timestamp), "previous_target": 0.999}


async def test_an_agent_edit_through_the_gate_carries_the_previous_target(
    client: AsyncClient, memory_telemetry_store, monkeypatch,
):
    from types import SimpleNamespace

    from agenttel_server.agents.slo import actions as slo_actions  # noqa: F401  (registers the handler)
    from agenttel_server.platform.actions import execute_or_propose
    from agenttel_server.platform.policy import policy_engine

    monkeypatch.setattr(policy_engine, "evaluate_full", lambda *a, **k: SimpleNamespace(decision="auto-approve"))
    service = await _service()
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=_now() - HOUR)

    out = await execute_or_propose(
        "adjust_slo_target", "slo-agent", {"slo_id": slo.id, "new_target": 0.995, "service": service},
        "Adjust SLO target to 0.995", "high", ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent"),
        service=service,
    )
    assert out["executed"] is True

    [run] = await _edits("adjust_slo_target")
    row = _row(await _report(client), slo)
    assert row["note"] == {"code": "target_changed", "at": _iso(run.timestamp), "previous_target": 0.999}


async def test_a_window_only_edit_notes_the_previous_window(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=_now() - HOUR)
    response = await client.patch(
        f"/api/slos/{slo.id}", json={"target": 0.999, "reason": "a week suits this", "window_days": 7},
    )
    assert response.status_code == 200, response.text

    [edit] = await _edits("slo_target_edited")
    row = _row(await _report(client), slo)
    assert row["window_days"] == 7
    assert row["note"] == {"code": "window_changed", "at": _iso(edit.timestamp), "previous_window_days": 30}


# --- 9-11. the summary, the budget fields, quiet_since ----------------------------------------------


def _proposal(service: str, operation: str, slo_type: SloType, status: str, created_at: datetime, agent: str):
    return SloProposal(
        id=str(uuid.uuid4()), agent_id=agent, service_name=service, operation_name=operation, slo_type=slo_type,
        proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 300.0, reasoning="r",
        observed_baseline=0.9995, headroom_pct=5.0, status=status, created_at=created_at,
    )


async def test_the_summary_adds_up(client: AsyncClient, memory_telemetry_store):
    now = _now()
    busy, fresh = await _service(), await _service(first_seen=now - 5 * HOUR)
    met, missed, quiet = [await _slo(busy, operation=op) for op in ("GET /a", "GET /b", "GET /c")]
    warming = await _slo(fresh)
    await write_traffic(memory_telemetry_store, busy, "GET /a", requests=1000, at=now - DAY)
    await write_traffic(memory_telemetry_store, busy, "GET /b", requests=1000, errors=10, at=now - DAY)
    await write_traffic(memory_telemetry_store, fresh, OPERATION, requests=1000, at=now - HOUR)
    for service, operation, slo_type, status, created, agent in (
        ("checkout", "POST /cart", SloType.AVAILABILITY, "pending", now - DAY, "slo-agent"),
        ("checkout", "POST /cart", SloType.AVAILABILITY, "pending", now - DAY, "custom-agent"),  # the same SLO
        ("api", "GET /items", SloType.LATENCY, "pending", now - 30 * DAY, "slo-agent"),  # waiting, made earlier
        ("api", "GET /items", SloType.AVAILABILITY, "approved", now - 2 * DAY, "slo-agent"),
        ("api", "GET /x", SloType.AVAILABILITY, "snoozed", now - 2 * DAY, "slo-agent"),
        ("api", "GET /y", SloType.AVAILABILITY, "rejected", now - 2 * DAY, "slo-agent"),
        ("api", "GET /z", SloType.AVAILABILITY, "approved", now - 30 * DAY, "slo-agent"),  # neither
    ):
        await storage.save_slo_proposal(_proposal(service, operation, slo_type, status, created, agent))
    for status in (ApprovalStatus.PENDING, ApprovalStatus.PENDING, ApprovalStatus.APPROVED):
        await storage.save_approval(ApprovalRequest(
            id=str(uuid.uuid4()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()),
            action_type="enforce_deploy_freeze", description="Freeze", reasoning="r", status=status,
        ))

    data = await _report(client)
    summary = data["summary"]

    assert (summary["slos"], summary["met"], summary["missed"]) == (4, 1, 1)
    assert summary["not_counted"] == [{"slo_id": warming.id, "reason": "warming_up"},
                                      {"slo_id": quiet.id, "reason": "no_data"}]
    assert summary["met"] + summary["missed"] + len(summary["not_counted"]) == summary["slos"]
    assert [r["slo_id"] for r in data["slos"]] == [missed.id, warming.id, quiet.id, met.id]
    assert summary["proposals"] == {"made": 5, "accepted": 1, "waiting": 2, "snoozed": 1, "dismissed": 1}
    cohort = summary["proposals"]
    assert cohort["made"] == cohort["accepted"] + cohort["waiting"] + cohort["snoozed"] + cohort["dismissed"]
    assert summary["pending_proposal_subjects"] == [
        {"service": "api", "operation": "GET /items", "type": "latency", "count": 1},
        {"service": "checkout", "operation": "POST /cart", "type": "availability", "count": 2},
    ]
    assert summary["pending_proposals"] == sum(s["count"] for s in summary["pending_proposal_subjects"]) == 3
    assert summary["pending_approvals"] == 2
    assert summary["services"] == len(data["services"]) == 2
    results = {s["name"]: s["slo_results"] for s in data["services"]}
    assert results[busy] == {"met": 1, "missed": 1, "warming_up": 0, "no_data": 1}
    assert results[fresh] == {"met": 0, "missed": 0, "warming_up": 1, "no_data": 0}


async def test_budget_fields_come_from_the_saved_budget(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    latency = await _slo(service, SloType.LATENCY, 300.0)
    availability = await _slo(service, operation="GET /a")
    quiet = await _slo(service, operation="GET /b")
    unmeasured = await _slo(service, operation="GET /c")
    since = _now() - 2 * HOUR
    await storage.save_slo_budget(SloBudget(
        slo_id=latency.id, budget_remaining=0.0, burn_rate=2.13, p99_ms=640.0, status="breached",
        status_reason="budget_spent", status_since=since,
    ))
    await storage.save_slo_budget(SloBudget(
        slo_id=availability.id, budget_remaining=0.1423, burn_rate=6.4, status="at_risk", status_reason="alert_firing",
    ))
    await storage.save_slo_budget(SloBudget(
        slo_id=quiet.id, budget_remaining=1.0, burn_rate=0.0, has_data=False, status="no_data",
        status_reason="no_requests",
    ))

    data = await _report(client)

    row = _row(data, latency)
    assert (row["budget_left_now"], row["burn_rate_now"], row["p99_ms_now"]) == (0.0, 2.13, 640.0)
    assert (row["status_now"], row["status_reason"], _time(row["status_since"])) == ("breached", "budget_spent", since)
    row = _row(data, availability)
    assert (row["budget_left_now"], row["burn_rate_now"], row["p99_ms_now"]) == (0.1423, 6.4, None)
    assert (row["status_now"], row["status_reason"]) == ("at_risk", "alert_firing")
    row = _row(data, quiet)
    assert (row["status_now"], row["budget_left_now"], row["burn_rate_now"]) == ("no_data", None, None)
    row = _row(data, unmeasured)
    assert (row["status_now"], row["budget_left_now"], row["status_since"]) == ("no_data", None, None)


async def test_a_rows_budget_left_now_carries_where_its_history_starts(client: AsyncClient, memory_telemetry_store):
    """The budget cell says its span when that's shorter than the window, from the saved budget's covered_from, as
    the SLOs list's does; a budget over the whole window, or with no requests, has none."""
    service = await _service()
    short = await _slo(service, operation="GET /a")
    whole = await _slo(service, operation="GET /b")
    quiet = await _slo(service, operation="GET /c")
    start = _now() - timedelta(hours=26.4)
    await storage.save_slo_budget(SloBudget(slo_id=short.id, budget_remaining=0.177, burn_rate=1.0, covered_from=start))
    await storage.save_slo_budget(SloBudget(slo_id=whole.id, budget_remaining=0.9, burn_rate=0.1))
    await storage.save_slo_budget(SloBudget(
        slo_id=quiet.id, budget_remaining=1.0, burn_rate=0.0, has_data=False, covered_from=start, status="no_data",
    ))

    data = await _report(client)

    assert _time(_row(data, short)["budget_covered_from"]) == start
    assert _row(data, whole)["budget_covered_from"] is None
    assert _row(data, quiet)["budget_covered_from"] is None


async def test_quiet_since_is_the_last_request_a_day_or_more_ago(client: AsyncClient, memory_telemetry_store):
    now = _now()
    stopped, recent = now - 25 * HOUR, now - 23 * HOUR
    quiet_service = await _service(last_seen=stopped)
    await _operation(quiet_service, last_seen=stopped)
    quiet = await _slo(quiet_service)
    await storage.save_slo_budget(SloBudget(slo_id=quiet.id, budget_remaining=0.9, burn_rate=0.0, status="healthy"))
    await write_traffic(memory_telemetry_store, quiet_service, OPERATION, requests=100, at=stopped)
    busy_service = await _service(last_seen=recent)
    await _operation(busy_service, last_seen=recent)
    busy = await _slo(busy_service)

    data = await _report(client)

    row = _row(data, quiet)
    assert _time(row["quiet_since"]) == stopped
    assert row["status_now"] == "healthy"  # its window still has requests: the status holds
    assert _row(data, busy)["quiet_since"] is None
    rows = {s["name"]: s for s in data["services"]}
    assert _time(rows[quiet_service]["quiet_since"]) == stopped
    assert rows[busy_service]["quiet_since"] is None


# --- 12. services[] -------------------------------------------------------------------------------


async def test_service_rows_are_about_now_even_with_an_slo_created_after_to(
    client: AsyncClient, memory_telemetry_store,
):
    to = floor_to(_now(), HOUR) - DAY
    service = await _service()
    slo = await _slo(service, created_at=_now())  # after `to`
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.1, burn_rate=2.0, status="at_risk"))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1200, errors=12, at=to - DAY)
    params = {"from": _iso(to - 3 * DAY), "to": _iso(to)}

    data = await _report(client, **params)
    [listed] = [s for s in (await client.get("/api/services", params=params)).json()["data"] if s["name"] == service]

    [row] = data["services"]
    assert data["slos"] == []
    assert row["slo_counts"] == {"at_risk": 1} and row["status"] == "at_risk"
    assert row["slo_results"] == {"met": 0, "missed": 0, "warming_up": 0, "no_data": 0}
    for field in ("name", "status", "status_since", "from", "to", "window", "requests_per_second", "error_rate",
                  "p50_ms", "p99_ms", "slo_counts", "pending_proposals", "last_seen", "first_seen"):
        assert row[field] == listed[field], field
    assert "health_score" not in row and "health_components" not in row


async def test_services_are_ordered_worst_first_then_by_name(client: AsyncClient, memory_telemetry_store):
    names = {}
    for name, remaining in (("b-healthy", 0.9), ("a-healthy", 0.9), ("z-breached", 0.0), ("m-no-slo", None)):
        names[name] = await _service(f"{name}-{uuid.uuid4().hex[:4]}")
        if remaining is not None:
            slo = await _slo(names[name])
            await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=0.1))

    data = await _report(client)

    assert [s["name"] for s in data["services"]] == [
        names["z-breached"], names["a-healthy"], names["b-healthy"], names["m-no-slo"],
    ]


# --- 13. ranges -----------------------------------------------------------------------------------


# The shared parser's refusals; GET /api/audit/summary takes the same (tests/test_audit_summary.py).
BAD_RANGES = (
    {"from": "now-91d"},  # over 90 days
    {"from": "now-1h", "to": "2999-01-01T00:00:00Z"},  # a future `to`
    {"from": "now-1h", "to": "now-2h"},  # from after to
    {"from": "now-1h", "to": "now-1h"},  # from equal to to
    {"window": "1h", "from": "now-2h"},  # window with from
    {"window": "2h"},  # not a window
    {"from": "yesterday"},
)


@pytest.mark.parametrize("params", BAD_RANGES)
async def test_bad_ranges_are_the_shared_parsers_422s(client: AsyncClient, params: dict):
    assert (await client.get("/api/report", params=params)).status_code == 422


async def test_the_default_range_is_the_last_7_days(client: AsyncClient):
    default = await _report(client)
    assert _time(default["to"]) - _time(default["from"]) == 7 * DAY
    assert _now() - _time(default["to"]) < timedelta(minutes=1)
    to = floor_to(_now(), HOUR) - DAY
    only_to = await _report(client, end=to)
    assert (_time(only_to["from"]), _time(only_to["to"])) == (to - 7 * DAY, to)


async def test_a_fresh_install_gets_an_empty_report(client: AsyncClient, memory_telemetry_store):
    memory_telemetry_store.available = False  # nothing to read, so the store isn't asked

    data = await _report(client)

    assert (data["slos"], data["services"], data["covered_from"]) == ([], [], None)
    assert data["summary"]["slos"] == data["summary"]["services"] == 0
    day, days = floor_to(_time(data["from"]), DAY), []
    while day < _time(data["to"]):  # 8 UTC days, or 7 when now is exactly midnight
        days.append(day.date().isoformat())
        day += DAY
    assert data["days"] == days


async def test_an_unavailable_store_is_503_with_or_without_slos(client: AsyncClient, memory_telemetry_store):
    memory_telemetry_store.available = False
    service = await _service()  # services and no SLOs: the services read can't answer
    response = await client.get("/api/report")
    assert (response.status_code, response.json()["detail"]) == (503, "The telemetry store isn't answering.")

    await _slo(service)
    assert (await client.get("/api/report")).status_code == 503


async def test_a_read_the_store_refuses_as_too_costly_is_the_query_limits_422(
    client: AsyncClient, memory_telemetry_store, monkeypatch,
):
    """The 503 is sent only when the store doesn't answer: a read it refuses as too costly gets the query limit's
    own 422, as on every route."""
    service = await _service()
    await _seed_slos(memory_telemetry_store, service, 1)

    async def too_costly(*_a, **_k):
        raise TelemetryQueryLimitError("too costly")

    for name in ("sli_window", "sli_series", "sli_last_bucket"):
        monkeypatch.setattr(memory_telemetry_store, name, too_costly)

    response = await client.get("/api/report")

    assert (response.status_code, response.json()) == (422, {
        "data": None, "error": "Query too expensive for the telemetry store; narrow the time range or filters",
    })


# --- 14-15. reads only, and no N+1 --------------------------------------------------------------


async def test_the_report_writes_nothing(client: AsyncClient, memory_telemetry_store, _pg_storage, monkeypatch):
    service = await _service()
    slo = await _slo(service)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.9, burn_rate=0.1))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, at=_now() - HOUR)

    async def no_writes(*args, **kwargs):
        raise AssertionError("a read wrote")

    for name in ("record_service_statuses", "save_slo_budget", "save_audit_entry", "save_service"):
        monkeypatch.setattr(_pg_storage, name, no_writes)
    assert (await client.get("/api/report")).status_code == 200


async def _seed_slos(store, service: str, count: int, start: int = 0) -> None:
    for k in range(start, start + count):
        await _slo(service, operation=f"GET /op{k}")
        await write_traffic(store, service, f"GET /op{k}", requests=100, errors=k % 3, at=_now() - DAY)


async def test_store_reads_dont_grow_with_the_slos(client: AsyncClient, memory_telemetry_store, monkeypatch):
    calls: dict[str, int] = {"sli_window": 0, "sli_series": 0, "sli_last_bucket": 0}
    for name in calls:
        original = getattr(memory_telemetry_store, name)

        def counting(original=original, name=name):
            async def call(*args, **kwargs):
                calls[name] += 1
                return await original(*args, **kwargs)
            return call

        monkeypatch.setattr(memory_telemetry_store, name, counting())
    service = await _service()

    await _seed_slos(memory_telemetry_store, service, 1)
    await _report(client)
    one = dict(calls)
    await _seed_slos(memory_telemetry_store, service, 49, start=1)
    await _report(client)
    fifty = {name: calls[name] - one[name] for name in calls}

    # R1, R4 (the 30-day window and the last hour) and R5; R3; R2.
    assert one == fifty == {"sli_window": 4, "sli_series": 1, "sli_last_bucket": 1}


async def test_the_last_hour_with_requests_builds_no_hourly_buckets(client: AsyncClient, memory_telemetry_store, monkeypatch):
    service = await _service()
    await _seed_slos(memory_telemetry_store, service, 1)
    steps = []
    real = memory_telemetry_store.sli_series

    async def series(tenant, keys, start, end, step, **kwargs):
        steps.append(step)
        return await real(tenant, keys, start, end, step, **kwargs)

    monkeypatch.setattr(memory_telemetry_store, "sli_series", series)
    await _report(client)

    assert steps == [timedelta(days=1)]  # R3 alone


async def test_only_so_many_reports_build_at_once_and_the_rest_wait(monkeypatch):
    from agenttel_server.platform import report as report_module

    building, most = 0, 0
    release = asyncio.Event()

    async def slow(time_range, *, now):
        nonlocal building, most
        building += 1
        most = max(most, building)
        await release.wait()
        building -= 1
        return "built"

    monkeypatch.setattr(report_module, "_build_report", slow)
    waiting = [asyncio.create_task(report_module.build_report(None)) for _ in range(report_module.REPORTS_AT_ONCE + 3)]
    for _ in range(5):
        await asyncio.sleep(0)
    assert building == most == report_module.REPORTS_AT_ONCE

    release.set()

    assert await asyncio.gather(*waiting) == ["built"] * len(waiting)
    assert most == report_module.REPORTS_AT_ONCE


async def test_a_hung_store_answers_503_rather_than_stacking_reports(client: AsyncClient, memory_telemetry_store, monkeypatch):
    from agenttel_server.platform import report as report_module

    service = await _service()
    await _seed_slos(memory_telemetry_store, service, 1)
    hung = asyncio.Event()

    async def hangs(*_a, **_k):
        await hung.wait()

    monkeypatch.setattr(memory_telemetry_store, "sli_window", hangs)
    monkeypatch.setattr(report_module, "REPORT_SLOT_WAIT", timedelta(milliseconds=50))
    end = datetime.now(timezone.utc)
    holding = [
        asyncio.create_task(report_module.build_report(TimeRange(end - timedelta(days=1), end)))
        for _ in range(report_module.REPORTS_AT_ONCE)
    ]
    for _ in range(5):
        await asyncio.sleep(0)

    try:
        started = asyncio.get_running_loop().time()
        resp = await client.get(
            "/api/report", params={"from": (end - timedelta(days=1)).isoformat(), "to": end.isoformat()},
        )

        assert resp.status_code == 503
        assert resp.json()["detail"] == "The telemetry store isn't answering."
        assert asyncio.get_running_loop().time() - started < 5
    finally:  # the held reports give their turns back even when an assertion fails, so the next tests get theirs
        for task in holding:
            task.cancel()
        await asyncio.gather(*holding, return_exceptions=True)


async def test_a_report_that_fails_gives_its_turn_back(monkeypatch):
    from agenttel_server.platform import report as report_module

    async def broken(time_range, *, now):
        raise RuntimeError("no")

    monkeypatch.setattr(report_module, "_build_report", broken)
    for _ in range(report_module.REPORTS_AT_ONCE + 1):
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(report_module.build_report(None), timeout=1)


class _CountingStorage:
    """Counts the storage calls made through it."""

    def __init__(self, backend) -> None:
        self._backend = backend
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        attr = getattr(self._backend, name)
        if not callable(attr):
            return attr

        async def call(*args, **kwargs):
            self.calls.append(name)
            return await attr(*args, **kwargs)

        return call


async def test_the_report_makes_nine_storage_calls_whatever_the_count(memory_telemetry_store, _pg_storage):
    service = await _service()
    await _operation(service, last_seen=_now())
    for count, start in ((1, 0), (49, 1)):
        await _seed_slos(memory_telemetry_store, service, count, start)
        counting = _CountingStorage(_pg_storage)
        storage.set_backend(counting)
        try:
            report = await build_report(parse_time_range(default_window="7d"))
        finally:
            storage.set_backend(_pg_storage)
        assert len(report.slos) == start + count
        assert counting.calls == [
            "list_services", "list_operations", "list_slos", "get_all_slo_budgets", "list_slo_proposals",
            "expire_external_calls", "count_approvals", "list_correction_windows_ending_after", "query_audit_entries",
        ]
