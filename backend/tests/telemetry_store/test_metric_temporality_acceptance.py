"""Every OTLP sum and histogram point AgentTel stores says what happened in that point's own interval.

    app ──▶ cumulative exports (the SDKs' default) ──▶ /v1/metrics ──▶ the increase since the stream's previous point
    app ──▶ delta exports ─────────────────────────▶ /v1/metrics ──▶ stored as they come, as before

Each case runs on every store (memory, Postgres, ClickHouse) and twice over: with the streams' state in Redis, as
split ingest processes share it, and in this process's memory. Exports go through the app, as an SDK sends them.
A stream's first point is only its reference: the OpenTelemetry data model counts the rate of a first point of
unknown start as zero, and the Collector's cumulativetodelta processor with ``initial_value: drop`` does the same.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.metrics import MetricsAggregator
from agenttel_server.platform.telemetry.derive import DerivePass
from agenttel_server.platform.telemetry_store import memory as memory_module
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.kit.otlp_metrics import (  # noqa: F401 - cumulative_state is a fixture
    CUMULATIVE,
    DELTA,
    cumulative_state,
    duration_export,
    every_minute,
    sum_export,
)
from tests.kit.scenarios import REQUEST_COUNT, sdk_defaults
from tests.kit.stores import each_store, write  # noqa: F401 - each_store is a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

RATE = "throughput_rpm"


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest and the charts read the stores' clock too, so a point sent at the test's now is no
    point from the future to them."""
    moved = memory_module.datetime  # the stores' clock, as store_clock set it
    monkeypatch.setattr(ingest_metrics, "datetime", moved)
    monkeypatch.setattr(metrics_module, "datetime", moved)
    return late_store_clock


async def _send(client: AsyncClient, export: dict) -> None:
    response = await client.post("/v1/metrics", json=export)
    assert response.status_code == 200, response.text
    assert "partialSuccess" not in response.json()


async def _points(store, tenant_id: str, now: datetime, service: str, operation: str, name: str,
                  start: datetime, end: datetime) -> list[tuple[datetime, float]]:
    """The points stored under ``name``, one a minute: (minute, value). Fails if a minute holds two."""
    buckets = await store.metric_series(tenant_id, service, operation, name, start, end, MINUTE, now=now)
    assert all(b.count == 1 for b in buckets), [(b.start, b.count) for b in buckets]
    return [(b.start, b.sum) for b in buckets]


def _values(points: list[tuple[datetime, float]]) -> list[float]:
    return [value for _, value in points]


# --- A1: the SDK's defaults -----------------------------------------------------------------------------------


