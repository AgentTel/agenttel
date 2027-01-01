"""The Events the OpenTelemetry Collector sends keep which of Kubernetes' fixed phrases their message held, and
nothing else of the text, on every store.

    k8s_events receiver record ──┐
    k8sobjects watch body ───────┴─▶ /v1/logs ──▶ log (no Event text) + k8s event (its detail codes) ──▶ k8s_events

Each Event is sent both ways, in the shapes the Collector sends (Kubernetes' formats, names of the tests' own).
Each case runs on memory, Postgres and ClickHouse; the ClickHouse column's own case on ClickHouse.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_logs
from agenttel_server.models.telemetry_store import K8sEventQuery, LogQuery
from agenttel_server.platform.telemetry_store import memory as memory_module
from tests.kit.otlp_k8s_collector import (
    CLUSTER,
    body_record,
    core_event,
    k8s_events_record,
    logs,
    watched,
)
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

POD = "checkout-98d569fc7-bcgnq"
# (name, reason, type, message with {n} where it names something, the codes). "What the Collector sends".
SHAPES = [
    ("sched-taints", "FailedScheduling", "Warning",
     "0/4 nodes are available: 1 node(s) had untolerated taint(s), 3 Insufficient cpu. no new claims to deallocate, "
     "preemption: 0/4 nodes are available: 1 Preemption is not helpful for scheduling, 3 No preemption victims "
     "found for incoming pod.", ["insufficient_cpu"]),
    ("sched-unschedulable", "FailedScheduling", "Warning",
     "0/4 nodes are available: 1 Insufficient cpu, 1 node(s) had untolerated taint(s), 2 node(s) were "
     "unschedulable. preemption: 0/4 nodes are available: 4 Preemption is not helpful for scheduling.",
     ["insufficient_cpu", "nodes_unschedulable"]),
    ("quota", "FailedCreate", "Warning",
     'Error creating: pods "{n}-bcgnq" is forbidden: exceeded quota: {n}, requested: limits.memory=2Gi, used: '
     "limits.memory=7Gi, limited: limits.memory=8Gi", ["exceeded_quota"]),
    ("quota-combined", "FailedCreate", "Warning",
     '(combined from similar events): Error creating: pods "{n}-dfhjk" is forbidden: exceeded quota: {n}, '
     "requested: limits.memory=2Gi, used: limits.memory=7Gi, limited: limits.memory=8Gi", ["exceeded_quota"]),
    ("service-account", "FailedCreate", "Warning",
     'Error creating: pods "{n}-zx2q4" is forbidden: error looking up service account shop/{n}: serviceaccount '
     '"{n}" not found', []),
    ("backoff-image", "BackOff", "Normal", 'Back-off pulling image "registry.example/shop/{n}:9.9.9"',
     ["back_off_pulling_image"]),
    ("backoff-restart", "BackOff", "Warning",
     "Back-off restarting failed container {n} in pod " + POD + "_shop(0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b)",
     ["back_off_restarting_failed_container"]),
    ("image-backoff", "Failed", "Warning", "Error: ImagePullBackOff", ["image_pull_back_off"]),
    ("image-pull", "Failed", "Warning", "Error: ErrImagePull", ["err_image_pull"]),
    ("image-refused", "Failed", "Warning",
     'Failed to pull image "registry.example/shop/{n}:9.9.9": failed to pull and unpack image '
     '"registry.example/shop/{n}:9.9.9": failed to resolve reference: dial tcp 10.0.0.9:443: connect: connection '
     "refused", ["failed_to_pull_image"]),
    ("config-key", "Failed", "Warning", "Error: couldn't find key {n} in ConfigMap shop/{n}", ["key_not_found"]),
    ("mount-secret", "FailedMount", "Warning",
     'MountVolume.SetUp failed for volume "{n}" : secret "{n}" not found', []),
    ("ready-refused", "Unhealthy", "Warning",
     'Readiness probe failed: Get "http://10.1.2.3:8080/{n}": dial tcp 10.1.2.3:8080: connect: connection refused',
     ["connection_refused", "readiness_probe_failed"]),
    ("ready-status", "Unhealthy", "Warning", "Readiness probe failed: HTTP probe failed with statuscode: 503",
     ["readiness_probe_failed"]),
    ("ready-reset", "Unhealthy", "Warning",
     'Readiness probe failed: Get "http://10.1.2.3:8080/{n}": read tcp 10.1.0.1:40000->10.1.2.3:8080: read: '
     "connection reset by peer", ["readiness_probe_failed"]),
    ("ready-eof", "Unhealthy", "Warning", 'Readiness probe failed: Get "http://10.1.2.3:8080/{n}": EOF',
     ["readiness_probe_failed"]),
    ("live-status", "Unhealthy", "Warning", "Liveness probe failed: HTTP probe failed with statuscode: 500",
     ["liveness_probe_failed"]),
    ("kill-stop", "Killing", "Normal", "Stopping container {n}", ["stopping_container"]),
    ("kill-liveness", "Killing", "Normal", "Container {n} failed liveness probe, will be restarted",
     ["liveness_probe_failed"]),
    ("evicted", "Evicted", "Warning",
     "The node was low on resource: memory. Threshold quantity: 100Mi, available: 80Ki. Container {n} was using "
     "900Ki, request is 64Mi, has larger consumption of memory. ", ["node_low_on_memory"]),
    ("scaled-up", "ScalingReplicaSet", "Normal", "Scaled up replica set {n}-98d569fc7 from 0 to 3",
     ["scaled_up_from_zero"]),
    ("scaled-down", "ScalingReplicaSet", "Normal", "Scaled down replica set {n}-7b5d4c8f9 from 1 to 0", []),
    ("pulled", "Pulled", "Normal",
     'Successfully pulled image "registry.example/shop/{n}:1.4.2" in 1.2s (1.2s including waiting). Image size: '
     "52428800 bytes.", []),
]


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest reads the stores' clock too, so a record sent at the test's now is no record from the
    future to it."""
    monkeypatch.setattr(ingest_logs, "datetime", memory_module.datetime)  # the stores' clock, as store_clock set it
    return late_store_clock


