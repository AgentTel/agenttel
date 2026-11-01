"""One latency SLO through every path that reads it: each says the slow-based number.

The spans make the two kinds disagree: 10% of requests fail fast (a site reading real errors burns
at 10x), and 0.5% succeed slowly, which is what a latency SLO counts.

    spans ─▶ read_slos ─▶ window_budget ─▶ measure_slos ─▶ GET /budget
          ├▶ burn_series · budget_series · chart_series · budget_history
          ├▶ sli_points ─▶ compute_status_history · service status history
          └▶ the Report's row
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.budget import compute_status_history
from agenttel_server.api.slos import _measure_and_save
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.service_summary import status_history
from agenttel_server.platform.slo.charts import budget_history, chart_series
from agenttel_server.platform.slo.measure import measure_slos, window_budget
from agenttel_server.platform.slo.reads import budget_series, burn_series, read_slos, sli_points
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from agenttel_server.platform.time_range import TimeRange
from tests.sli_traffic import OPERATION, SERVICE, write_history, write_traffic

THRESHOLD = 300.0
TOTAL = 10_000.0
SLOW = 50.0
FAILED = 1000.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _service() -> None:
    now = _now()
    await storage.save_service(Service(name=SERVICE, first_seen=now - timedelta(days=60), last_seen=now))


async def _slo(target: float = THRESHOLD, objective: float = 0.99, window_days: int = 30) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="latency", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.LATENCY, target=target, latency_objective=objective, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _batch(store, at: datetime) -> None:
    """10,000 requests: 1,000 fail fast, 50 succeed slowly, the rest are fine."""
    await write_traffic(store, SERVICE, OPERATION, requests=TOTAL - FAILED - SLOW, latency_ms=50.0, at=at)
    await write_traffic(store, SERVICE, OPERATION, requests=FAILED, errors=FAILED, latency_ms=20.0, at=at)
    await write_traffic(store, SERVICE, OPERATION, requests=SLOW, latency_ms=900.0, at=at)


@pytest.fixture
async def traffic(memory_telemetry_store):
    """Two batches: an old one, and one in the last hour."""
    await _service()
    await write_history(memory_telemetry_store)
    hour = floor_to(_now(), HOUR)
    old, recent = hour - timedelta(hours=30), _now() - timedelta(minutes=20)
    await _batch(memory_telemetry_store, old)
    await _batch(memory_telemetry_store, recent)
    return old, recent


async def test_read_slos_and_the_window_budget(traffic):
    slo = await _slo()
    reading = (await read_slos(get_tenant_id(), [slo], _now(), {timedelta(hours=1)}))[slo.id]
    assert (reading.slo_window.total, reading.slo_window.bad) == pytest.approx((2 * TOTAL, 2 * SLOW))
    assert (reading.current.total, reading.current.bad) == pytest.approx((TOTAL, SLOW))
    budget = window_budget(slo, reading)
    assert budget.budget_remaining == pytest.approx(0.5)
    assert budget.burn_rate == pytest.approx(0.5)
    assert budget.sli == pytest.approx(0.995)
    assert (budget.bad, budget.total, budget.allowed_bad) == pytest.approx((100.0, 20_000.0, 200.0))


async def test_measure_slos(traffic):
    slo = await _slo()
    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]
    budget = status.budget
    assert (budget.status, budget.status_reason) == ("healthy", "within_target")
    assert budget.budget_remaining == pytest.approx(0.5)
    assert budget.p99_ms is not None
    assert status.alerts == []
    assert [row.long_burn_rate for row in budget.burn_windows][:1] == [pytest.approx(0.5)]
    assert all(row.can_fire for row in budget.burn_windows)


async def test_burn_series(traffic):
    slo = await _slo()
    now = _now()
    points = (await burn_series(get_tenant_id(), [slo], now - timedelta(hours=2), now, HOUR))[slo.id]
    assert points and all(point["burn_rate"] == pytest.approx(0.5) for point in points if point["burn_rate"])


async def test_budget_series(traffic):
    slo = await _slo()
    points = (await budget_series(get_tenant_id(), [slo], _now()))[slo.id]
    assert points[-1]["burn_rate"] == pytest.approx(0.5)
    assert points[-1]["budget_remaining"] == pytest.approx(0.5)


async def test_the_chart_series(traffic):
    _, recent = traffic
    slo = await _slo()
    now = _now()
    series = await chart_series(get_tenant_id(), slo, TimeRange(start=now - HOUR, end=now, window="1h"))
    bucket = next(b for b in series.buckets if b.total)
    assert (bucket.total, bucket.errors, bucket.bad) == pytest.approx((TOTAL, FAILED, SLOW))
    assert bucket.sli == pytest.approx(0.995)
    assert bucket.burn_rate == pytest.approx(0.5)


async def test_budget_history(traffic):
    slo = await _slo()
    history = await budget_history(get_tenant_id(), slo, _now())
    assert history.points[-1].budget_remaining == pytest.approx(0.5)
    assert any(p.budget_remaining == pytest.approx(0.5) for p in history.points[:-1])  # one batch, in a past window


async def test_status_history_through_sli_points(traffic):
    slo = await _slo()
    now = _now()
    start, end = now - timedelta(hours=40), now
    points, step, (counted_from, counted_to) = await sli_points(get_tenant_id(), slo, start, end, HOUR, now)
    assert {(point["total"], point["bad"]) for point in points if point["total"] > 1} == {(TOTAL, SLOW)}
    history = compute_status_history(slo, points, counted_from, counted_to, step)
    assert {segment.status for segment in history.segments} == {"healthy"}
    assert {segment.avg_sli for segment in history.segments if segment.avg_sli and segment.avg_sli < 1} == {0.995}


async def test_status_history_tells_a_burning_slice_by_its_slow_requests(memory_telemetry_store):
    await _service()
    slo = await _slo()
    now = _now()
    at = floor_to(now, HOUR) - 3 * HOUR
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=980, latency_ms=50.0, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=20, latency_ms=900.0, at=at)
    points, step, (start, end) = await sli_points(get_tenant_id(), slo, now - timedelta(hours=5), now, HOUR, now)
    [segment] = [s for s in compute_status_history(slo, points, start, end, step).segments if s.status != "no_data"]
    assert (segment.status, segment.avg_sli) == ("at_risk", 0.98)  # 2x


async def test_the_service_status_bar(traffic):
    await _slo()
    now = _now()
    service = await storage.get_service(SERVICE)
    history = await status_history(service, TimeRange(start=now - timedelta(hours=40), end=now, window=None), 40)
    assert "breached" not in {segment.status for segment in history.segments}
    assert "at_risk" not in {segment.status for segment in history.segments}


async def test_the_reports_row(client, traffic):
    slo = await _slo()
    now = floor_to(_now(), MINUTE) + MINUTE
    report = (await client.get("/api/report", params={
        "from": (now - timedelta(days=2)).isoformat(), "to": now.isoformat(),
    })).json()["data"]
    [row] = [r for r in report["slos"] if r["slo_id"] == slo.id]
    assert row["result"] == "met"
    assert (row["requests"], row["bad"], row["errors"]) == pytest.approx((2 * TOTAL, 2 * SLOW, None), abs=1e-3)
    assert row["sli"] == pytest.approx(0.995)
    assert row["budget_used_in_range"] == pytest.approx(0.5)


async def test_a_correction_takes_out_slow_requests_only_inside_it(traffic):
    _, recent = traffic
    slo = await _slo()
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=recent - timedelta(minutes=5), end=recent + timedelta(minutes=5),
        reason="load test",
    ))
    now = _now()

    budget = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    assert (budget.bad, budget.total) == pytest.approx((SLOW, TOTAL))
    assert budget.budget_remaining == pytest.approx(0.5)
    assert budget.burn_rate is None  # the last hour's requests are all inside it

    assert (await budget_series(get_tenant_id(), [slo], now))[slo.id] == []  # no bucket of the last day has requests left
    assert (await budget_history(get_tenant_id(), slo, now)).points[-1].budget_remaining == pytest.approx(0.5)


async def test_a_batch_of_kinds_is_measured_together_and_every_slo_has_an_entry(traffic):
    """measure_slos logs what it can't measure and moves on: a missed site would read as stale."""
    latency = await _slo()
    tiny = await _slo(target=0.33)
    other = await _slo(target=1000.0, objective=0.95)
    availability = SloDefinition(
        id=str(uuid.uuid4()), name="availability", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=0.95,
    )
    await storage.save_slo(availability)

    statuses = await measure_slos(get_tenant_id(), [latency, tiny, other, availability])

    assert set(statuses) == {latency.id, tiny.id, other.id, availability.id}
    assert statuses[latency.id].budget.bad == pytest.approx(100.0)
    assert statuses[availability.id].budget.bad == pytest.approx(2000.0)  # real failures, in the same read
    assert statuses[other.id].budget.bad == 0.0
    assert statuses[tiny.id].budget.bad == pytest.approx(20_000.0)  # 0.33 ms: every request is over it


