"""A Kubernetes workload's pods, events and series over time, read by its Deployment, from what the Collector sends.

    k8s_cluster ──▶ a Deployment's and a ReplicaSet's own metrics: their name, uid and namespace, no owner
    kubeletstats, k8s_cluster + k8sattributes ──▶ a pod's metrics: its ReplicaSet and Deployment (the preset)
    k8sobjects ──▶ Events: each names one object (a Deployment, a ReplicaSet, a pod), never a workload

      k8s_pod_workloads(checkout) ──────▶ each pod of either ReplicaSet, by what its points name
      k8s_workload_events(checkout) ────▶ the Deployment's, its ReplicaSets' and its pods' events
      k8s_metric_series(checkout) ──────▶ the Deployment's series, its pods' and its ReplicaSets', a bucket a minute

A ReplicaSet's own metrics name no Deployment: it is the Deployment's when a pod's points name both, or when the
names Kubernetes gives them say so (a ReplicaSet that made no pod). Each case runs on every store (memory,
Postgres, ClickHouse), posting OTLP JSON through the app and reading through ``telemetry_store``. These reads take
gauges and events, whose streams keep no state between exports, so one variant a store is enough.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.models.telemetry_store import (
    K8sPodQuery,
    K8sSeriesQuery,
    K8sWorkloadEventQuery,
    ServiceClusterQuery,
)
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.telemetry_store import memory as memory_module
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.kit.otlp_k8s_collector import (
    body_record,
    core_event,
    every_minute,
    export,
    gauge,
    logs,
    pod_resource,
    watched,
)
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

OLD_RS = "checkout-7d9f"  # the kit's: a hash by the controllers' rule
NEW_RS = "checkout-98d569fc7"
OLD_PODS = ("checkout-7d9f-bcgnq", "checkout-7d9f-dfhjk")
NEW_PODS = ("checkout-98d569fc7-xzq2w", "checkout-98d569fc7-2z9x4")
CHECKOUT = ("deployment", "checkout")


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest reads the stores' clock too, so a point sent at the test's now is no point from the
    future to it."""
    moved = memory_module.datetime  # the stores' clock, as store_clock set it
    monkeypatch.setattr(ingest_metrics, "datetime", moved)
    monkeypatch.setattr(metrics_module, "datetime", moved)
    return late_store_clock


def _window(now: datetime) -> tuple[datetime, datetime, list[datetime]]:
    """The last 20 whole minutes, and a collection in each."""
    end = floor_to(now, MINUTE)
    start = end - 20 * MINUTE
    return start, end, every_minute(start + timedelta(seconds=30), 20)


def _owner_resource(kind: str, name: str, *, cluster: str = "prod", namespace: str = "shop") -> dict[str, object]:
    """A Deployment's or a ReplicaSet's own resource, as the k8s_cluster receiver sends it: its name, uid and
    namespace, and the cluster's name; no owner and no cluster uid, which only the k8sattributes processor adds."""
    return {
        "k8s.cluster.name": cluster, "k8s.namespace.name": namespace, f"k8s.{kind}.name": name,
        f"k8s.{kind}.uid": f"uid-{name}",
    }


def _pod(
    pod: str, replicaset: str, *, deployment: str = "checkout", cluster: str = "prod", namespace: str = "shop",
) -> dict[str, object]:
    """A pod of ``replicaset`` after the k8sattributes processor with the Helm chart's preset: its ReplicaSet and
    Deployment named."""
    return pod_resource(pod=pod) | {
        "k8s.cluster.name": cluster, "k8s.namespace.name": namespace, "k8s.replicaset.name": replicaset,
        "k8s.replicaset.uid": f"uid-{replicaset}", "k8s.deployment.name": deployment, "service.name": deployment,
    }


def _metrics(*exports: dict) -> dict:
    """Several resources' metrics in one export."""
    return {"resourceMetrics": [part for sent in exports for part in sent["resourceMetrics"]]}


def _owner_metrics(kind: str, name: str, desired: float, available: float, at: datetime, **where: str) -> dict:
    return export(
        _owner_resource(kind, name, **where), gauge(f"k8s.{kind}.desired", desired, at=at),
        gauge(f"k8s.{kind}.available", available, at=at),
    )


