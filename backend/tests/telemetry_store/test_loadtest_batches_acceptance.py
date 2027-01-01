"""The load harness's golden batches (scripts/loadtest/testdata/batch-*), through the app's own ingest, on every store.

    protobuf, protobuf gzip, JSON ── every span moved by one offset, so the first starts a minute ago ──▶ POST /v1/traces
        ──▶ 200; every span accepted, none rejected, truncated or renamed
        ──▶ the batch's service and operations discovered
        ──▶ each span stored with weight 1/p, p the generator's head-sampling ratio (its th)
        ──▶ the failed SERVER spans, and only they, are errors by the server's rule
        ──▶ each service that calls its database has a database edge

So the server's rules check what the generator makes, and a change to either that breaks the other shows here.
"""

from __future__ import annotations

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import AsyncClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from prometheus_client import REGISTRY

from agenttel_server.data.storage import storage
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore

ROOT = Path(__file__).resolve().parents[3]
BATCHES = sorted(ROOT.glob("scripts/loadtest/testdata/batch-*"))
# The golden batches' --sample-ratio (GoldenConfig in scripts/loadtest/fleet): th "c", so each span stands for 4.
SAMPLE_RATIO = 0.25
STATUS_ERROR = 2
SPAN_KIND_CLIENT = 3


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def store(request):
    if request.param == "memory":
        chosen = MemoryTelemetryStore()
    elif request.param == "postgres":
        chosen = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        chosen = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(chosen)
    yield chosen
    telemetry_store.set_backend(previous)


def _counter(outcome: str) -> float:
    return REGISTRY.get_sample_value("agenttel_ingest_spans_total", {"outcome": outcome}) or 0.0


def _spans_of_json(body: dict) -> list[dict]:
    return [s for rs in body["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]]


def _moved(path: Path) -> tuple[bytes, dict[str, str], list[dict]]:
    """The batch with every span moved so the first starts a minute ago; its headers; its spans as plain dicts
    (hex ids, service, name, kind, status, trace state)."""
    raw = path.read_bytes()
    zipped = "gzip" in path.name
    if zipped:
        raw = gzip.decompress(raw)
    now_ns = int(datetime.now(timezone.utc).timestamp() * 1e9)
    if path.suffix == ".json":
        body = json.loads(raw)
        spans = _spans_of_json(body)
        offset = now_ns - 60 * 10**9 - min(int(s["startTimeUnixNano"]) for s in spans)
        for s in spans:
            s["startTimeUnixNano"] = str(int(s["startTimeUnixNano"]) + offset)
            s["endTimeUnixNano"] = str(int(s["endTimeUnixNano"]) + offset)
        out = json.dumps(body).encode()
        headers = {"Content-Type": "application/json"}
        plain = [{
            "trace_id": s["traceId"].lower(), "span_id": s["spanId"].lower(), "name": s["name"], "kind": s["kind"],
            "status": (s.get("status") or {}).get("code", 0), "trace_state": s.get("traceState", ""),
            "service": _service(rs), "root": not s.get("parentSpanId"),
        } for rs in body["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]]
    else:
        request = ExportTraceServiceRequest()
        request.ParseFromString(raw)
        spans = [s for rs in request.resource_spans for ss in rs.scope_spans for s in ss.spans]
        offset = now_ns - 60 * 10**9 - min(s.start_time_unix_nano for s in spans)
        for s in spans:
            s.start_time_unix_nano += offset
            s.end_time_unix_nano += offset
        out = request.SerializeToString()
        headers = {"Content-Type": "application/x-protobuf"}
        plain = [{
            "trace_id": s.trace_id.hex(), "span_id": s.span_id.hex(), "name": s.name, "kind": s.kind,
            "status": s.status.code, "trace_state": s.trace_state,
            "service": next(a.value.string_value for a in rs.resource.attributes if a.key == "service.name"),
            "root": not s.parent_span_id,
        } for rs in request.resource_spans for ss in rs.scope_spans for s in ss.spans]
    if zipped:
        out = gzip.compress(out)
        headers["Content-Encoding"] = "gzip"
    return out, headers, plain


def _service(resource_spans: dict) -> str:
    return next(a["value"]["stringValue"] for a in resource_spans["resource"]["attributes"] if a["key"] == "service.name")


def test_the_harness_has_its_three_golden_batches():
    assert [p.name for p in BATCHES] == ["batch-json.json", "batch-protobuf-gzip.bin", "batch-protobuf.bin"]


@pytest.mark.parametrize("name", ["batch-json.json", "batch-protobuf-gzip.bin", "batch-protobuf.bin"])
async def test_a_golden_batch_is_taken_whole_by_the_servers_rules(
    name, store, client: AsyncClient, isolated_test_tenant,
):
    assert len(BATCHES) == 3, f"the harness's golden batches: {[p.name for p in BATCHES]}"
    [path] = [p for p in BATCHES if p.name == name]
    body, headers, spans = _moved(path)
    assert spans and all(s["trace_state"] == "ot=th:c" for s in spans), "every span carries the generator's th"
    before = {o: _counter(o) for o in ("accepted", "rejected", "truncated", "renamed")}

    response = await client.post("/v1/traces", content=body, headers=headers)

    assert response.status_code == 200, response.text[:300]
    after = {o: _counter(o) - before[o] for o in before}
    assert after == {"accepted": len(spans), "rejected": 0, "truncated": 0, "renamed": 0}

    set_tenant_id(isolated_test_tenant)
    services = {s["service"] for s in spans}
    for service in services:
        assert await storage.get_service(service) is not None, service
        known = {o.name for o in await storage.get_operations(service)}
        assert {s["name"] for s in spans if s["service"] == service} <= known

    stored = {}
    for trace_id in {s["trace_id"] for s in spans}:
        for record in await telemetry_store.get_trace(isolated_test_tenant, trace_id):
            stored[record.span_id] = record
    assert set(stored) == {s["span_id"] for s in spans}
    failed_roots = 0
    for s in spans:
        record = stored[s["span_id"]]
        assert record.operation_name == s["name"], "nothing renamed"
        assert record.sample_weight == pytest.approx(1 / SAMPLE_RATIO, rel=1e-9)
        failed = s["status"] == STATUS_ERROR
        assert record.is_error is failed, (s["name"], s["kind"], s["status"])
        failed_roots += failed and s["root"]
    assert failed_roots > 0 and failed_roots == sum(s["status"] == STATUS_ERROR for s in spans)

    # Database children carry db.system as well as db.system.name, so each caller has a database edge weighed 1/p.
    db_calls: dict[str, int] = {}
    for s in spans:
        if s["kind"] == SPAN_KIND_CLIENT and s["name"].startswith("SELECT "):
            db_calls[s["service"]] = db_calls.get(s["service"], 0) + 1
    assert db_calls, "the batch has database children"
    now = datetime.now(timezone.utc)
    edges = await telemetry_store.service_edges(isolated_test_tenant, now - timedelta(minutes=10), now)
    databases = {e.source: e.calls for e in edges if e.kind == "database"}
    assert databases == pytest.approx({svc: n / SAMPLE_RATIO for svc, n in db_calls.items()})
