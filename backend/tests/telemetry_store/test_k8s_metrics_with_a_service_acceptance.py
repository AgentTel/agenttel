"""A pod's and a container's Kubernetes metrics are k8s metric points even when their resource has a service.name,
and still the service's metric series.

    k8s_cluster ──┐                           k8s.* or container.* ──▶ k8s metric points (the counter: its increase)
    kubeletstats ─┴─▶ k8sattributes ──▶ /v1/metrics                    │ read by the service's metric series too
                      (adds service.name)      any other name ──────▶ the service's metric points, as before

The Collector's k8sattributes processor (the Helm chart's ``kubernetesAttributes`` preset) gives every pod and
container metric a ``service.name``, the deployment's, so the resource alone doesn't say whose a metric is: its
name does. A metric named ``k8s.*`` or ``container.*`` (the semantic conventions' Kubernetes and container names)
on a resource that names a k8s object is a k8s point, stored once, and the service's metric series reads it as it
did when it was stored as the service's; an app's own metric on the same resource is its service's, and a ``k8s.*``
metric on a resource naming no k8s object is read as before. Each case runs on every store
(memory, Postgres, ClickHouse) and twice over: with the streams' state in Redis and in this process's memory.
Exports go through the app, as the Collector sends them.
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
from tests.kit.otlp_k8s_collector import (
    KUBELET_SCOPE,
    POD_NAME,
    container_resource,
    counter,
    every_minute,
    export,
    gauge,
    pod_resource,
)
from tests.kit.otlp_metrics import cumulative_state  # noqa: F401 - a fixture
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

SERVICE = "checkout"


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest reads the stores' clock too, so a point sent at the test's now is no point from the
    future to it."""
    moved = memory_module.datetime  # the stores' clock, as store_clock set it
    monkeypatch.setattr(ingest_metrics, "datetime", moved)
    monkeypatch.setattr(metrics_module, "datetime", moved)
    return late_store_clock


async def _send(client: AsyncClient, body: dict) -> dict:
    response = await client.post("/v1/metrics", json=body)
    assert response.status_code == 200, response.text
    sent = response.json()
    assert "partialSuccess" not in sent, sent
    return sent["data"]


async def _series(store, tenant_id: str, now: datetime, start: datetime, end: datetime) -> dict[str, K8sMetricValue]:
    found = await store.k8s_metric_values(tenant_id, K8sMetricQuery(start=start, end=end), now=now)
    assert not found.capped
    series = {s.metric_name: s for s in found.values}
    assert len(series) == len(found.values), [(s.metric_name, s.object_kind) for s in found.values]
    return series


async def _services(store, tenant_id: str, now: datetime, start: datetime, end: datetime, name: str) -> list:
    """The service's metric points named ``name``, a bucket a minute."""
    return await store.metric_series(tenant_id, SERVICE, "", name, start, end, MINUTE, now=now)


def _minutes(times: list[datetime], values: list[float]) -> list[tuple]:
    """A point a minute as the service's series buckets it: (start, count, sum, min, max)."""
    return [(floor_to(at, MINUTE), 1, v, v, v) for at, v in zip(times, values, strict=True)]


def _rows(buckets: list) -> list[tuple]:
    return [(b.start, b.count, b.sum, b.min, b.max) for b in buckets]


def _window(now: datetime, minutes: int) -> tuple[datetime, datetime]:
    end = floor_to(now, MINUTE)
    return end - timedelta(minutes=minutes), end


