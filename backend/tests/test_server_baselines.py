"""Median-of-hourly baselines for the server-computed error rate and p99 (M2b)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry import sketch_aggregator as agg_module
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator


def _hours_ago(h: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=h)).isoformat()


async def _seed(svc: str, op: str, metric: str, hourly: list[float], start_hours_ago: int, per_hour: int = 3):
    """Write ``per_hour`` points per hour, newest last, ending about ``start_hours_ago - len(hourly)`` hours ago."""
    rows = []
    for i, value in enumerate(hourly):
        for j in range(per_hour):
            rows.append((svc, op, metric, value, _hours_ago(start_hours_ago - i - j / (per_hour + 1))))
    await storage.record_timeseries_batch(rows)


async def _metric(svc: str, op: str, name: str) -> float | None:
    return ((await storage.get_metrics(svc, op)) or {}).get(name)


async def test_a_two_hour_incident_does_not_drag_the_baseline_up():
    normal = [0.005] * (6 * 24)
    incident = [0.20, 0.20]
    await _seed("svc-base", "op-base", "computed_error_rate", normal[:72] + incident + normal[72:], 150)

    await SketchAggregator()._write_baselines("svc-base", "op-base")

    baseline = await _metric("svc-base", "op-base", "computed_baseline_error_rate")
    assert baseline == pytest.approx(0.005)
    mean = (144 * 0.005 + 2 * 0.20) / 146
    assert baseline < mean  # a mean would have been pulled toward the incident


async def test_fewer_than_24_hours_writes_no_baseline():
    await _seed("svc-young", "op-young", "computed_error_rate", [0.01] * 20, 22)
    await SketchAggregator()._write_baselines("svc-young", "op-young")
    assert await _metric("svc-young", "op-young", "computed_baseline_error_rate") is None


async def test_p99_baseline_skips_the_zero_no_data_marker():
    await _seed("svc-p99", "op-p99", "computed_latency_p99_ms", [200.0] * 30 + [0.0] * 30, 62)
    await SketchAggregator()._write_baselines("svc-p99", "op-p99")
    assert await _metric("svc-p99", "op-p99", "computed_baseline_latency_p99_ms") == pytest.approx(200.0)


async def test_only_the_last_7_days_count():
    await _seed("svc-week", "op-week", "computed_error_rate", [0.50] * 48, 10 * 24)  # 10 days ago
    await _seed("svc-week", "op-week", "computed_error_rate", [0.01] * 30, 31)
    await SketchAggregator()._write_baselines("svc-week", "op-week")
    assert await _metric("svc-week", "op-week", "computed_baseline_error_rate") == pytest.approx(0.01)


async def test_tenants_never_mix():
    tenant = get_tenant_id()
    set_tenant_id("tenant-noisy")
    await _seed("svc-shared", "op-shared", "computed_error_rate", [0.90] * 30, 31)
    set_tenant_id(tenant)
    await _seed("svc-shared", "op-shared", "computed_error_rate", [0.02] * 30, 31)

    await SketchAggregator()._write_baselines("svc-shared", "op-shared")
    assert await _metric("svc-shared", "op-shared", "computed_baseline_error_rate") == pytest.approx(0.02)


async def test_baselines_are_written_once_an_hour(monkeypatch):
    aggregator = SketchAggregator()
    calls: list[tuple[str, str]] = []

    async def spy(svc, op):
        calls.append((svc, op))

    monkeypatch.setattr(aggregator, "_write_baselines", spy)
    monkeypatch.setattr(agg_module.error_counter_store, "active_keys", lambda: {(get_tenant_id(), "svc-c", "op-c")})

    mine = ("svc-c", "op-c")  # other tests may leave operations behind; count ours only
    await aggregator._aggregate_once()
    await aggregator._aggregate_once()
    assert calls.count(mine) == 1

    aggregator._baselines_written_at -= agg_module.BASELINE_INTERVAL_SEC
    await aggregator._aggregate_once()
    assert calls.count(mine) == 2
