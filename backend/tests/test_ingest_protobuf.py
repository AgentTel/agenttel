"""/v1/traces, /v1/metrics and /v1/logs take protobuf exactly as they take OTLP/JSON.

Each fixture is sent twice, as protobuf and as its JSON twin, and what the
route hands to the pipeline is captured and compared.
"""

from __future__ import annotations

from pathlib import Path

from httpx import AsyncClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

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

    async def capture(batch):
        rows.append(sorted(batch))

    async def ignore(batch):
        return None

    monkeypatch.setattr(ingest_metrics.storage, "record_metrics_batch", capture)
    monkeypatch.setattr(ingest_metrics.storage, "record_timeseries_batch", ignore)
    pb, js = await _send_both(client, "/v1/metrics", "metrics_min", await _key(client))

    assert pb.status_code == 200 and js.status_code == 200
    assert len(rows) == 2 and rows[0]
    assert rows[0] == rows[1]


async def test_logs_protobuf_stores_like_json(client: AsyncClient, monkeypatch):
    events: list[dict] = []

    async def capture(**kwargs):
        kwargs.pop("event_id")  # random per event
        events.append(kwargs)

    monkeypatch.setattr(ingest_logs.storage, "save_telemetry_event", capture)
    pb, js = await _send_both(client, "/v1/logs", "logs_min", await _key(client))

    assert pb.status_code == 200 and js.status_code == 200
    assert len(events) == 2
    assert events[0] == events[1]
    assert events[0]["trace_id"] == "5b8efff798038103d269b633813fc60c"


async def test_unsupported_content_type_is_415(client: AsyncClient):
    resp = await client.post(
        "/v1/traces", content=b"hello", headers={"Content-Type": "text/plain", **await _key(client)},
    )
    assert resp.status_code == 415
