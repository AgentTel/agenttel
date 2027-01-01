"""A k8s Event's message text is never kept as the event: only its object, reason, type and count are.

An Event's message can hold anything a probe or a controller prints, image and secret names among them, so the k8s
events tables have no column for it and no read returns it. The log record that carried the event is stored too,
without that text (test_k8s_event_log_text.py). Each case runs on every store (memory, Postgres, ClickHouse).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.models.telemetry_store import K8sEvent, K8sEventQuery, LogQuery
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.kit.otlp_metrics import nanos
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.test_k8s_telemetry_schema import _revisions, _scratch_schema, _sql

TEXT_COLUMNS = {"message", "note"}


def _any(value: object) -> dict:
    """A value as OTLP JSON's AnyValue."""
    if isinstance(value, dict):
        return {"kvlistValue": {"values": [{"key": k, "value": _any(v)} for k, v in value.items()]}}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    return {"stringValue": str(value)}


def _resource_logs(resource: dict[str, str], record: dict) -> dict:
    return {
        "resource": {"attributes": [{"key": k, "value": _any(v)} for k, v in resource.items()]},
        "scopeLogs": [{"logRecords": [record]}],
    }


def _event_logs(mark: str, at: datetime) -> dict:
    """The three shapes a k8s Event arrives in, each whose text is ``mark``."""
    when = nanos(at)
    watched = {  # the k8sobjects receiver in watch mode: a core/v1 Event in ``object``
        "type": "MODIFIED",
        "object": {
            "kind": "Event", "apiVersion": "v1",
            "metadata": {"name": "web-1.17a2", "namespace": "shop", "uid": "e-watch"},
            "involvedObject": {"kind": "Pod", "name": "web-1", "namespace": "shop"},
            "reason": "Unhealthy", "message": mark, "type": "Warning", "count": 3,
        },
    }
    pulled = {  # the k8sobjects receiver in pull mode: an events.k8s.io/v1 Event as the body
        "kind": "Event", "apiVersion": "events.k8s.io/v1",
        "metadata": {"name": "web-2.17a3", "namespace": "shop", "uid": "e-pull"},
        "regarding": {"kind": "Pod", "name": "web-2", "namespace": "shop"},
        "reason": "BackOff", "note": mark, "type": "Warning", "deprecatedCount": 2,
    }
    cluster = {"k8s.cluster.name": "prod"}
    received = {  # the k8s_events receiver: the text as the body, the event in k8s.event.* attributes
        "timeUnixNano": when, "severityText": "Normal", "severityNumber": 9, "body": _any(mark),
        "attributes": [
            {"key": "k8s.event.reason", "value": _any("ScalingReplicaSet")},
            {"key": "k8s.event.uid", "value": _any("e-recv")},
            {"key": "k8s.event.name", "value": _any("checkout.17a4")},
            {"key": "k8s.namespace.name", "value": _any("shop")},
            {"key": "k8s.event.count", "value": _any(4)},
        ],
    }
    return {"resourceLogs": [
        _resource_logs(cluster, {"timeUnixNano": when, "body": _any(watched)}),
        _resource_logs(cluster, {"timeUnixNano": when, "body": _any(pulled)}),
        _resource_logs({**cluster, "k8s.object.kind": "Deployment", "k8s.object.name": "checkout"}, received),
    ]}


async def test_an_events_message_is_never_kept(each_store, isolated_test_tenant, client: AsyncClient):  # noqa: F811
    mark = f"Readiness probe failed: secret db-password-{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)

    response = await client.post("/v1/logs", json=_event_logs(mark, now - timedelta(minutes=5)))

    assert response.status_code == 200, response.text
    events = await each_store.k8s_events(
        isolated_test_tenant, K8sEventQuery(start=now - timedelta(hours=1), end=now), now=now,
    )
    assert sorted((e.uid, e.reason, e.type, e.count) for e in events) == [
        ("e-pull", "BackOff", "Warning", 2),
        ("e-recv", "ScalingReplicaSet", "Normal", 4),
        ("e-watch", "Unhealthy", "Warning", 3),
    ]
    for event in events:
        assert mark not in event.model_dump_json(), event.uid
    assert len(await each_store.search_logs(isolated_test_tenant, LogQuery())) == 3  # each log stored


async def _pg_columns(conn, schema_name: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = $1 AND table_name = 'k8s_events'",
        schema_name,
    )
    return {r["column_name"] for r in rows}


async def test_the_events_tables_have_no_text_column(each_store, request):  # noqa: F811
    assert not TEXT_COLUMNS & set(K8sEvent.model_fields)
    kind = request.node.callspec.params["each_store"]
    if kind == "postgres":
        pg = request.getfixturevalue("_pg_storage")
        async with _scratch_schema(pg) as (conn, name):
            await conn.execute(_PG_SCHEMA)
            bootstrap = await _pg_columns(conn, name)
        revisions = _revisions("k8s_events")  # 031, then 032's detail codes
        async with _scratch_schema(pg) as (conn, name):
            for revision in revisions:
                for statement in _sql(revision, "upgrade"):
                    await conn.execute(statement)
            upgraded = await _pg_columns(conn, name)
        assert {"uid", "reason", "type", "count"} <= bootstrap
        assert bootstrap == upgraded
        assert not TEXT_COLUMNS & bootstrap
    elif kind == "clickhouse":
        rows = (await each_store._admin.query(
            "SELECT name FROM system.columns WHERE database = {db:String} AND table = 'k8s_events'",
            parameters={"db": each_store._database},
        )).result_rows
        columns = {name for (name,) in rows}
        assert {"uid", "reason", "type", "count"} <= columns
        assert not TEXT_COLUMNS & columns