def _event(
    uid: str, kind: str, name: str, reason: str, at: datetime, *, cluster: str = "prod", namespace: str = "shop",
    type_: str = "Normal",
) -> tuple[dict, list[dict]]:
    """A core/v1 Event about one object, as the k8sobjects receiver sends it in watch mode."""
    event = core_event(uid, reason=reason, type_=type_) | {
        "metadata": {"name": f"{name}.{uid}", "namespace": namespace, "uid": uid},
        "involvedObject": {"kind": kind, "name": name, "namespace": namespace},
    }
    return {"k8s.cluster.name": cluster}, [body_record(watched(event, "ADDED"), at=at)]


async def _post(client: AsyncClient, path: str, body: dict) -> None:
    response = await client.post(path, json=body)
    assert response.status_code == 200, response.text
    assert "partialSuccess" not in response.json(), response.json()


async def _rollout(client: AsyncClient, times: list[datetime], *, deployment: str = "checkout", **where: str) -> None:
    """``deployment`` (4 replicas) rolled out halfway through: the old ReplicaSet's two pods, then the new one's."""
    old_rs, new_rs = (OLD_RS, NEW_RS) if deployment == "checkout" else (f"{deployment}-7d9f", f"{deployment}-98d569fc7")
    old_pods = [p.replace(OLD_RS, old_rs) for p in OLD_PODS]
    new_pods = [p.replace(NEW_RS, new_rs) for p in NEW_PODS]
    for n, at in enumerate(times):
        new = n >= len(times) // 2
        pods = [(p, new_rs) for p in new_pods] if new else [(p, old_rs) for p in old_pods]
        await _post(client, "/v1/metrics", _metrics(
            _owner_metrics("deployment", deployment, 4.0, 2.0, at, **where),
            _owner_metrics("replicaset", old_rs, 0.0 if new else 4.0, 0.0 if new else 2.0, at, **where),
            _owner_metrics("replicaset", new_rs, 4.0 if new else 0.0, 2.0 if new else 0.0, at, **where),
            *(
                export(_pod(pod, rs, deployment=deployment, **where), gauge("k8s.pod.phase", 2.0, at=at))
                for pod, rs in pods
            ),
        ))
    half = times[len(times) // 2]
    await _post(client, "/v1/logs", logs(
        _event(f"{deployment}-scaled", "Deployment", deployment, "ScalingReplicaSet", half, **where),
        _event(f"{deployment}-created", "ReplicaSet", new_rs, "SuccessfulCreate", half + timedelta(seconds=1), **where),
        _event(f"{deployment}-killing", "Pod", old_pods[0], "Killing", half + timedelta(seconds=2), **where),
        _event(f"{deployment}-backoff", "Pod", new_pods[0], "BackOff", half + timedelta(seconds=3), type_="Warning",
               **where),
    ))


async def _reads(tenant: str, now: datetime, start: datetime, end: datetime, *, deployment: str = "checkout",
                 cluster: str = "prod", namespace: str = "shop") -> tuple:
    """A Deployment's pods, events and series in a cluster and namespace."""
    workload = {"workload_kind": "deployment", "workload_name": deployment}
    pods = await telemetry_store.k8s_pod_workloads(
        tenant, K8sPodQuery(start=start, end=end, cluster=cluster, namespace=namespace, **workload), now=now,
    )
    events = await telemetry_store.k8s_workload_events(
        tenant, K8sWorkloadEventQuery(start=start, end=end, cluster=cluster, namespace=namespace, **workload), now=now,
    )
    series = await telemetry_store.k8s_metric_series(
        tenant, K8sSeriesQuery(start=start, end=end, cluster=cluster, namespace=namespace, **workload), now=now,
    )
    assert not pods.capped and not series.capped
    return pods.pods, events, series.series


async def test_a_rollouts_pods_events_and_counts_read_by_its_deployment(
    each_store, now, isolated_test_tenant, client,  # noqa: F811
):
    """A rollout over 20 minutes: the Deployment's reads take both ReplicaSets' pods, events and series. Each
    ReplicaSet is the Deployment's because its pods' points name both (the preset names a pod's Deployment)."""
    start, end, times = _window(now)
    await _rollout(client, times)
    pods, events, series = await _reads(isolated_test_tenant, now, start, end)

    assert [(p.pod, p.replicaset, p.workload_kind, p.workload_name, p.workload_by_name) for p in pods] == [
        (pod, rs, "deployment", "checkout", False)
        for pod, rs in sorted([*((p, OLD_RS) for p in OLD_PODS), *((p, NEW_RS) for p in NEW_PODS)])
    ]
    assert [p.uid for p in pods] == [f"uid-{p.pod}" for p in pods]
    half = times[10]
    assert [(p.first_at, p.last_at) for p in pods if p.replicaset == NEW_RS] == [(half, times[-1])] * 2
    assert [(e.uid, e.object_kind, e.object_name, e.reason, e.via, e.by_name) for e in events] == [
        ("checkout-backoff", "pod", NEW_PODS[0], "BackOff", "pod", False),
        ("checkout-killing", "pod", OLD_PODS[0], "Killing", "pod", False),
        ("checkout-created", "replicaset", NEW_RS, "SuccessfulCreate", "replicaset", False),
        ("checkout-scaled", "deployment", "checkout", "ScalingReplicaSet", "workload", False),
    ]
    owners = [(s.object_kind, s.object_name, s.metric_name) for s in series if s.object_kind != "pod"]
    assert owners == [
        ("deployment", "checkout", "k8s.deployment.available"), ("deployment", "checkout", "k8s.deployment.desired"),
        ("replicaset", OLD_RS, "k8s.replicaset.available"), ("replicaset", OLD_RS, "k8s.replicaset.desired"),
        ("replicaset", NEW_RS, "k8s.replicaset.available"), ("replicaset", NEW_RS, "k8s.replicaset.desired"),
    ]
    by_name = {(s.object_name, s.metric_name): s for s in series}
    for s in series:
        assert (s.workload_kind, s.workload_name, s.workload_by_name) == ("deployment", "checkout", False)
    minutes = [floor_to(at, MINUTE) for at in times]
    assert [(b.at, b.count, b.last) for b in by_name[("checkout", "k8s.deployment.desired")].buckets] == [
        (at, 1, 4.0) for at in minutes
    ]
    assert [b.last for b in by_name[(NEW_RS, "k8s.replicaset.desired")].buckets] == [0.0] * 10 + [4.0] * 10
    assert [b.at for b in by_name[(NEW_PODS[0], "k8s.pod.phase")].buckets] == minutes[10:]


async def test_a_replicaset_that_makes_no_pods_is_read_by_its_deployment(
    each_store, now, isolated_test_tenant, client,  # noqa: F811
):
    """A new ReplicaSet that can make no pod (its FailedCreate event, desired 2 and available 0): no pod's point names
    it, so only its name ties it to the Deployment, which is there."""
    start, end, times = _window(now)
    await _rollout(client, times)
    stuck = "checkout-5c6d7"
    for at in times[15:]:
        await _post(client, "/v1/metrics", _metrics(_owner_metrics("replicaset", stuck, 2.0, 0.0, at)))
    await _post(client, "/v1/logs", logs(_event("failed", "ReplicaSet", stuck, "FailedCreate", times[16], type_="Warning")))
    _, events, series = await _reads(isolated_test_tenant, now, start, end)

    assert [(e.uid, e.reason, e.via, e.by_name) for e in events if e.object_name == stuck] == [
        ("failed", "FailedCreate", "replicaset", True),
    ]
    assert [(s.metric_name, s.workload_name, s.workload_by_name, len(s.buckets)) for s in series if s.object_name == stuck] == [
        ("k8s.replicaset.available", "checkout", True, 5), ("k8s.replicaset.desired", "checkout", True, 5),
    ]


async def test_a_deployment_whose_name_starts_with_another_keeps_its_own(
    each_store, now, isolated_test_tenant, client,  # noqa: F811
):
    """checkout-v2's pods, ReplicaSets and events are in none of checkout's reads, and checkout's in none of its.
    Then checkout-v2 is deleted: its ReplicaSet's last point and event, with nothing of checkout-v2's since, are
    still none of checkout's, whose name is only the start of theirs."""
    start, end, times = _window(now)
    await _rollout(client, times)
    await _rollout(client, times[:10], deployment="checkout-v2")
    gone = "checkout-v2-98d569fc7"
    await _post(client, "/v1/metrics", _owner_metrics("replicaset", gone, 0.0, 0.0, times[12]))
    await _post(client, "/v1/logs", logs(_event("v2-deleted", "ReplicaSet", gone, "SuccessfulDelete", times[12])))
    checkout = await _reads(isolated_test_tenant, now, start, end)
    v2 = await _reads(isolated_test_tenant, now, start, end, deployment="checkout-v2")
    after = await _reads(isolated_test_tenant, now, times[11], end)

    for (pods, events, series), own in ((checkout, "checkout"), (v2, "checkout-v2"), (after, "checkout")):
        assert {p.workload_name for p in pods} | {s.workload_name for s in series} <= {own}
        names = [p.pod for p in pods] + [e.object_name for e in events] + [s.object_name for s in series]
        assert all(name == own or name.startswith(f"{own}-") for name in names), names
    for pods, events, series in (checkout, after):
        names = [p.pod for p in pods] + [e.object_name for e in events] + [s.object_name for s in series]
        assert not any(name.startswith("checkout-v2") for name in names), names


async def test_the_same_workload_in_another_cluster_or_namespace_is_its_own(
    each_store, now, isolated_test_tenant, client,  # noqa: F811
):
    """checkout in cluster shop-eu and in namespace other: none of it in prod's shop reads, and the reverse."""
    start, end, times = _window(now)
    await _rollout(client, times)
    await _rollout(client, times, cluster="shop-eu")
    await _rollout(client, times, namespace="other")
    prod = await _reads(isolated_test_tenant, now, start, end)
    eu = await _reads(isolated_test_tenant, now, start, end, cluster="shop-eu")
    other = await _reads(isolated_test_tenant, now, start, end, namespace="other")

    for (pods, events, series), cluster, namespace in ((prod, "prod", "shop"), (eu, "shop-eu", "shop"), (other, "prod", "other")):
        assert {(p.cluster, p.namespace) for p in pods} <= {(cluster, namespace)}
        assert {(e.cluster, e.namespace) for e in events} <= {(cluster, namespace)}
        assert {(s.cluster, s.namespace) for s in series} <= {(cluster, namespace)}


def _spans(resource: dict[str, object], at: datetime, count: int) -> dict:
    """``count`` server spans of one resource, ending at ``at``, as OTLP JSON for ``/v1/traces``."""
    end = int(at.timestamp() * 1_000_000_000)
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": k, "value": {"stringValue": str(v)}} for k, v in resource.items()]},
        "scopeSpans": [{"spans": [
            {
                "name": "GET /cart", "kind": 2, "traceId": f"{n + 1:032x}", "spanId": f"{n + 1:016x}",
                "startTimeUnixNano": str(end - 20_000_000), "endTimeUnixNano": str(end), "status": {},
            }
            for n in range(count)
        ]}],
    }]}


