"""/v1/traces, /v1/metrics and /v1/logs take protobuf exactly as they take OTLP/JSON.

Each fixture is sent twice, as protobuf and as its JSON twin, and what the
route hands to the pipeline is captured and compared.
"""

from __future__ import annotations

import math
from pathlib import Path

from google.protobuf.json_format import MessageToDict
from httpx import AsyncClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, ArrayValue, KeyValue, KeyValueList
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
from opentelemetry.proto.metrics.v1.metrics_pb2 import (
    Metric,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.proto.resource.v1.resource_pb2 import Resource

from agenttel_server.api import ingest, ingest_logs, ingest_metrics
from agenttel_server.platform.telemetry.ingestion import IngestOutcome

FIXTURES = Path(__file__).parent / "fixtures" / "otlp"
PROTOBUF = {"Content-Type": "application/x-protobuf"}
JSON = {"Content-Type": "application/json"}


async def _key(client: AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "protobuf-test-key", "client_name": "TestClient", "environment": "test"},
    )
    return {"X-AgentTel-API-Key": resp.json()["data"]["raw_key"]}


async def _send_both(client: AsyncClient, path: str, name: str, auth: dict[str, str]):
    pb = await client.post(path, content=(FIXTURES / f"{name}.pb").read_bytes(), headers={**PROTOBUF, **auth})
    js = await client.post(path, content=(FIXTURES / f"{name}.json").read_bytes(), headers={**JSON, **auth})
    return pb, js


async def test_traces_protobuf_reaches_ingestion_like_json(client: AsyncClient, monkeypatch):
    seen: list[list[dict]] = []

    async def capture(spans):
        seen.append(spans)
        return IngestOutcome(accepted=len(spans))

    monkeypatch.setattr(ingest.telemetry_ingestion, "ingest", capture)
    pb, js = await _send_both(client, "/v1/traces", "traces_min", await _key(client))

    assert pb.status_code == 200 and js.status_code == 200
    assert pb.headers["content-type"] == "application/x-protobuf"
    ExportTraceServiceResponse().ParseFromString(pb.content)
    assert len(seen) == 2 and len(seen[0]) == 2
    assert seen[0] == seen[1]
    assert seen[0][1]["status_code"] == 2  # OTLP STATUS_CODE_ERROR survives the trip
    assert seen[0][1]["span_kind"] == "SERVER"
    assert seen[0][1]["parent_span_id"] == "eee19b7ec3c1b174"


async def test_metrics_protobuf_stores_like_json(client: AsyncClient, monkeypatch):
    rows: list[list] = []

    async def capture(tenant_id, points, *, dedup_token=None):
        rows.append(sorted(p.model_dump_json() for p in points))

    monkeypatch.setattr(ingest_metrics.telemetry_store.backend, "write_metric_points", capture)
    monkeypatch.setattr(ingest_metrics.settings, "retention_raw_days", 36500)  # the fixtures' points are old
    pb, js = await _send_both(client, "/v1/metrics", "metrics_min", await _key(client))

    assert pb.status_code == 200 and js.status_code == 200
    assert len(rows) == 2 and rows[0]
    assert rows[0] == rows[1]


async def test_logs_protobuf_stores_like_json(client: AsyncClient, monkeypatch):
    batches: list[list] = []

    async def capture(tenant_id, records, *, dedup_token=None):
        batches.append([r.model_dump() for r in records])

    monkeypatch.setattr(ingest_logs.telemetry_store.backend, "write_logs", capture)
    monkeypatch.setattr(ingest_logs.settings, "retention_event_days", 36500)  # the fixtures' records are old
    pb, js = await _send_both(client, "/v1/logs", "logs_min", await _key(client))

    assert pb.status_code == 200 and js.status_code == 200
    assert len(batches) == 2 and batches[0]
    assert batches[0] == batches[1]
    assert batches[0][0]["trace_id"] == "5b8efff798038103d269b633813fc60c"


