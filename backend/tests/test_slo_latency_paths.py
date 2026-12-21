"""One latency SLO through every path that reads it: each says the slow-based number.

The spans make the two kinds disagree: 10% of requests fail fast (a site reading real errors burns
at 10x), and 0.5% succeed slowly, which is what a latency SLO counts.

    spans ─▶ read_slos ─▶ window_budget ─▶ measure_slos ─▶ GET /budget
          ├▶ burn_series · budget_series · chart_series · budget_history
          ├▶ sli_points ─▶ compute_status_history · service status history
          └▶ the Report's row
"""

from __future__ import annotations

import gc
import tracemalloc
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.budget import compute_status_history
from agenttel_server.api.slos import _measure_and_save
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSeries
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.report import build_report
from agenttel_server.platform.service_summary import status_history
from agenttel_server.platform.slo import reads
from agenttel_server.platform.slo.charts import budget_history, chart_series
from agenttel_server.platform.slo.measure import measure_slos, window_budget
from agenttel_server.platform.slo.reads import (
    baseline_histories,
    budget_series,
    burn_series,
    read_slos,
    sli_points,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from agenttel_server.platform.time_range import TimeRange, parse_time_range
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
    points = (await burn_series(get_tenant_id(), [slo], now - timedelta(hours=2), now, HOUR, now=now))[slo.id]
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
    points, step, resolution, (counted_from, counted_to) = await sli_points(get_tenant_id(), slo, start, end, HOUR, now)
    assert {(point["total"], point["bad"]) for point in points if point["total"] > 1} == {(TOTAL, SLOW)}
    history = compute_status_history(slo, points, counted_from, counted_to, step, as_of=now, resolution=resolution)
    assert {segment.status for segment in history.segments} == {"healthy"}
    assert {segment.avg_sli for segment in history.segments if segment.avg_sli and segment.avg_sli < 1} == {0.995}


async def test_status_history_tells_a_burning_slice_by_its_slow_requests(memory_telemetry_store):
    await _service()
    slo = await _slo()
    now = _now()
    at = floor_to(now, HOUR) - 3 * HOUR
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=980, latency_ms=50.0, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=20, latency_ms=900.0, at=at)
    points, step, resolution, (start, end) = await sli_points(get_tenant_id(), slo, now - timedelta(hours=5), now, HOUR, now)
    history = compute_status_history(slo, points, start, end, step, as_of=now, resolution=resolution)
    [segment] = [s for s in history.segments if s.status != "no_data"]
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


# --- Holding histograms -----------------------------------------------------------------------------


class _HeavyStore:
    """What matters of a store for a long read: hourly histograms as big as real ones, and which
    of them the caller still holds when it asks for more."""

    def __init__(self, inner, buckets_per_histogram: int = 40) -> None:
        self.inner = inner
        self.buckets = buckets_per_histogram
        self.held: list[weakref.ref] = []
        self.most_held = 0

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    async def sli_series(
        self, tenant_id, keys, start, end, step, *, with_p50=False, with_latency=False, with_p99=True,
        from_range_start=False, now=None,
    ):
        wants_histograms = with_p50 or with_latency or with_p99
        if wants_histograms:
            gc.collect()
            self.held = [ref for ref in self.held if ref() is not None]
            self.most_held = max(self.most_held, len(self.held) + len(keys))
        count = int((end - start) / step)
        first = floor_to(start, step)
        found = {}
        for key in keys:
            buckets = [
                SliBucket(
                    start=first + i * step, total=1000.0, errors=0.0, latency_p99_ms=100.0,
                    latency={index: 25.0 for index in range(200, 200 + self.buckets)} if wants_histograms else None,
                )
                for i in range(count)
            ]
            found[key] = SliSeries(key=key, step=step, resolution=step, buckets=buckets)
            if wants_histograms:
                self.held.append(weakref.ref(found[key]))
        return found