async def test_spans_through_a_collector_with_no_cluster_name_find_their_cluster(
    each_store, now, isolated_test_tenant, client,  # noqa: F811
):
    """A service's own Collector with the k8sattributes processor's default metadata sends spans with the pod's uid
    and no cluster name or uid; the cluster's Collector sends its pods' metrics with the cluster's name. The spans
    find their cluster by the pod's uid; the workloads they name keep the names as sent."""
    start, end, times = _window(now)
    pod = NEW_PODS[0]
    placed = _pod(pod, NEW_RS) | {"k8s.cluster.name": "shop-prod"}
    for at in times[:3]:
        await _post(client, "/v1/metrics", export(placed, gauge("k8s.pod.phase", 2.0, at=at)))
    default_metadata = {
        "service.name": "checkout", "k8s.namespace.name": "shop", "k8s.pod.name": pod, "k8s.pod.uid": f"uid-{pod}",
        "k8s.pod.start_time": "2026-12-20T15:00:00Z", "k8s.deployment.name": "checkout", "k8s.node.name": "node-1",
    }
    await _post(client, "/v1/traces", _spans(default_metadata, times[2], 3))

    found = await telemetry_store.service_clusters(
        isolated_test_tenant, ServiceClusterQuery(services=["checkout"], start=start, end=end), now=now,
    )
    assert [(c.service_name, c.namespace, c.workload_kind, c.workload_name, c.cluster, c.matched_by) for c in found] == [
        ("checkout", "shop", "deployment", "checkout", "shop-prod", "pod_uid"),
    ]
    assert found[0].last_seen == times[2]
    workloads = await telemetry_store.service_workloads(isolated_test_tenant, start, now=now)
    assert [(w.service_name, w.cluster, w.namespace, w.workload_name) for w in workloads] == [
        ("checkout", "", "shop", "checkout"),
    ]
