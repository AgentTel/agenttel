"""OTLP logs ingestion tests — /v1/logs endpoint with persistence and event routing."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.models.events import EventType
from agenttel_server.models.telemetry_store import K8sEventQuery, LogQuery
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry.ingest_events import ingest_events
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError, telemetry_store


async def _logs(service_name: str) -> list[dict]:
    """Stored log records for a service, newest first, as dicts (``severity`` is the text)."""
    records = await telemetry_store.search_logs(get_tenant_id(), LogQuery(service_name=service_name))
    return [{"severity": r.severity_text, **r.model_dump()} for r in records]


async def _create_key(client: AsyncClient) -> str:
    """Helper: create an ingest key and return the raw key."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "log-test-key", "client_name": "TestClient", "environment": "test"},
    )
    return resp.json()["data"]["raw_key"]


def _otlp_logs_payload(
    service_name: str,
    severity: str = "INFO",
    body: str = "test log message",
    trace_id: str = "",
    span_id: str = "",
    attributes: list | None = None,
) -> dict:
    """Build an OTLP ExportLogsServiceRequest payload."""
    log_record: dict = {
        "severityText": severity,
        "body": {"stringValue": body},
    }
    if trace_id:
        log_record["traceId"] = trace_id
    if span_id:
        log_record["spanId"] = span_id
    if attributes:
        log_record["attributes"] = attributes

    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service_name}},
                    ],
                },
                "scopeLogs": [
                    {"logRecords": [log_record]},
                ],
            },
        ],
    }


