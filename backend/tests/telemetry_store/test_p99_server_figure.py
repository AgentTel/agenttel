"""Every p99 a person or an agent reads comes from the server's own figure first, on a plain OTel app.

The demo's shape: SERVER spans with standard attributes only (no agenttel.* key), so the SDK's
``latency_p99_ms`` never exists and every p99 has to be the server's. On every store:

    spans now ──▶ sketches ──▶ aggregate: computed_latency_p99_ms ──▶ derive: the operations rows
        live ............ the chat, the Services pages and an agent's tool read the same p99
        traffic stopped . the 5-minute window is empty and the aggregator writes 0, "no figure": the
                          chat read that as max_p99=0.0ms beside its operations' p99s, while the SLO
                          agent proposed latency targets; a custom agent's "under" rule fired on 0
    spans 20 min old ─▶ too late for the sketches, so nothing ever measured a p99: null where a
                        reading would be, never 0 ms, and no rule decides on it
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.api import chat as chat_module
from agenttel_server.platform.telemetry import sketch_aggregator as aggregator_module
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.query import query_engine
from agenttel_server.platform.telemetry.sketch_aggregator import sketch_aggregator
from agenttel_server.platform.telemetry.sketches import current_minute_bucket, sketch_store
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from tests.integration.test_plain_otel_error_budget_e2e import PROTOBUF, _ago

SERVICE = "checkout"
CHECKOUT, ORDERS = "POST /checkout", "GET /orders/{id}"
# 90 requests at 180 ms and 10 at 740 ms: the p99 is the slow tail, about 740 ms, for the
# operation and for the whole service (the Services pages read all of its requests).
CHECKOUT_MS = [180] * 90 + [740] * 10
ORDERS_MS = [35] * 100
P99_LOW, P99_HIGH = 700.0, 800.0


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def on(request):
    """Each store behind the proxy ingest and the derive pass go through, for this test."""
    if request.param == "memory":
        store = MemoryTelemetryStore()
    elif request.param == "postgres":
        store = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        store = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


@pytest.fixture(autouse=True)
def _clean_streaming_state():
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    yield
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch):
    """No real model: a stand-in that answers with the prompt it was given, so the reply is the context the
    chat read. Other tests can import it by this name, so keep the name."""

    class Model:
        async def complete(self, *, system_prompt: str, user_message: str, **_: object) -> SimpleNamespace:
            return SimpleNamespace(content=user_message)

    monkeypatch.setattr(chat_module, "get_provider", lambda: Model())


async def _send(client: AsyncClient, at, operation: str, millis: list[int]) -> None:
    """SERVER spans ending at ``at``, encoded as the default OTLP/HTTP exporter sends them."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": SERVICE}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("demo")
    end = int(at.timestamp() * 1e9)
    for ms in millis:
        span = tracer.start_span(
            operation, kind=SpanKind.SERVER, start_time=end - ms * 1_000_000,
            attributes={"http.request.method": operation.split()[0], "http.response.status_code": 200},
        )
        span.end(end_time=end)
    finished = exporter.get_finished_spans()
    assert not [k for s in finished for k in {**s.attributes, **s.resource.attributes} if k.startswith("agenttel.")]
    response = await client.post("/v1/traces", content=encode_spans(finished).SerializeToString(), headers=PROTOBUF)
    assert response.status_code == 200, response.text


async def _traffic(client: AsyncClient, at) -> None:
    await _send(client, at, CHECKOUT, CHECKOUT_MS)
    await _send(client, at, ORDERS, ORDERS_MS)


async def _worker_pass(tenant_id: str) -> None:
    """What the worker does every 15 s: the sketch aggregate pass, then the derive pass."""
    await sketch_aggregator._flush_once()
    await sketch_aggregator._aggregate_once()
    await derive_pass.derive_tenant(tenant_id)


async def _traffic_stopped(monkeypatch, tenant_id: str) -> None:
    """Ten minutes on: the aggregator's 5-minute window holds none of the spans, so it writes 0."""
    later = current_minute_bucket() + 10
    monkeypatch.setattr(aggregator_module, "current_minute_bucket", lambda: later)
    await sketch_aggregator._aggregate_once()
    await derive_pass.derive_tenant(tenant_id)


async def _chat(client: AsyncClient) -> str:
    response = await client.post("/api/chat", json={"message": "How is latency? p99 per service"})
    assert response.status_code == 200, response.text
    return response.json()["data"]["reply"]


def _record(reply: str, name: str) -> dict:
    """The service or operation ``name`` in the context the chat gave the model: its fenced JSON block."""
    context = json.loads(reply.split("```json\n", 1)[1].split("\n```", 1)[0])
    records = [*context.get("services", []), *(op for ops in context.get("operations", {}).values() for op in ops)]
    [found] = [r for r in records if r["name"] == name]
    return found


