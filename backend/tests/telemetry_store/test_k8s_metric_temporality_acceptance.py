"""A k8s counter is stored as what happened in each point's interval, as a service's counter is.

    kubeletstats ──▶ cumulative k8s.pod.cpu.time, no service.name ──▶ /v1/metrics ──▶ k8s metric points: the increase
    k8s_cluster ───▶ gauges (k8s.container.restarts, ...) ──────────▶ /v1/metrics ──▶ k8s metric points: as sent

A cumulative monotonic sum holds everything since its stream's start, so each point is stored as its difference from
the stream's previous point, and a stream's first point is only its reference (the OpenTelemetry data model; the
Collector's cumulativetodelta processor). A pod is a stream of its own by its resource, as a service instance is.
Each case runs on every store (memory, Postgres, ClickHouse) and twice over: with the streams' state in Redis and in
this process's memory. Exports go through the app, as the Collector sends them.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.models.telemetry_store import K8sMetricQuery, K8sMetricValue
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.telemetry_store import memory as memory_module
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.kit.otlp_k8s import (
    CUMULATIVE,
    DELTA,
    UNSPECIFIED,
    every_minute,
    k8s_gauge_export,
    k8s_sum_export,
    pod,
)
from tests.kit.otlp_metrics import cumulative_state, sum_export  # noqa: F401 - cumulative_state is a fixture
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

CPU = "k8s.pod.cpu.time"
# The partial-success text for a monotonic sum with no aggregation temporality, written out rather than imported.
NO_TEMPORALITY = "sum and histogram points with no aggregation temporality were dropped"


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest reads the stores' clock too, so a point sent at the test's now is no point from the
    future to it."""
    moved = memory_module.datetime  # the stores' clock, as store_clock set it
    monkeypatch.setattr(ingest_metrics, "datetime", moved)
    monkeypatch.setattr(metrics_module, "datetime", moved)
    return late_store_clock


async def _post(client: AsyncClient, export: dict) -> dict:
    response = await client.post("/v1/metrics", json=export)
    assert response.status_code == 200, response.text
    return response.json()


async def _send(client: AsyncClient, export: dict) -> None:
    body = await _post(client, export)
    assert "partialSuccess" not in body, body


async def _series(store, tenant_id: str, now: datetime, start: datetime, end: datetime) -> list[K8sMetricValue]:
    found = await store.k8s_metric_values(tenant_id, K8sMetricQuery(start=start, end=end), now=now)
    assert not found.capped
    return found.values


def _window(now: datetime, minutes: int) -> tuple[datetime, datetime]:
    end = floor_to(now, MINUTE)
    return end - timedelta(minutes=minutes), end


# --- cumulative k8s counters ------------------------------------------------------------------------


async def test_a_cumulative_k8s_counter_is_stored_as_its_increase(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """A pod's CPU time, 3 s more each minute for 10 exports from one start: 9 points of 3, not 3, 6, ..., 30."""
    start, end = _window(now, 11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=30), 10), start=1):
        await _send(client, k8s_sum_export(pod(), CPU, 3.0 * n, temporality=CUMULATIVE, start=start, at=at, unit="s"))

    [series] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert (series.object_kind, series.object_name, series.metric_name) == ("pod", "checkout-1", CPU)
    assert (series.count, series.min, series.max) == (9, 3.0, 3.0)
    assert (series.first_value, series.last_value) == (3.0, 3.0)


