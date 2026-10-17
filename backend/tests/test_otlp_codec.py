"""OTLP/HTTP codec: protobuf and JSON bodies, gzip, limits and replies (no database)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest as LogsPb,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest as MetricsPb,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest as TracesPb,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse

from agenttel_server.api.otlp_codec import (
    MAX_BODY_BYTES,
    PROTOBUF,
    PROTOBUF_BODY_DOC,
    OtlpRoute,
    decode_otlp_request,
)
from agenttel_server.models.otlp import (
    ExportLogsServiceRequest,
    ExportMetricsServiceRequest,
    ExportTraceServiceRequest,
)

FIXTURES = Path(__file__).parent / "fixtures" / "otlp"


def _request(body: bytes, content_type: str | None, encoding: str | None = None) -> Request:
    headers = []
    if content_type:
        headers.append((b"content-type", content_type.encode()))
    if encoding:
        headers.append((b"content-encoding", encoding.encode()))
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers}, receive)


@pytest.mark.parametrize(("name", "proto_cls", "model"), [
    ("traces_min", TracesPb, ExportTraceServiceRequest),
    ("metrics_min", MetricsPb, ExportMetricsServiceRequest),
    ("logs_min", LogsPb, ExportLogsServiceRequest),
])
async def test_protobuf_and_json_twins_decode_to_the_same_model(name, proto_cls, model):
    pb = await decode_otlp_request(_request((FIXTURES / f"{name}.pb").read_bytes(), PROTOBUF), proto_cls)
    js = await decode_otlp_request(
        _request((FIXTURES / f"{name}.json").read_bytes(), "application/json"), proto_cls,
    )
    assert model.model_validate(pb) == model.model_validate(js)


async def test_protobuf_ids_become_lowercase_hex():
    data = await decode_otlp_request(
        _request((FIXTURES / "traces_min.pb").read_bytes(), PROTOBUF), TracesPb,
    )
    spans = data["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert spans[0]["traceId"] == "5b8efff798038103d269b633813fc60c"
    assert spans[1]["spanId"] == "eee19b7ec3c1b175"
    assert spans[1]["parentSpanId"] == "eee19b7ec3c1b174"


async def test_gzip_protobuf_decodes_like_plain_protobuf():
    raw = (FIXTURES / "traces_min.pb").read_bytes()
    plain = await decode_otlp_request(_request(raw, PROTOBUF), TracesPb)
    zipped = await decode_otlp_request(_request(gzip.compress(raw), PROTOBUF, "gzip"), TracesPb)
    assert zipped == plain


async def test_content_type_parameters_are_ignored():
    raw = (FIXTURES / "traces_min.json").read_bytes()
    data = await decode_otlp_request(_request(raw, "application/json; charset=utf-8"), TracesPb)
    assert data["resourceSpans"]


@pytest.mark.parametrize(("body", "content_type", "encoding", "status"), [
    (b"hello", "text/plain", None, 415),
    (b"{}", "application/json", "br", 415),
    (gzip.compress(b"\0" * (MAX_BODY_BYTES + 1)), PROTOBUF, "gzip", 413),
    (b"\0" * (MAX_BODY_BYTES + 1), PROTOBUF, None, 413),
    (b"\xff\xff\xff\xff", PROTOBUF, None, 400),
    (b"not gzip", PROTOBUF, "gzip", 400),
    (gzip.compress(b"x" * 1000)[:20], PROTOBUF, "gzip", 400),
    (b"{not json", "application/json", None, 400),
    (b"[1, 2]", "application/json", None, 400),
])
async def test_bad_bodies_are_rejected_with_a_clear_status(body, content_type, encoding, status):
    with pytest.raises(HTTPException) as exc:
        await decode_otlp_request(_request(body, content_type, encoding), TracesPb)
    assert exc.value.status_code == status
    assert exc.value.detail


# --- OtlpRoute on a tiny app -------------------------------------------------


def _app() -> FastAPI:
    router = APIRouter(route_class=OtlpRoute)

    @router.post("/v1/traces", openapi_extra=PROTOBUF_BODY_DOC)
    async def traces(body: ExportTraceServiceRequest) -> dict:
        spans = [s for rs in body.resource_spans for ss in rs.scope_spans for s in ss.spans]
        return {"data": {"names": [s.name for s in spans]}, "error": None}

    @router.post("/other")
    async def other(body: dict) -> dict:
        return {"seen": body}

    app = FastAPI()
    app.include_router(router)
    return app


async def _post(path: str, content: bytes, headers: dict[str, str]):
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test") as client:
        return await client.post(path, content=content, headers=headers)


async def test_protobuf_request_gets_a_protobuf_reply():
    resp = await _post("/v1/traces", (FIXTURES / "traces_min.pb").read_bytes(), {"Content-Type": PROTOBUF})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == PROTOBUF
    ExportTraceServiceResponse().ParseFromString(resp.content)  # a valid (empty) response


async def test_gzip_json_request_gets_a_json_reply():
    body = gzip.compress((FIXTURES / "traces_min.json").read_bytes())
    resp = await _post("/v1/traces", body, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.json()["data"]["names"] == ["GET /orders", "GET /orders/{id}"]


async def test_plain_json_passes_through_untouched():
    resp = await _post("/v1/traces", (FIXTURES / "traces_min.json").read_bytes(), {"Content-Type": "application/json"})
    assert resp.json()["data"]["names"] == ["GET /orders", "GET /orders/{id}"]


async def test_paths_without_an_otlp_signal_are_left_alone():
    resp = await _post("/other", json.dumps({"a": 1}).encode(), {"Content-Type": "application/json"})
    assert resp.json() == {"seen": {"a": 1}}


async def test_codec_errors_reach_the_client():
    resp = await _post("/v1/traces", b"\xff\xff", {"Content-Type": PROTOBUF})
    assert resp.status_code == 400
    assert "Invalid protobuf" in resp.json()["detail"]


def test_openapi_lists_both_media_types():
    content = _app().openapi()["paths"]["/v1/traces"]["post"]["requestBody"]["content"]
    assert set(content) == {"application/json", PROTOBUF}
    assert "$ref" in content["application/json"]["schema"]