def _line(reply: str, start: str) -> dict:
    """``_record`` by the start of the line the context once gave it ("POST /checkout:"). Other
    tests can import it by this name, so keep the name."""
    return _record(reply, start.removesuffix(":"))


def _ms_after(record: dict, key: str) -> float:
    return float(str(record[key]).removesuffix("ms"))


def _latency_rule_agent() -> CustomAgent:
    """A person's rule: tell me when checkout answers in under 50 ms."""
    return CustomAgent({
        "agent_id": "custom-fast-checkout", "name": "Fast checkout", "target_services": [SERVICE],
        "rules": [{"name": "fast", "metric": "latency_p99", "condition": "lt", "threshold": 50.0}],
    })


async def _custom_violations() -> list[dict]:
    agent = _latency_rule_agent()
    reasoned = await agent.reason(await agent.observe())
    return [v for v in reasoned["violations"] if v["operation"] == CHECKOUT]


# --- live traffic: one p99 everywhere -------------------------------------------------------


async def test_live_traffic_every_reader_reads_the_server_p99(on, client: AsyncClient, isolated_test_tenant):
    await _traffic(client, _ago(seconds=5))
    await _worker_pass(isolated_test_tenant)

    reply = await _chat(client)
    assert P99_LOW < _ms_after(_record(reply, SERVICE), "max_p99") < P99_HIGH
    assert P99_LOW < _ms_after(_record(reply, CHECKOUT), "p99") < P99_HIGH

    services = (await client.get("/api/services")).json()["data"]
    [listed] = [s for s in services if s["name"] == SERVICE]
    assert P99_LOW < listed["p99_ms"] < P99_HIGH
    detail = (await client.get(f"/api/services/{SERVICE}")).json()["data"]
    [operation] = [o for o in detail["operations"] if o["name"] == CHECKOUT]
    assert P99_LOW < operation["latency_p99_ms"] < P99_HIGH

    # An agent's outlier tool: by operation, the slow one stands out at its own p99
    sliced = await query_engine.get_dimensional_data(SERVICE, "latency_p99", "operation")
    values = {v["label"]: v["value"] for v in sliced["values"]}
    assert P99_LOW < values[CHECKOUT] < P99_HIGH
    assert 0 < values[ORDERS] < 50


# --- traffic stopped: the last figure, never 0 -----------------------------------------------


async def test_traffic_stopped_the_chat_reads_the_last_server_p99_not_0(
    on, client: AsyncClient, isolated_test_tenant, monkeypatch,
):
    await _traffic(client, _ago(seconds=5))
    await _worker_pass(isolated_test_tenant)
    await _traffic_stopped(monkeypatch, isolated_test_tenant)

    reply = await _chat(client)
    service, checkout = _record(reply, SERVICE), _record(reply, CHECKOUT)
    assert service["max_p99"] != "0.0ms"
    # The service's p99 is its operations' highest, as its operations give them
    assert _ms_after(service, "max_p99") == pytest.approx(_ms_after(checkout, "p99"), abs=1)
    assert P99_LOW < _ms_after(service, "max_p99") < P99_HIGH

    health = await query_engine.get_service_health(SERVICE)
    assert P99_LOW < health["max_p99_ms"] < P99_HIGH


async def test_traffic_stopped_an_agent_decides_on_no_p99_not_on_0(
    on, client: AsyncClient, isolated_test_tenant, monkeypatch,
):
    await _traffic(client, _ago(seconds=5))
    await _worker_pass(isolated_test_tenant)
    assert await _custom_violations() == []  # 740 ms isn't under 50 ms
    await _traffic_stopped(monkeypatch, isolated_test_tenant)

    # The window has no p99: "under 50 ms" isn't true of it, and the outlier tool leaves it out
    assert await _custom_violations() == []
    assert await query_engine.get_dimensional_data(SERVICE, "latency_p99", "operation") == {}


# --- never measured: null, never 0 ms ------------------------------------------------------


async def test_never_measured_reads_as_no_figure(on, client: AsyncClient, isolated_test_tenant):
    await _traffic(client, _ago(minutes=20))  # too late for the live sketches
    await _worker_pass(isolated_test_tenant)

    reply = await _chat(client)
    assert _record(reply, SERVICE)["max_p99"] is None
    checkout = _record(reply, CHECKOUT)
    assert (checkout["p50"], checkout["p99"]) == (None, None)
    assert "0ms" not in json.dumps(checkout)

    health = await query_engine.get_service_health(SERVICE)
    assert health["max_p99_ms"] is None

    # The health score's latency part: nothing to judge, so the score a service with no
    # operations gets, and no p99 in what it says
    scored = (await client.get(f"/api/health/services/{SERVICE}")).json()["data"]
    latency = scored["components"]["latency"]
    assert latency["score"] == 100.0
    assert latency["details"]["max_p99_ms"] is None