async def test_a_pod_restart_starts_a_new_count(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """5 exports, then the pod's counter starts again from a start after its last export: the first export after
    it is its own half minute (1.5), and nothing stored is below 0 or above a minute's increase."""
    start, end = _window(now, 12)
    before = every_minute(start + timedelta(minutes=1), 5)
    restarted = before[-1] + timedelta(seconds=30)
    after = every_minute(before[-1] + timedelta(minutes=1), 4)
    for n, at in enumerate(before, start=1):
        await _send(client, k8s_sum_export(pod(), CPU, 3.0 * n, temporality=CUMULATIVE, start=start, at=at, unit="s"))
    for n, at in enumerate(after):
        await _send(client, k8s_sum_export(
            pod(), CPU, 1.5 + 3.0 * n, temporality=CUMULATIVE, start=restarted, at=at, unit="s",
        ))

    [series] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert series.count == 4 + 4  # each export's interval but the first's
    assert series.min >= 0.0 and series.max <= 3.0, (series.min, series.max)
    assert series.min == 1.5


async def test_each_pod_is_its_own_stream(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Two pods of one deployment, each with its own running total (one from 0, one from 100), exports
    interleaved: each series is 3 a minute."""
    start, end = _window(now, 11)
    a, b = pod("checkout-1", "uid-1"), pod("checkout-2", "uid-2")
    for n, at in enumerate(every_minute(start + timedelta(seconds=10), 10), start=1):
        await _send(client, k8s_sum_export(a, CPU, 3.0 * n, temporality=CUMULATIVE, start=start, at=at, unit="s"))
        await _send(client, k8s_sum_export(
            b, CPU, 100.0 + 3.0 * n, temporality=CUMULATIVE, start=start - timedelta(hours=1),
            at=at + timedelta(seconds=30), unit="s",
        ))

    found = await _series(each_store, isolated_test_tenant, now, start, end)
    assert [(s.object_name, s.count, s.min, s.max) for s in found] == [
        ("checkout-1", 9, 3.0, 3.0), ("checkout-2", 9, 3.0, 3.0),
    ]


async def test_a_k8s_sum_with_no_temporality_is_refused(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """A monotonic sum with no aggregation temporality can't be read either way: refused, as a service's is. A
    non-monotonic one is stored as sent, as a service's is."""
    start, end = _window(now, 5)
    at = end - timedelta(minutes=2)

    body = await _post(client, k8s_sum_export(pod(), CPU, 30.0, temporality=UNSPECIFIED, start=start, at=at, unit="s"))
    assert body["data"] == {"processed": 0, "dropped": 0, "rejected": 1}
    assert body["partialSuccess"] == {"rejectedDataPoints": 1, "errorMessage": NO_TEMPORALITY}
    assert await _series(each_store, isolated_test_tenant, now, start, end) == []

    await _send(client, k8s_sum_export(
        pod(), "k8s.pod.memory.usage", 7.0, temporality=UNSPECIFIED, start=start, at=at, monotonic=False, unit="By",
    ))
    [memory] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert (memory.metric_name, memory.count, memory.last_value) == ("k8s.pod.memory.usage", 1, 7.0)


async def test_a_resent_k8s_batch_is_stored_once(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Exports 1 and 2, then 2 again as the Collector retries it: one point, the increase between 1 and 2."""
    start, end = _window(now, 5)
    t1, t2 = end - timedelta(minutes=3), end - timedelta(minutes=2)
    first = k8s_sum_export(pod(), CPU, 3.0, temporality=CUMULATIVE, start=start, at=t1, unit="s")
    second = k8s_sum_export(pod(), CPU, 6.0, temporality=CUMULATIVE, start=start, at=t2, unit="s")
    for export in (first, second, second):
        await _post(client, export)

    [series] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert (series.count, series.last_value, series.last_at) == (1, 3.0, t2)


async def test_a_late_k8s_point_stores_nothing(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Exports 1, 2 and 3, then 2 again after 3, as a retry that arrives late: nothing more is stored."""
    start, end = _window(now, 6)
    exports = [
        k8s_sum_export(pod(), CPU, 3.0 * n, temporality=CUMULATIVE, start=start, at=end - timedelta(minutes=5 - n), unit="s")
        for n in (1, 2, 3)
    ]
    for export in (*exports, exports[1]):
        await _post(client, export)

    [series] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert (series.count, series.min, series.max) == (2, 3.0, 3.0)


async def test_a_k8s_point_that_isnt_finite_is_dropped_and_never_a_reference(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """8, then NaN, then 10: the NaN is dropped and counted, and 10 is stored as its increase from 8."""
    start, end = _window(now, 6)
    t1, t2, t3 = (end - timedelta(minutes=m) for m in (4, 3, 2))
    await _send(client, k8s_sum_export(pod(), CPU, 8.0, temporality=CUMULATIVE, start=start, at=t1, unit="s"))
    nan = k8s_sum_export(pod(), CPU, 0.0, temporality=CUMULATIVE, start=start, at=t2, unit="s")
    nan["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["sum"]["dataPoints"][0]["asDouble"] = "NaN"
    body = await _post(client, nan)
    assert body["data"] == {"processed": 0, "dropped": 1, "rejected": 0}
    await _send(client, k8s_sum_export(pod(), CPU, 10.0, temporality=CUMULATIVE, start=start, at=t3, unit="s"))

    [series] = await _series(each_store, isolated_test_tenant, now, start, end)
    assert (series.count, series.last_value, series.last_at) == (1, 2.0, t3)


async def test_a_cumulative_k8s_histogram_is_dropped_before_the_streams(
    each_store, now, isolated_test_tenant, cumulative_state, client, monkeypatch,  # noqa: F811
):
    """The k8s receivers send no histograms: one on a k8s resource is dropped and counted, and never reaches the
    streams' state, where it would hold a stream for nothing."""
    observed: list = []
    real = ingest_metrics.cumulative_streams.observe

    async def observe(tenant_id, points):
        observed.extend(points)
        return await real(tenant_id, points)

    monkeypatch.setattr(ingest_metrics.cumulative_streams, "observe", observe)
    start, end = _window(now, 5)
    for n, at in enumerate((end - timedelta(minutes=3), end - timedelta(minutes=2)), start=1):
        export = k8s_sum_export(pod(), "k8s.pod.latency", 0.0, temporality=CUMULATIVE, start=start, at=at)
        metric = export["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]
        point = metric.pop("sum")["dataPoints"][0]
        point.pop("asDouble")
        metric["histogram"] = {"aggregationTemporality": CUMULATIVE, "dataPoints": [
            {**point, "count": str(2 * n), "sum": 0.1 * n, "bucketCounts": [str(n), str(n)], "explicitBounds": [0.05]},
        ]}
        body = await _post(client, export)
        assert body["data"] == {"processed": 0, "dropped": 1, "rejected": 0}

    assert observed == []
    assert await _series(each_store, isolated_test_tenant, now, start, end) == []


# --- guards ----------------------------------------------------------------------------------------------------


async def test_k8s_gauges_and_delta_sums_are_stored_as_sent(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """A gauge, a monotonic delta sum and a non-monotonic cumulative sum: each point as sent."""
    start, end = _window(now, 6)
    times = every_minute(start + timedelta(minutes=1), 3)
    sent = {
        "k8s.container.restarts": [1.0, 4.0, 2.0],
        "k8s.pod.network.errors": [5.0, 7.0, 6.0],
        "k8s.pod.memory.usage": [10.0, 8.0, 12.0],
    }
    for n, at in enumerate(times):
        await _send(client, k8s_gauge_export(pod(), "k8s.container.restarts", sent["k8s.container.restarts"][n], at=at))
        await _send(client, k8s_sum_export(
            pod(), "k8s.pod.network.errors", sent["k8s.pod.network.errors"][n], temporality=DELTA,
            start=at - MINUTE, at=at,
        ))
        await _send(client, k8s_sum_export(
            pod(), "k8s.pod.memory.usage", sent["k8s.pod.memory.usage"][n], temporality=CUMULATIVE, start=start,
            at=at, monotonic=False, unit="By",
        ))

    found = {s.metric_name: s for s in await _series(each_store, isolated_test_tenant, now, start, end)}
    assert sorted(found) == sorted(sent)
    for name, values in sent.items():
        series = found[name]
        assert (series.count, series.first_value, series.last_value, series.min, series.max) == (
            3, values[0], values[-1], min(values), max(values),
        ), name
        assert (series.first_at, series.last_at) == (times[0], times[-1]), name


async def test_a_service_with_k8s_attributes_keeps_the_service_rule(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """An app's own counter on a resource with a ``service.name`` and a pod's attributes: the service's increases
    in metric points, nothing in k8s metric points."""
    start, end = _window(now, 11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=30), 10), start=1):
        await _send(client, sum_export(
            "checkout", "orders.placed", 3.0 * n, temporality=CUMULATIVE, start=start, at=at, resource=pod(),
        ))

    buckets = await each_store.metric_series(
        isolated_test_tenant, "checkout", "", "orders.placed", start, end, MINUTE, now=now,
    )
    assert [(b.count, b.sum) for b in buckets] == [(1, 3.0)] * 9
    assert await _series(each_store, isolated_test_tenant, now, start, end) == []
