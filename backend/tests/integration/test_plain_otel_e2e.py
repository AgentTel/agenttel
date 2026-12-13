"""A vanilla OpenTelemetry app, default exporter, no AgentTel SDK → correct error rates and sane SLOs.

    OTel SDK (BatchSpanProcessor, OTLPSpanExporter: http/protobuf, one of them gzip)
        │  real HTTP, no agenttel.* attributes
        ▼
    uvicorn on a free port, serving the app in this test's event loop
        │  /v1/traces → error counters + p99 sketches
        ▼
    one flush + aggregate pass → computed_error_rate, computed_latency_p99_ms
        ▼
    SLO agent, heuristic path (LLM unavailable) → availability proposals where 1,000 spans decide them;
                                                   latency waits for 5 hours with requests, and says why

uvicorn shares the test's event loop (lifespan off), so it uses the storage the
test fixtures already set up; the SDK exports from a worker thread meanwhile.
"""

from __future__ import annotations

import asyncio
import socket
import time

import pytest
import uvicorn
from httpx import AsyncClient
from opentelemetry.exporter.otlp.proto.http import Compression
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import sketch_aggregator
from agenttel_server.platform.telemetry.sketches import sketch_store

SPANS_PER_OPERATION = 1_000
# (service, operation, how errors show up, error every N spans)
OPERATIONS = [
    ("checkout-svc", "POST /checkout", "status", 50),  # 2% via span status ERROR
    ("checkout-svc", "GET /cart", "http503", 50),  # 2% via SERVER spans answering 503
    ("catalog-svc", "GET /products", "status", 100),  # 1%
    ("catalog-svc", "GET /health", None, 0),  # no errors
]
# Whose availability 1,000 spans decide at 95% (agents/slo/sample.py): none failed of 1,000 support
# 99.55%, at or over the standard tier's 99.5%. 1% failing could still be a 99.5% operation. 2% is
# below it, but its target from the bound (92.5%) is seven 0.5-point steps under the target from its
# measured rate (96%), so those wait for more requests.
DECIDED = {("catalog-svc", "GET /health")}


@pytest.fixture(autouse=True)
def _clean_streaming_state():
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    yield
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture
async def server_url():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task


def _emit(endpoint: str, headers: dict[str, str]) -> None:
    """The instrumented app: plain OTel SDK, default exporter, nothing AgentTel-specific."""
    providers = []
    for service, compression in (("checkout-svc", Compression.Gzip), ("catalog-svc", Compression.NoCompression)):
        provider = TracerProvider(resource=Resource.create({"service.name": service}))
        exporter = OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", headers=headers, compression=compression)
        provider.add_span_processor(BatchSpanProcessor(exporter, max_queue_size=4096, max_export_batch_size=256))
        providers.append((service, provider))

    now = time.time_ns()
    for service, provider in providers:
        tracer = provider.get_tracer("e2e")
        for svc, op, how, every in OPERATIONS:
            if svc != service:
                continue
            for i in range(SPANS_PER_OPERATION):
                failed = bool(every) and i % every == 0
                start = now - (SPANS_PER_OPERATION - i) * 1_000_000  # spread over the last second
                span = tracer.start_span(op, kind=SpanKind.SERVER, start_time=start)
                if how == "http503":
                    span.set_attribute("http.response.status_code", 503 if failed else 200)
                elif how == "status" and failed:
                    span.set_status(Status(StatusCode.ERROR))
                span.end(end_time=start + (20 + i % 60) * 1_000_000)  # 20–79 ms
    for _, provider in providers:
        assert provider.force_flush(30_000)
        provider.shutdown()


async def test_plain_otel_app_gets_real_error_rates_and_sane_slos(client: AsyncClient, server_url, isolated_test_tenant, monkeypatch):
    key = (await client.post(
        "/api/data-sources/keys", json={"name": "e2e", "client_name": "e2e", "environment": "test"},
    )).json()["data"]["raw_key"]
    headers = {"X-AgentTel-API-Key": key, "X-Test-Tenant": isolated_test_tenant}

    await asyncio.to_thread(_emit, server_url, headers)
    await sketch_aggregator._flush_once()
    await sketch_aggregator._aggregate_once()

    for svc, op, _, every in OPERATIONS:
        metrics = await storage.get_metrics(svc, op)
        assert metrics, f"nothing stored for {svc} {op}"
        expected = (1 / every) if every else 0.0
        assert metrics["computed_error_rate"] == pytest.approx(expected, abs=0.005), (svc, op)
        assert 20 <= metrics["computed_latency_p99_ms"] <= 85, (svc, op)
        assert "error_rate" not in metrics  # no SDK attributes were sent
        assert metrics["computed_span_count"] == SPANS_PER_OPERATION

    def no_llm(scope):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)
    agent = SloAgent()
    reasoned = await agent.reason(await agent.observe())
    proposals = {(p["service"], p["operation"], p["type"]): p for p in reasoned["proposals"]}
    waiting = {
        (s["service"], s["operation"]): (s["target"], s["hourly_readings"] <= 1)
        for s in reasoned["skipped_proposals"] if s["slo_type"] == "latency"
    }

    for svc, op, _, every in OPERATIONS:
        # A second of requests (in this hour, or across its top) and no baseline: no normal p99 to
        # cap a latency target at yet.
        assert (svc, op, "latency") not in proposals
        assert waiting[(svc, op)] == (None, True)
        availability = proposals.get((svc, op, "availability"))
        if (svc, op) not in DECIDED:
            assert availability is None, (svc, op)
            continue
        assert availability, f"no availability proposal for {svc} {op}: {list(proposals)}"
        assert availability["target"] < 1.0
        assert availability["target"] <= 0.999  # the standard tier ceiling
        measured = 1 - (1 / every if every else 0.0)
        assert availability["baseline"] == pytest.approx(measured, abs=0.005)
        assert availability["target"] < measured  # under the 100% measured: from the 95% bound on 0 in 1,000
        # Minutes of data, no baseline yet: provisional (a flag, not a note in the reasoning).
        assert availability["confidence"] <= 0.6
        assert availability["provisional"] is True
        assert "provisional" not in availability["reasoning"].lower()
