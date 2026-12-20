"""Median-of-hourly baselines for the server-computed error rate and p99.

The hourly values come from the telemetry store's SLI series (spans), so the
seeds below write spans. Two rules:
hours without traffic don't count, and a store outage skips only the
baselines, never the live error-rate and p99 writes.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry import sketch_aggregator as agg_module
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from agenttel_server.platform.telemetry.sketches import current_minute_bucket, sketch_store
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to


async def _seed(
    tenant: str, svc: str, op: str, hours: list[tuple[int, int, float]], start_hours_ago: int,
) -> None:
    """One (spans, errors, latency_ms) entry per hour, oldest first, from ``start_hours_ago`` hours ago."""
    top = floor_to(datetime.now(timezone.utc), HOUR)
    spans = []
    for i, (count, errors, latency) in enumerate(hours):
        when = top - timedelta(hours=start_hours_ago - i) + timedelta(minutes=30)
        for j in range(count):
            spans.append(SpanRecord(
                trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=svc,
                operation_name=op, start_time=when, end_time=when + timedelta(seconds=j % 60),
                duration_ms=latency, is_error=j < errors,
            ))
    await telemetry_store.write_spans(tenant, spans)


async def _metric(svc: str, op: str, name: str) -> float | None:
    return ((await storage.get_metrics(svc, op)) or {}).get(name)


async def _baselines(svc: str, op: str) -> None:
    await SketchAggregator()._write_all_baselines({(get_tenant_id(), svc, op)})


async def test_a_two_hour_incident_does_not_drag_the_baseline_up():
    normal = [(20, 1, 100.0)] * (6 * 24)
    incident = [(20, 10, 900.0)] * 2
    await _seed(get_tenant_id(), "svc-base", "op-base", normal[:72] + incident + normal[72:], 150)

    await _baselines("svc-base", "op-base")

    assert await _metric("svc-base", "op-base", "computed_baseline_error_rate") == pytest.approx(0.05)
    assert await _metric("svc-base", "op-base", "computed_baseline_latency_p99_ms") == pytest.approx(100.0, rel=0.025)


async def test_fewer_than_24_busy_hours_writes_no_baseline():
    await _seed(get_tenant_id(), "svc-young", "op-young", [(10, 1, 50.0)] * 20, 22)
    await _baselines("svc-young", "op-young")
    assert await _metric("svc-young", "op-young", "computed_baseline_error_rate") is None


async def test_hours_without_traffic_never_pull_the_baseline_to_zero():
    # 30 busy hours with empty hours between them: a median over the dense
    # series (empty hours as 0) would be 0; over busy hours it's 0.1.
    hours = []
    for _ in range(30):
        hours += [(10, 1, 200.0), (0, 0, 0.0), (0, 0, 0.0)]
    await _seed(get_tenant_id(), "svc-gaps", "op-gaps", hours, 95)
    await _baselines("svc-gaps", "op-gaps")
    assert await _metric("svc-gaps", "op-gaps", "computed_baseline_error_rate") == pytest.approx(0.1)
    assert await _metric("svc-gaps", "op-gaps", "computed_baseline_latency_p99_ms") == pytest.approx(200.0, rel=0.025)


async def test_only_the_last_7_days_count():
    await _seed(get_tenant_id(), "svc-week", "op-week", [(10, 5, 50.0)] * 48, 10 * 24)  # 10 days ago
    await _seed(get_tenant_id(), "svc-week", "op-week", [(10, 1, 50.0)] * 30, 31)
    await _baselines("svc-week", "op-week")
    assert await _metric("svc-week", "op-week", "computed_baseline_error_rate") == pytest.approx(0.1)


async def test_tenants_never_mix():
    tenant = get_tenant_id()
    await _seed("tenant-noisy-" + uuid.uuid4().hex[:6], "svc-shared", "op-shared", [(10, 9, 50.0)] * 30, 31)
    await _seed(tenant, "svc-shared", "op-shared", [(10, 1, 50.0)] * 30, 31)
    await _baselines("svc-shared", "op-shared")
    set_tenant_id(tenant)
    assert await _metric("svc-shared", "op-shared", "computed_baseline_error_rate") == pytest.approx(0.1)


async def test_baselines_are_written_once_an_hour(monkeypatch):
    aggregator = SketchAggregator()
    calls: list[set] = []

    async def spy(tuples):
        calls.append(set(tuples))

    monkeypatch.setattr(aggregator, "_write_all_baselines", spy)
    mine = (get_tenant_id(), "svc-c", "op-c")
    monkeypatch.setattr(agg_module.error_counter_store, "active_keys", lambda: {mine})

    await aggregator._aggregate_once()
    await aggregator._aggregate_once()
    assert sum(mine in c for c in calls) == 1

    aggregator._baselines_written_at -= agg_module.BASELINE_INTERVAL_SEC
    await aggregator._aggregate_once()
    assert sum(mine in c for c in calls) == 2


async def test_baselines_missed_while_redis_was_down_are_written_once_it_answers(monkeypatch):
    """A process that ingests nothing knows no operations then, and would wait an hour to try again."""
    aggregator = SketchAggregator()
    calls: list[set] = []

    async def spy(tuples):
        calls.append(set(tuples))

    elsewhere = (get_tenant_id(), "svc-d", "op-d")
    found = {elsewhere: agg_module._Recent()}
    answers = iter([ConnectionError("redis went away"), ConnectionError("redis went away"), found, found])

    async def read_redis(oldest):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    monkeypatch.setattr(aggregator, "_write_all_baselines", spy)
    monkeypatch.setattr(aggregator, "_read_redis", read_redis)
    monkeypatch.setattr(agg_module.redis_client, "_client", object())
    for _ in range(4):
        await aggregator._aggregate_once()
    assert [elsewhere in c for c in calls] == [False, True]


async def test_a_store_outage_skips_baselines_but_not_the_live_values(monkeypatch):
    tenant = get_tenant_id()
    await storage.record_metrics("svc-out", "op-out", {"computed_baseline_error_rate": 0.03})
    for _ in range(50):
        sketch_store.add(tenant, "svc-out", "op-out", current_minute_bucket(), 400.0)
    down = MemoryTelemetryStore()
    down.available = False
    original = telemetry_store.backend
    telemetry_store.set_backend(down)
    try:
        aggregator = SketchAggregator()
        monkeypatch.setattr(agg_module.redis_client, "_client", None)  # local-only merge
        await aggregator._aggregate_once()
    finally:
        telemetry_store.set_backend(original)
        sketch_store._sketches.clear()
        sketch_store._tenant_counts.clear()
    set_tenant_id(tenant)
    assert await _metric("svc-out", "op-out", "computed_latency_p99_ms") == pytest.approx(400.0, rel=0.02)
    assert await _metric("svc-out", "op-out", "computed_baseline_error_rate") == 0.03  # kept, not zeroed