# --- The Workbook's numbers -------------------------------------------------------------------------


@pytest.mark.parametrize(("fast", "slow", "burn", "left"), [
    (0, 1000, 100.0, 0.0),  # all 505 ms against 500 ms at 99%: 100x
    (9890, 110, 1.1, 0.0),  # 1.1% slow
    (9700, 300, 3.0, 0.0),  # 3% slow
    (9910, 90, 0.9, 0.1),  # 0.9% slow over the window leaves 10%
])
async def test_the_workbook_numbers(memory_telemetry_store, fast, slow, burn, left):
    await _service()
    await write_history(memory_telemetry_store)
    slo = await _slo(target=500.0)
    at = _now() - timedelta(minutes=10)
    if fast:
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=fast, latency_ms=400.0, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=slow, latency_ms=505.0, at=at)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.burn_rate == pytest.approx(burn)
    assert budget.budget_remaining == pytest.approx(left, abs=1e-4)


async def test_an_edit_changes_the_past_with_no_backfill(client, memory_telemetry_store):
    """One SLO's threshold or objective is 0 code changes: budget and chart re-read the same histograms."""
    await _service()
    await write_history(memory_telemetry_store)
    slo = await _slo()
    at = _now() - timedelta(minutes=10)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=9700, latency_ms=100.0, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=300, latency_ms=400.0, at=at)
    assert (await _measure_and_save(slo)).budget_remaining == 0.0  # 3% over 300 ms

    patched = await client.patch(f"/api/slos/{slo.id}", json={"target": 500.0, "reason": "the threshold was too tight"})
    assert patched.status_code == 200, patched.text
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == 1.0

    patched = await client.patch(f"/api/slos/{slo.id}", json={"target": 300.0, "objective": 0.95, "reason": "a looser objective"})
    assert patched.status_code == 200, patched.text
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == pytest.approx(0.4)  # 3% of 5%