async def test_the_sdk_defaults_read_two_a_second_not_the_running_total(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The kit's ``sdk_defaults`` app, with its spans left out: 104 cumulative exports, once a minute, counting
    120, 240, ... from one start. What's stored is 120 a minute, 2 a second, every minute after the first."""
    scenario = sdk_defaults(now, isolated_test_tenant)
    key, (start, end) = scenario.facts["key"], scenario.facts["whole"]
    exports = scenario.metric_points
    assert len(exports) == 104 and [p.value for p in exports[:3]] == [120.0, 240.0, 360.0]
    for point in exports:
        await _send(client, duration_export(
            key.service_name, {200: int(point.value)}, temporality=CUMULATIVE, start=start, at=point.timestamp,
        ))

    rates = await _points(each_store, isolated_test_tenant, now, *key, RATE, start, end)
    assert len(rates) == 103  # the first export is the reference
    assert _values(rates) == [pytest.approx(120.0)] * 103
    assert scenario.facts["running_total"] not in _values(rates)
    assert scenario.facts["a_second"] == 120.0 / 60

    chart = await MetricsAggregator().query_timeseries(key.service_name, key.operation_name, RATE, start, end)
    assert chart.meta.source == "metric_points"
    assert chart.points and {round(p["value"], 6) for p in chart.points} == {120.0}

    for name in ("latency_p50_ms", "latency_p99_ms"):
        assert all(10.0 <= v <= 50.0 for v in _values(
            await _points(each_store, isolated_test_tenant, now, *key, name, start, end))), name
    assert set(_values(await _points(each_store, isolated_test_tenant, now, *key, "error_rate", start, end))) == {0.0}

    await DerivePass().derive_tenant(isolated_test_tenant)
    assert (await storage.get_metrics(*key))[RATE] == pytest.approx(120.0)


# --- A2 to A5: counters and histograms over time ---------------------------------------------------------------


async def test_a_cumulative_counter_is_stored_as_its_increase(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """``orders.placed``, 10 a minute for 30 minutes: 29 points of 10, and the window's sum is 290."""
    end = floor_to(now, MINUTE)
    start = end - timedelta(minutes=31)
    times = every_minute(start + timedelta(seconds=30), 30)
    for n, at in enumerate(times, start=1):
        await _send(client, sum_export("shop", "orders.placed", 10 * n, temporality=CUMULATIVE, start=start, at=at))

    points = await _points(each_store, isolated_test_tenant, now, "shop", "", "orders.placed", start, end)
    assert _values(points) == [10.0] * 29
    window = await each_store.metric_series(isolated_test_tenant, "shop", "", "orders.placed", start, end, MINUTE, now=now)
    assert (sum(b.count for b in window), sum(b.sum for b in window)) == (29, 290.0)


async def test_a_restart_starts_a_new_count(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """20 minutes, then the app restarts (same resource, a new start after its last export, counts from 0 again),
    then 10 more minutes. The first export after the restart is its own interval: half a minute's."""
    end = floor_to(now, MINUTE)
    first_start = end - timedelta(minutes=32)
    before = every_minute(first_start + timedelta(minutes=1), 20)
    restarted = before[-1] + timedelta(seconds=30)
    after = every_minute(before[-1] + timedelta(minutes=1), 10)
    for n, at in enumerate(before, start=1):
        await _send(client, sum_export("shop", "orders.placed", 10 * n, temporality=CUMULATIVE, start=first_start, at=at))
        await _send(client, duration_export("shop", {200: 120 * n}, temporality=CUMULATIVE, start=first_start, at=at))
    for n, at in enumerate(after):
        await _send(client, sum_export("shop", "orders.placed", 5 + 10 * n, temporality=CUMULATIVE, start=restarted, at=at))
        await _send(client, duration_export("shop", {200: 60 + 120 * n}, temporality=CUMULATIVE, start=restarted, at=at))

    counter = _values(await _points(each_store, isolated_test_tenant, now, "shop", "", "orders.placed", first_start, end))
    assert counter == [10.0] * 19 + [5.0] + [10.0] * 9
    rates = _values(await _points(each_store, isolated_test_tenant, now, "shop", "GET /users/:id", RATE, first_start, end))
    assert rates == [pytest.approx(120.0)] * 29  # 60 requests in the half minute after the restart is 120 a minute


async def test_each_instance_of_a_service_is_its_own_stream(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Two instances of one service, each with its own running total (10 and 100 a minute), exports interleaved."""
    end = floor_to(now, MINUTE)
    start = end - timedelta(minutes=11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=10), 10), start=1):
        for instance, a_minute, offset in (("a", 10, 0), ("b", 100, 30)):
            await _send(client, sum_export(
                "shop", "orders.placed", a_minute * n, temporality=CUMULATIVE, start=start,
                at=at + timedelta(seconds=offset), resource={"service.instance.id": instance},
            ))

    buckets = await each_store.metric_series(
        isolated_test_tenant, "shop", "", "orders.placed", start, end, MINUTE, now=now,
    )
    assert [(b.count, b.min, b.max) for b in buckets] == [(2, 10.0, 100.0)] * 9


async def test_a_gap_over_an_hour_starts_again_from_a_reference(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Exports stop for 61 minutes while the app keeps counting: the first after the gap stores nothing, the
    next is a minute's."""
    end = floor_to(now, MINUTE)
    start = end - timedelta(minutes=75)
    times = every_minute(start + timedelta(seconds=30), 10)
    times += [times[-1] + timedelta(minutes=61), times[-1] + timedelta(minutes=62)]
    totals = [10 * n for n in range(1, 11)] + [10 * (10 + 61), 10 * (10 + 62)]  # 10 a minute all along
    for at, total in zip(times, totals, strict=True):
        await _send(client, sum_export("shop", "orders.placed", total, temporality=CUMULATIVE, start=start, at=at))

    points = await _points(each_store, isolated_test_tenant, now, "shop", "", "orders.placed", start, end)
    assert _values(points) == [10.0] * 10
    assert floor_to(times[-2], MINUTE) not in [minute for minute, _ in points]
    assert points[-1][0] == floor_to(times[-1], MINUTE)


# --- guards ----------------------------------------------------------------------------------------------------


async def test_delta_points_are_stored_as_before(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Delta sums and delta duration histograms, with a start and without one: the points stored are 1b6a34d1's."""
    end = floor_to(now, MINUTE)
    t1, t2, t3, t4 = (end - timedelta(minutes=m, seconds=30) for m in (4, 3, 2, 1))
    await _send(client, sum_export("shop", "orders.placed", 7, temporality=DELTA, start=t1 - MINUTE, at=t1))
    await _send(client, sum_export("shop", "orders.placed", 3, temporality=DELTA, start=None, at=t2))
    await _send(client, duration_export("shop", {200: 100, 500: 20}, temporality=DELTA, start=t3 - MINUTE, at=t3))
    await _send(client, duration_export("shop", {200: 600}, temporality=DELTA, start=None, at=t4))
    await _send(client, duration_export("shop", {200: 600}, temporality=DELTA, start=None, at=t4, name="queue.wait"))

    op, m1, m2, m3, m4 = "GET /users/:id", *(floor_to(t, MINUTE) for t in (t1, t2, t3, t4))
    expected = {
        ("", "orders.placed"): [(m1, 1, 7.0, 7.0, 7.0), (m2, 1, 3.0, 3.0, 3.0)],
        # the delta with a start, [(200, 100), (500, 20)] over a minute: its figures; the one without: none
        (op, "throughput_rpm"): [(m3, 1, 120.0, 120.0, 120.0)],
        (op, "error_rate"): [(m3, 1, 20 / 120, 20 / 120, 20 / 120)],
        (op, "latency_mean_ms"): [(m3, 2, 60.0, 30.0, 30.0)],
        (op, "latency_p50_ms"): [(m3, 2, 60.0, 30.0, 30.0)],
        (op, "latency_p99_ms"): [(m3, 2, 99.2, 49.6, 49.6)],
        # a histogram of the app's own name, delta without a start: kept as it comes
        (op, "queue.wait.count"): [(m4, 1, 600.0, 600.0, 600.0)],
        (op, "queue.wait.mean"): [(m4, 1, 0.03, 0.03, 0.03)],
        (op, "queue.wait.p50"): [(m4, 1, 30.0, 30.0, 30.0)],
        (op, "queue.wait.p99"): [(m4, 1, 49.6, 49.6, 49.6)],
    }
    latest = await each_store.latest_metric_values(isolated_test_tenant, t1 - MINUTE)
    stored_names = {(k.operation_name, name) for k, values in latest.items() for name in values}
    assert stored_names == set(expected)
    for (operation, name), rows in expected.items():
        buckets = await each_store.metric_series(
            isolated_test_tenant, "shop", operation, name, t1 - MINUTE, end, MINUTE, now=now,
        )
        assert [(b.start, b.count, b.sum, b.min, b.max) for b in buckets] == [
            (start, count, pytest.approx(total), pytest.approx(low), pytest.approx(high))
            for start, count, total, low, high in rows
        ], name


async def test_points_already_stored_keep_their_meaning(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Running totals an earlier version stored (the kit's ``sdk_defaults`` points, written straight to the
    store) read back as they were after new exports for another key."""
    scenario = sdk_defaults(now, isolated_test_tenant)
    key, (start, end) = scenario.facts["key"], scenario.facts["whole"]
    await write(each_store, scenario)
    other = OperationKey("orders-api", "GET /users/:id")
    for n, at in enumerate(every_minute(end - timedelta(minutes=5, seconds=30), 4), start=1):
        await _send(client, duration_export(other.service_name, {200: 120 * n}, temporality=CUMULATIVE, start=start, at=at))

    before = [(floor_to(p.timestamp, MINUTE), p.value) for p in scenario.metric_points]
    assert await _points(each_store, isolated_test_tenant, now, *key, REQUEST_COUNT, start, end) == before