@contextmanager
def _heavy_store(inner, buckets_per_histogram: int = 40):
    """A _HeavyStore as the backend for the block. What's alive before it is frozen out of the
    collector, so each read's collection walks only what the block makes: late in a full run, 31
    collections over the whole suite's heap took a read past CI's 30 s."""
    heavy = _HeavyStore(inner, buckets_per_histogram)
    gc.collect()
    gc.freeze()
    telemetry_store.set_backend(heavy)
    try:
        yield heavy
    finally:
        telemetry_store.set_backend(inner)
        gc.unfreeze()


@pytest.mark.timeout(180)  # millions of objects under tracemalloc: 4 s on a laptop, over 30 s on CI
async def test_a_long_read_holds_one_keys_histograms_at_a_time(memory_telemetry_store):
    """31 latency SLOs on 90-day windows ran a 1 GiB backend out of memory on every Error Budget
    cycle, holding every key's hourly histograms at once."""
    await _service()
    slos = [
        SloDefinition(
            id=str(uuid.uuid4()), name=f"s{i}", service_name=SERVICE, operation_name=f"GET /{i}",
            slo_type=SloType.LATENCY, target=300.0, window_days=90,
        )
        for i in range(31)
    ]
    with _heavy_store(memory_telemetry_store) as heavy:
        now = _now()
        tracemalloc.start()
        points = await budget_series(get_tenant_id(), slos, now)
        burns = await burn_series(get_tenant_id(), slos, now - timedelta(hours=24), now, HOUR, now=now)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert heavy.most_held == 1
    assert all(points[slo.id] and burns[slo.id] for slo in slos)
    # One key's 2,184 hourly histograms of 40 buckets, and running counts: all 31 at once are over 200 MB.
    assert peak < 80 * 1024 * 1024, f"peak {peak / 1024 / 1024:.0f} MB"


async def test_availability_slos_read_no_histograms_at_all_over_a_long_range(memory_telemetry_store):
    """31 of them on 90-day windows hit 1 GiB on every Error Budget cycle, for histograms nothing read."""
    await _service()
    slos = [
        SloDefinition(
            id=str(uuid.uuid4()), name=f"s{i}", service_name=SERVICE, operation_name=f"GET /{i}",
            slo_type=SloType.AVAILABILITY, target=0.999, window_days=90,
        )
        for i in range(31)
    ]
    with _heavy_store(memory_telemetry_store) as heavy:
        now = _now()
        await budget_series(get_tenant_id(), slos, now)
        await burn_series(get_tenant_id(), slos, now - timedelta(hours=24), now, HOUR, now=now)
    assert heavy.most_held == 0


@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY])
async def test_a_90_day_report_on_31_slos_stays_small(memory_telemetry_store, slo_type):
    """One 90-day Report took a 1 GiB backend to its limit, and three at once restarted it: the
    read that finds the last hour with requests held every key's hourly histograms."""
    await _service()
    for i in range(31):
        await storage.save_slo(SloDefinition(
            id=str(uuid.uuid4()), name=f"s{i}", service_name=SERVICE, operation_name=f"GET /{i}", slo_type=slo_type,
            target=0.999 if slo_type == SloType.AVAILABILITY else 300.0, window_days=90,
            created_at=_now() - timedelta(days=100),
        ))
    with _heavy_store(memory_telemetry_store, buckets_per_histogram=60):
        now = floor_to(_now(), HOUR)
        tracemalloc.start()
        report = await build_report(parse_time_range((now - timedelta(days=90)).isoformat(), now.isoformat(), None, now=now))
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    assert len(report.slos) == 31
    # With R2 holding its histograms this is over 400 MB: 31 x 2,160 x 60 buckets.
    assert peak < 200 * 1024 * 1024, f"peak {peak / 1024 / 1024:.0f} MB"


async def test_baselines_read_a_key_at_a_time(memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(reads, "_baseline_cache", {})
    keys = [OperationKey(SERVICE, f"GET /{i}") for i in range(31)]
    with _heavy_store(memory_telemetry_store) as heavy:
        histories = await baseline_histories(get_tenant_id(), keys, _now())
    assert heavy.most_held == 1
    assert all(histories[key] for key in keys)