def _message(template: str, name: str) -> str:
    """The message with ``name`` where it names something, else after it."""
    return template.format(n=name) if "{n}" in template else f"{template} {name}"


async def _send(client: AsyncClient, name: str, at: datetime) -> None:
    """Every shape, each as a k8s_events receiver record (uid r-<shape>) and a k8sobjects watch body (w-<shape>)."""
    received = []
    for shape, reason, type_, template, _ in SHAPES:
        resource, record = k8s_events_record(
            f"r-{shape}", message=_message(template, name), at=at,
            severity=(type_, 13 if type_ == "Warning" else 9),
        )
        record["attributes"] = [
            {"key": "k8s.event.reason", "value": {"stringValue": reason}} if a["key"] == "k8s.event.reason" else a
            for a in record["attributes"]
        ]
        received.append((resource, [record]))
    bodies = [
        body_record(watched(core_event(
            f"w-{shape}", message=_message(template, name), reason=reason, type_=type_, pod=POD,
        )), at=at)
        for shape, reason, type_, template, _ in SHAPES
    ]
    response = await client.post("/v1/logs", json=logs((CLUSTER, bodies), *received))
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"processed": 2 * len(SHAPES), "rejected": 0}


def _expected() -> dict[str, list[str]]:
    return {f"{way}-{shape}": codes for shape, *_, codes in SHAPES for way in ("r", "w")}


async def _read(store, tenant: str, now: datetime) -> list:
    return await store.k8s_events(
        tenant, K8sEventQuery(start=now - timedelta(hours=1), end=now, limit=500), now=now,
    )


async def test_the_events_the_collector_sends_keep_their_codes(
    each_store, isolated_test_tenant, client: AsyncClient, now,  # noqa: F811
):
    await _send(client, "checkout", now - timedelta(minutes=5))

    events = await _read(each_store, isolated_test_tenant, now)
    assert {e.uid: e.model_dump().get("detail_codes") for e in events} == _expected()


async def _stored_rows(store, kind: str, tenant: str, request) -> list[str]:
    """Every stored k8s_events row of the tenant, each column as text."""
    if kind == "memory":
        return [e.model_dump_json() for e in store._k8s_events.get(tenant, [])]
    if kind == "postgres":
        pg = request.getfixturevalue("_pg_storage")
        async with pg.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM k8s_events WHERE tenant_id = $1", tenant)
        return [" ".join(str(v) for v in row.values()) for row in rows]
    rows = (await store._admin.query(
        f"SELECT * FROM {store._database}.k8s_events WHERE tenant_id = {{t:String}}", parameters={"t": tenant},
    )).result_rows
    return [" ".join(str(v) for v in row) for row in rows]


async def test_no_stored_row_or_log_holds_the_text(
    each_store, isolated_test_tenant, client: AsyncClient, now, request,  # noqa: F811
):
    mark = f"mark{uuid.uuid4().hex[:12]}"
    await _send(client, mark, now - timedelta(minutes=5))

    stored = await each_store.search_logs(
        isolated_test_tenant, LogQuery(start=now - timedelta(hours=1), end=now, limit=500),
    )
    assert len(stored) == 2 * len(SHAPES)  # every record is stored, as a log
    for log in stored:
        assert mark not in log.model_dump_json(), log.attributes  # body, attributes and resource
    kind = request.node.callspec.params["each_store"]
    rows = await _stored_rows(each_store, kind, isolated_test_tenant, request)
    assert len(rows) == 2 * len(SHAPES)
    for row in rows:
        assert mark not in row
    events = await _read(each_store, isolated_test_tenant, now)
    for event in events:
        assert mark not in event.model_dump_json()
    assert {e.uid: e.model_dump().get("detail_codes") for e in events} == _expected()  # the codes still there


async def test_the_clickhouse_table_has_the_detail_codes_column(clickhouse_store, isolated_test_tenant):
    store = clickhouse_store
    columns = {
        name: (type_, default) for name, type_, default in (await store._admin.query(
            "SELECT name, type, default_expression FROM system.columns WHERE database = {db:String} "
            "AND table = 'k8s_events'",
            parameters={"db": store._database},
        )).result_rows
    }
    assert columns.get("detail_codes") == ("Array(LowCardinality(String))", "[]")
    # A row written without the column, as a part written before the column was added reads: no codes.
    tenant = f"{isolated_test_tenant}-sc3"
    now = datetime.now(timezone.utc)
    await store._admin.insert(
        "k8s_events", [[tenant, now, "prod", "shop", "u-old", "pod", POD, "BackOff", "Warning", 1, now]],
        column_names=["tenant_id", "timestamp", "cluster", "namespace", "uid", "object_kind", "object_name", "reason",
                      "type", "count", "first_seen"],
        database=store._database,
    )
    rows = (await store._admin.query(
        f"SELECT detail_codes FROM {store._database}.k8s_events WHERE tenant_id = {{t:String}}",
        parameters={"t": tenant},
    )).result_rows
    assert rows == [([],)]