async def test_otlp_logs_basic(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json=_otlp_logs_payload("log-svc", "ERROR", "something broke"),
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["processed"] == 1

    # Verify persistence in telemetry_events table
    events = await _logs("log-svc")
    assert len(events) >= 1
    assert events[0]["severity"] == "ERROR"
    assert events[0]["body"] == "something broke"


async def test_otlp_logs_multiple_services(client: AsyncClient):
    key = await _create_key(client)

    payload = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "svc-x"}},
                    ],
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {"severityText": "WARN", "body": {"stringValue": "warn1"}},
                            {"severityText": "ERROR", "body": {"stringValue": "err1"}},
                        ],
                    },
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "svc-y"}},
                    ],
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {"severityText": "INFO", "body": {"stringValue": "info1"}},
                        ],
                    },
                ],
            },
        ],
    }

    resp = await client.post(
        "/v1/logs",
        json=payload,
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 3

    events_x = await _logs("svc-x")
    events_y = await _logs("svc-y")
    assert len(events_x) == 2
    assert len(events_y) == 1


async def test_otlp_logs_with_trace_context(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json=_otlp_logs_payload(
            "trace-log-svc",
            "DEBUG",
            "traced log",
            trace_id="abc123",
            span_id="def456",
        ),
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    events = await _logs("trace-log-svc")
    assert len(events) == 1
    assert events[0]["trace_id"] == "abc123"
    assert events[0]["span_id"] == "def456"


async def test_otlp_logs_empty_payload(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json={"resourceLogs": []},
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 0


# ── Structured bodies and attributes ─────────────────────────────────────────


def _record_payload(service_name: str, record: dict, resource: list | None = None) -> dict:
    """One log record, as sent, under a resource naming the service."""
    attributes = [{"key": "service.name", "value": {"stringValue": service_name}}, *(resource or [])]
    return {"resourceLogs": [{"resource": {"attributes": attributes}, "scopeLogs": [{"logRecords": [record]}]}]}


def _s(text: str) -> dict:
    return {"stringValue": text}


def _kvlist(**values: dict) -> dict:
    return {"kvlistValue": {"values": [{"key": k, "value": v} for k, v in values.items()]}}


def _array(*values: dict) -> dict:
    return {"arrayValue": {"values": list(values)}}


# A k8s event as the collector's object receivers send it: a kvlist body, keys out of order.
_EVENT = _kvlist(
    type=_s("Warning"),
    object=_kvlist(
        reason=_s("BackOff"),
        involvedObject=_kvlist(kind=_s("Pod"), name=_s("web-1")),
        ports=_array({"intValue": "80"}, {"intValue": "443"}),
        labels=_kvlist(),
        finalizers=_array(),
        note={},
    ),
    count={"intValue": "3"},
)


@pytest.mark.parametrize(("body", "stored"), [
    pytest.param(_s("plain text"), "plain text", id="string"),
    pytest.param(_kvlist(b={"intValue": "2"}, a=_s("x")), '{"a":"x","b":2}', id="kvlist"),
    pytest.param(
        _EVENT,
        '{"count":3,"object":{"finalizers":[],"involvedObject":{"kind":"Pod","name":"web-1"},'
        '"labels":{},"note":null,"ports":[80,443],"reason":"BackOff"},"type":"Warning"}',
        id="nested-kvlist-with-arrays-and-empties",
    ),
    pytest.param(_array(_s("a"), {"intValue": "1"}, {"boolValue": False}, {"doubleValue": 2.5}), '["a",1,false,2.5]',
                 id="array"),
    pytest.param({"intValue": "42"}, "42", id="int"),
    pytest.param({"intValue": "0"}, "0", id="zero"),
    pytest.param({"doubleValue": 1.5}, "1.5", id="double"),
    pytest.param({"boolValue": True}, "true", id="bool"),
    pytest.param({"boolValue": False}, "false", id="false"),
    pytest.param({"bytesValue": "aGVsbG8="}, "aGVsbG8=", id="bytes"),
    pytest.param(_kvlist(), "{}", id="empty-kvlist"),
    pytest.param(_array(), "[]", id="empty-array"),
    pytest.param(_s(""), "", id="empty-string"),
    pytest.param({}, "", id="nothing-set"),
    pytest.param(None, "", id="missing"),
])
async def test_every_body_type_is_stored_as_text_a_reader_can_parse(client: AsyncClient, body, stored):
    """A body that wasn't a string was stored as "": a kvlist, an array, a number, a bool or bytes."""
    record: dict = {"severityText": "INFO"}
    if body is not None:
        record["body"] = body
    service = f"body-{uuid.uuid4().hex[:8]}"
    key = await _create_key(client)

    resp = await client.post("/v1/logs", json=_record_payload(service, record), headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    [log] = await _logs(service)
    assert log["body"] == stored
    if stored.startswith(("{", "[")):
        assert json.dumps(json.loads(stored), separators=(",", ":"), sort_keys=True) == stored


async def test_a_structured_body_keeps_non_ascii_text_a_search_finds(client: AsyncClient):
    """JSON's default \\u escapes hid every non-ASCII word of a kvlist body from a text search."""
    service = f"utf8-{uuid.uuid4().hex[:8]}"
    key = await _create_key(client)
    record = {"body": _kvlist(msg=_s("café 错误"), tags=_array(_s("naïve")))}

    resp = await client.post("/v1/logs", json=_record_payload(service, record), headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    [log] = await _logs(service)
    assert log["body"] == '{"msg":"café 错误","tags":["naïve"]}'
    for word in ("café", "错误", "naïve"):
        found = await telemetry_store.search_logs(get_tenant_id(), LogQuery(service_name=service, text=word))
        assert [r.body for r in found] == [log["body"]], word


async def test_structured_attributes_are_kept_and_read_back_as_json(client: AsyncClient):
    """Array, kvlist and bytes attributes were dropped; they come back as spans' do."""
    service = f"attrs-{uuid.uuid4().hex[:8]}"
    key = await _create_key(client)
    record = {
        "severityText": "WARN",
        "body": _s("pod restarted"),
        "attributes": [
            {"key": "k8s.container.ports", "value": _array({"intValue": "8080"}, {"intValue": "9090"})},
            {"key": "k8s.object", "value": _kvlist(name=_s("web-1"), meta=_kvlist(uid=_s("u1"), gen={"intValue": "2"}))},
            {"key": "raw", "value": {"bytesValue": "AAE="}},
            {"key": "restarts", "value": {"intValue": "0"}},
            {"key": "ready", "value": {"boolValue": False}},
            {"key": "reason", "value": _s("")},
            {"key": "unset", "value": {}},
        ],
    }

    resp = await client.post("/v1/logs", json=_record_payload(service, record), headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    [log] = await _logs(service)
    assert log["attributes"] == {
        "k8s.container.ports": "[8080,9090]",
        "k8s.object": '{"meta":{"gen":2,"uid":"u1"},"name":"web-1"}',
        "raw": "AAE=",
        "restarts": 0,
        "ready": False,
        "reason": "",
    }


async def test_structured_resource_attributes_are_json_text_as_span_ingest_keeps_them(client: AsyncClient):
    """A structured resource value was dropped from a log; spans keep it as JSON text."""
    service = f"resource-{uuid.uuid4().hex[:8]}"
    key = await _create_key(client)
    resource = [
        {"key": "k8s.pod.labels", "value": _kvlist(app=_s("web"), tier=_s("front"))},
        {"key": "host.ips", "value": _array(_s("10.0.0.1"), _s("10.0.0.2"))},
        {"key": "service.version", "value": _s("1.2.0")},
    ]

    resp = await client.post(
        "/v1/logs", json=_record_payload(service, {"body": _s("hi")}, resource), headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    [log] = await _logs(service)
    assert log["resource_attributes"] == {
        "k8s.pod.labels": '{"app": "web", "tier": "front"}',
        "host.ips": '["10.0.0.1", "10.0.0.2"]',
        "service.version": "1.2.0",
    }


async def test_only_a_string_body_routes_agenttel_events(client: AsyncClient, monkeypatch):
    """A marker inside a map or list's JSON text, such as a k8s object's annotations, routes nothing."""
    got = []

    async def sink(event):
        got.append(event)

    monkeypatch.setattr(ingest_events, "_sink", sink)
    key = await _create_key(client)
    service = f"route-{uuid.uuid4().hex[:8]}"
    for body in (
        _kvlist(annotations=_kvlist(note=_s("agenttel.anomaly.detected"))),
        _array(_s("agenttel.slo.budget_alert")),
    ):
        resp = await client.post(
            "/v1/logs", json=_record_payload(service, {"body": body}), headers={"X-AgentTel-API-Key": key},
        )
        assert resp.status_code == 200
    assert got == []

    resp = await client.post(
        "/v1/logs", json=_record_payload(service, {"body": _s("agenttel.slo.budget_alert: burning fast")}),
        headers={"X-AgentTel-API-Key": key},
    )
    assert resp.status_code == 200
    assert [e.event_type for e in got] == [EventType.BUDGET_ZONE_CHANGED]


# ── k8s events ────────────────────────────────────────────────────────────────

# A core/v1 Event, as the collector's k8sobjects receiver sends it in watch mode.
_WATCHED_EVENT = _kvlist(
    type=_s("MODIFIED"),
    object=_kvlist(
        kind=_s("Event"),
        apiVersion=_s("v1"),
        metadata=_kvlist(name=_s("web-1.17a2"), namespace=_s("shop"), uid=_s("e-1")),
        involvedObject=_kvlist(kind=_s("Pod"), name=_s("web-1"), namespace=_s("shop")),
        reason=_s("BackOff"),
        message=_s("Back-off restarting failed container"),
        type=_s("Warning"),
        count={"intValue": "3"},
    ),
)
_CLUSTER = [{"key": "k8s.cluster.name", "value": _s("prod")}]


def _resource_logs(resource: list, *records: dict) -> dict:
    return {"resourceLogs": [{"resource": {"attributes": resource}, "scopeLogs": [{"logRecords": list(records)}]}]}


def _k8s_events_record(uid: str) -> tuple[list, dict]:
    """(resource, record) as the collector's k8s_events receiver sends an event."""
    resource = [
        *_CLUSTER,
        {"key": "k8s.object.kind", "value": _s("Deployment")},
        {"key": "k8s.object.name", "value": _s("checkout")},
    ]
    attributes = [
        {"key": "k8s.event.reason", "value": _s("ScalingReplicaSet")},
        {"key": "k8s.event.uid", "value": _s(uid)},
        {"key": "k8s.event.name", "value": _s("checkout.17a3")},
        {"key": "k8s.namespace.name", "value": _s("shop")},
        {"key": "k8s.event.count", "value": {"intValue": "2"}},
    ]
    record = {
        "severityText": "Normal", "severityNumber": 9, "body": _s("Scaled up replica set checkout-7d9f to 3"),
        "attributes": attributes,
    }
    return resource, record


async def _k8s_events(store, tenant: str) -> list:
    now = datetime.now(timezone.utc)
    return await store.k8s_events(tenant, K8sEventQuery(start=now - timedelta(days=1), end=now), now=now)


async def test_a_k8s_event_log_is_stored_as_a_log_and_as_an_event(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    key = await _create_key(client)
    resource, record = _k8s_events_record("e-2")
    payload = _resource_logs(_CLUSTER, {"body": _WATCHED_EVENT})
    payload["resourceLogs"] += _resource_logs(resource, record)["resourceLogs"]

    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    assert resp.json()["data"] == {"processed": 2, "rejected": 0}
    logs = await memory_telemetry_store.search_logs(isolated_test_tenant, LogQuery())
    assert len(logs) == 2  # each log stored as it would be without the event
    events = sorted(await _k8s_events(memory_telemetry_store, isolated_test_tenant), key=lambda e: e.uid)
    assert [(e.uid, e.cluster, e.namespace, e.object_kind, e.object_name, e.reason, e.type, e.count) for e in events] == [
        ("e-1", "prod", "shop", "pod", "web-1", "BackOff", "Warning", 3),
        ("e-2", "prod", "shop", "deployment", "checkout", "ScalingReplicaSet", "Normal", 2),
    ]
    for text in ("Back-off restarting failed container", "Scaled up replica set"):  # an event's text isn't kept
        assert all(text not in e.model_dump_json() for e in events), text
    assert {e.seen_at for e in events} == {log.timestamp for log in logs}


async def test_logs_that_carry_no_k8s_event_write_none(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch,
):
    calls = []

    async def write_k8s_events(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(memory_telemetry_store, "write_k8s_events", write_k8s_events)
    key = await _create_key(client)
    deleted = _kvlist(type=_s("DELETED"), object=_WATCHED_EVENT["kvlistValue"]["values"][1]["value"])
    payload = _resource_logs(
        _CLUSTER, {"body": _s("plain text")}, {"body": _kvlist(kind=_s("Pod"))}, {"body": deleted},
    )

    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 3
    assert calls == []


async def test_a_k8s_event_too_old_for_the_logs_makes_no_event(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    key = await _create_key(client)
    payload = _resource_logs(_CLUSTER, {"body": _WATCHED_EVENT, "timeUnixNano": "1"})

    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})

    assert resp.json()["data"] == {"processed": 0, "rejected": 1}
    assert memory_telemetry_store._k8s_events == {}


@pytest.mark.parametrize("time_field", ["timeUnixNano", "observedTimeUnixNano"])  # k8sobjects: observed only
async def test_a_failed_event_write_fails_the_request_and_a_resend_stores_each_once(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch, time_field,
):
    key = await _create_key(client)
    payload = _resource_logs(_CLUSTER, {"body": _WATCHED_EVENT, time_field: str(time.time_ns() - 10**9)})

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(memory_telemetry_store, "write_k8s_events", down)
    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})
    assert resp.status_code == 503
    monkeypatch.undo()
    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})
    assert resp.status_code == 200
    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})  # resent again
    assert resp.status_code == 200

    assert len(await memory_telemetry_store.search_logs(isolated_test_tenant, LogQuery())) == 1
    assert [e.uid for e in await _k8s_events(memory_telemetry_store, isolated_test_tenant)] == ["e-1"]
    assert len(memory_telemetry_store._k8s_events[isolated_test_tenant]) == 1


async def test_a_log_takes_its_time_else_its_observed_time_else_the_time_of_ingest(
    client: AsyncClient, isolated_test_tenant, memory_telemetry_store,
):
    key = await _create_key(client)
    before = datetime.now(timezone.utc)
    sent, observed = before - timedelta(minutes=20), before - timedelta(minutes=10)

    def nanos(when: datetime) -> str:
        return str(int(when.timestamp()) * 10**9)

    payload = _resource_logs(
        [{"key": "service.name", "value": _s("svc")}],
        {"body": _s("both"), "timeUnixNano": nanos(sent), "observedTimeUnixNano": nanos(observed)},
        {"body": _s("observed"), "observedTimeUnixNano": nanos(observed)},
        {"body": _s("neither")},
    )
    resp = await client.post("/v1/logs", json=payload, headers={"X-AgentTel-API-Key": key})

    assert resp.status_code == 200
    logs = await memory_telemetry_store.search_logs(isolated_test_tenant, LogQuery())
    times = {log.body: log.timestamp for log in logs}
    assert times["both"] == sent.replace(microsecond=0)
    assert times["observed"] == observed.replace(microsecond=0)
    assert times["neither"] >= before