async def test_a_kvlist_log_body_and_structured_attributes_arrive_from_protobuf_as_from_json(
    client: AsyncClient, monkeypatch,
):
    """MessageToDict hands the route kvlist, array and bytes values; they're stored as JSON's twin is."""
    batches: list[list] = []

    async def capture(tenant_id, records, *, dedup_token=None):
        batches.append([r.model_dump(exclude={"timestamp"}) for r in records])

    monkeypatch.setattr(ingest_logs.telemetry_store.backend, "write_logs", capture)
    body = AnyValue(kvlist_value=KeyValueList(values=[
        KeyValue(key="reason", value=AnyValue(string_value="BackOff")),
        KeyValue(key="count", value=AnyValue(int_value=3)),
        KeyValue(key="ports", value=AnyValue(array_value=ArrayValue(values=[AnyValue(int_value=80)]))),
        KeyValue(key="labels", value=AnyValue(kvlist_value=KeyValueList())),
    ]))
    attributes = [
        KeyValue(key="tags", value=AnyValue(array_value=ArrayValue(values=[AnyValue(string_value="a")]))),
        KeyValue(key="raw", value=AnyValue(bytes_value=b"\x00\x01")),
    ]
    resource = Resource(attributes=[KeyValue(key="service.name", value=AnyValue(string_value="pb-svc"))])
    message = ExportLogsServiceRequest(resource_logs=[ResourceLogs(resource=resource, scope_logs=[
        ScopeLogs(log_records=[LogRecord(severity_text="WARN", body=body, attributes=attributes)]),
    ])])
    auth = await _key(client)

    pb = await client.post("/v1/logs", content=message.SerializeToString(), headers={**PROTOBUF, **auth})
    js = await client.post("/v1/logs", json=MessageToDict(message), headers=auth)

    assert pb.status_code == 200 and js.status_code == 200
    assert len(batches) == 2 and batches[0] == batches[1]
    [record] = batches[0]
    assert record["body"] == '{"count":3,"labels":{},"ports":[80],"reason":"BackOff"}'
    assert record["attributes"] == {"tags": ["a"], "raw": "AAE="}


async def test_k8s_metrics_arrive_from_protobuf_as_from_json(client: AsyncClient, monkeypatch):
    """A k8s resource with no service.name, its points' attributes and a NaN, from both encodings alike."""
    batches: list[list] = []

    async def capture(tenant_id, points, *, dedup_token=None):
        batches.append([p.model_dump(exclude={"timestamp"}) for p in points])

    monkeypatch.setattr(ingest_metrics.telemetry_store.backend, "write_k8s_metric_points", capture)
    resource = Resource(attributes=[
        KeyValue(key="k8s.namespace.name", value=AnyValue(string_value="shop")),
        KeyValue(key="k8s.pod.name", value=AnyValue(string_value="checkout-1")),
        KeyValue(key="k8s.container.name", value=AnyValue(string_value="app")),
    ])
    # A delta sum, stored as sent (a cumulative one's first point is only its stream's reference).
    io = Metric(name="container.network.io", sum=Sum(is_monotonic=True, aggregation_temporality=1, data_points=[
        NumberDataPoint(as_int=1200, attributes=[KeyValue(key="direction", value=AnyValue(string_value="receive"))]),
        NumberDataPoint(as_double=math.nan),
    ]))
    message = ExportMetricsServiceRequest(resource_metrics=[
        ResourceMetrics(resource=resource, scope_metrics=[ScopeMetrics(metrics=[io])]),
    ])
    auth = await _key(client)

    pb = await client.post("/v1/metrics", content=message.SerializeToString(), headers={**PROTOBUF, **auth})
    # OTLP/JSON sends enums as numbers (aggregationTemporality).
    js = await client.post("/v1/metrics", json=MessageToDict(message, use_integers_for_enums=True), headers=auth)

    assert pb.status_code == 200 and js.status_code == 200, js.text
    assert len(batches) == 2 and batches[0] == batches[1]
    [point] = batches[0]
    assert (point["object_kind"], point["object_name"], point["pod"], point["metric_name"]) == (
        "container", "app", "checkout-1", "container.network.io",
    )
    assert point["attributes"] == {"direction": "receive"} and point["value"] == 1200.0
    assert js.json()["data"] == {"processed": 1, "dropped": 1, "rejected": 0}


async def test_unsupported_content_type_is_415(client: AsyncClient):
    resp = await client.post(
        "/v1/traces", content=b"hello", headers={"Content-Type": "text/plain", **await _key(client)},
    )
    assert resp.status_code == 415