async def test_a_pods_k8s_cluster_metrics_with_a_service_name_are_k8s_points(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Three of the k8s_cluster receiver's container gauges, on the container's resource with ``service.name``
    checkout: each a k8s series of the container, as sent; stored as k8s points, and still the service's metric
    series."""
    start, end = _window(now, 6)
    times = every_minute(start + timedelta(minutes=1), 3)
    sent = {
        "k8s.container.restarts": [0.0, 1.0, 1.0],
        "k8s.container.ready": [1.0, 0.0, 1.0],
        "k8s.container.memory_limit": [268435456.0] * 3,
    }
    for n, at in enumerate(times):
        await _send(client, export(container_resource(), *(gauge(name, values[n], at=at) for name, values in sent.items())))

    found = await _series(each_store, isolated_test_tenant, now, start, end)
    assert sorted(found) == sorted(sent)
    for name, values in sent.items():
        series = found[name]
        assert (series.object_kind, series.object_name, series.pod) == ("container", "app", POD_NAME), name
        assert (series.count, series.first_value, series.last_value, series.min, series.max) == (
            3, values[0], values[-1], min(values), max(values),
        ), name
        assert series.resource_attributes["service.name"] == SERVICE  # kept with the point
        assert _rows(await _services(each_store, isolated_test_tenant, now, start, end, name)) == _minutes(
            times, values,
        ), name


async def test_a_pods_kubeletstats_counter_with_a_service_name_is_stored_as_its_increase(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """kubeletstats' pod CPU time, 3 s more each minute for 10 exports from one start, on a pod resource with a
    ``service.name``: one k8s series of 9 points of 3, stored as k8s points, and still the service's metric series."""
    start, end = _window(now, 11)
    times = every_minute(start + timedelta(seconds=30), 10)
    for n, at in enumerate(times, start=1):
        await _send(client, export(
            pod_resource(), counter("k8s.pod.cpu.time", 3.0 * n, start=start, at=at, unit="s"), scope=KUBELET_SCOPE,
        ))

    found = await _series(each_store, isolated_test_tenant, now, start, end)
    assert sorted(found) == ["k8s.pod.cpu.time"]
    series = found["k8s.pod.cpu.time"]
    assert (series.object_kind, series.object_name, series.pod) == ("pod", POD_NAME, POD_NAME)
    assert (series.count, series.min, series.max) == (9, 3.0, 3.0)
    assert _rows(await _services(each_store, isolated_test_tenant, now, start, end, "k8s.pod.cpu.time")) == _minutes(
        times[1:], [3.0] * 9,
    )


async def test_container_metrics_with_a_service_name_are_k8s_points(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """kubeletstats' container CPU time (cumulative, 2 s a minute) and memory usage (a gauge) on the container's
    resource with a ``service.name``: k8s series of the container, the counter as its increases; stored as k8s
    points, and still the service's metric series."""
    start, end = _window(now, 7)
    memory = [100.0, 120.0, 90.0, 110.0, 105.0, 95.0]
    times = every_minute(start + timedelta(seconds=30), 6)
    for n, at in enumerate(times):
        await _send(client, export(
            container_resource(),
            counter("container.cpu.time", 2.0 * (n + 1), start=start, at=at, unit="s"),
            gauge("container.memory.usage", memory[n], at=at, unit="By"),
            scope=KUBELET_SCOPE,
        ))

    found = await _series(each_store, isolated_test_tenant, now, start, end)
    assert sorted(found) == ["container.cpu.time", "container.memory.usage"]
    cpu, usage = found["container.cpu.time"], found["container.memory.usage"]
    assert (cpu.object_kind, cpu.object_name, cpu.count, cpu.min, cpu.max) == ("container", "app", 5, 2.0, 2.0)
    assert (usage.object_kind, usage.count, usage.first_value, usage.last_value) == ("container", 6, 100.0, 95.0)
    for name, minutes in (("container.cpu.time", _minutes(times[1:], [2.0] * 5)), ("container.memory.usage", _minutes(
        times, memory,
    ))):
        assert _rows(await _services(each_store, isolated_test_tenant, now, start, end, name)) == minutes, name


async def test_a_pod_metric_names_its_pod_when_its_resource_also_names_a_container(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The k8s_cluster receiver sends a pod's phase on the resource of its container: with a ``service.name``
    and without one, it is the pod's series, and the container's readiness on that resource is the
    container's."""
    start, end = _window(now, 4)
    at = start + timedelta(minutes=1)
    for service, pod in ((True, "checkout-a"), (False, "checkout-b")):
        await _send(client, export(
            container_resource(service=service, pod=pod),
            gauge("k8s.pod.phase", 2.0, at=at), gauge("k8s.container.ready", 1.0, at=at),
        ))

    found = await each_store.k8s_metric_values(isolated_test_tenant, K8sMetricQuery(start=start, end=end), now=now)
    assert sorted((s.metric_name, s.object_kind, s.object_name, s.pod, s.last_value) for s in found.values) == [
        ("k8s.container.ready", "container", "app", "checkout-a", 1.0),
        ("k8s.container.ready", "container", "app", "checkout-b", 1.0),
        ("k8s.pod.phase", "pod", "checkout-a", "checkout-a", 2.0),
        ("k8s.pod.phase", "pod", "checkout-b", "checkout-b", 2.0),
    ]
    for series in found.values:
        assert (series.workload_kind, series.workload_name, series.node) == ("deployment", "checkout", "node-1")


# --- guards ----------------------------------------------------------------------------------------------------


async def test_an_apps_own_metrics_on_a_pod_stay_the_services(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The app's own counter (cumulative, 3 a minute) and gauge on the same container resource: its service's
    metric points, the counter as its increases, and no k8s series."""
    start, end = _window(now, 11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=30), 10), start=1):
        await _send(client, export(
            container_resource(),
            counter("orders.placed", 3.0 * n, start=start, at=at), gauge("queue.depth", 7.0, at=at),
            scope={"name": "checkout", "version": "1.4.2"},
        ))

    placed = await _services(each_store, isolated_test_tenant, now, start, end, "orders.placed")
    assert [(b.count, b.sum) for b in placed] == [(1, 3.0)] * 9
    depth = await _services(each_store, isolated_test_tenant, now, start, end, "queue.depth")
    assert [(b.count, b.sum) for b in depth] == [(1, 7.0)] * 10
    assert await _series(each_store, isolated_test_tenant, now, start, end) == {}


async def test_a_k8s_named_metric_on_a_resource_naming_no_k8s_object_stays_the_services(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """``k8s.pod.cpu.time`` on a resource with only a ``service.name``: it names no k8s object, so it is the
    service's, as before."""
    start, end = _window(now, 11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=30), 10), start=1):
        await _send(client, export(
            {"service.name": SERVICE}, counter("k8s.pod.cpu.time", 3.0 * n, start=start, at=at, unit="s"),
            scope=KUBELET_SCOPE,
        ))

    buckets = await _services(each_store, isolated_test_tenant, now, start, end, "k8s.pod.cpu.time")
    assert [(b.count, b.sum) for b in buckets] == [(1, 3.0)] * 9
    assert await _series(each_store, isolated_test_tenant, now, start, end) == {}
