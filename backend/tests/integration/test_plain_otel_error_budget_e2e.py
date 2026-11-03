"""The Error Budget agent on a plain OpenTelemetry app: default SDK spans in, budgets, a freeze and a lift out.

    OTel SDK spans (standard attributes only, no agenttel.* key)
        │  encoded as the default OTLP/HTTP exporter encodes them
        ▼
    POST /v1/traces ─▶ telemetry store, discovery, deploy tracker
        ▼
    derive pass ─▶ SLO agent cycle (saves the budgets) ─▶ Error Budget agent cycle (no LLM)
        ├─ zone changed ──────▶ budget.zone_changed
        ├─ red, 2 cycles ─────▶ a freeze request ─▶ approved ─▶ the agent's freeze
        ├─ over the lift line ▶ the agent lifts its own freeze, never a person's
        └─ burn after a deploy ▶ a budget warning naming it the likely cause

test_plain_otel_e2e.py sends over real HTTP; here the exporter's encoding is enough, which keeps
many agent cycles cheap. Figures are worked by hand: budget left = 1 - bad / (requests x (1 - objective)).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    set_span_in_context,
)

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.service_budgets import active_freezes
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.events import EventType
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform import deployments
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.deployments import BASELINE_WINDOW
from agenttel_server.platform.telemetry.derive import deploy_version_hash, derive_pass
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketches import sketch_store
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import save_slo
from tests.test_freeze_request_closing import _agent, _cycle, _no_llm, _requests

SERVICE, OPERATION = "checkout-svc", "POST /pay"
AGENT = "error-budget-agent"
FAST_MS, SLOW_MS, THRESHOLD_MS = 50, 900, 300.0
PROTOBUF = {"Content-Type": "application/x-protobuf"}


def _ago(**delta: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


async def _send(
    client: AsyncClient, at: datetime, *, good: int = 0, errors: int = 0, http_500: int = 0, slow: int = 0,
    kind: SpanKind = SpanKind.SERVER, service: str = SERVICE, operation: str = OPERATION, version: str | None = None,
    in_a_request: bool = False,
) -> None:
    """These spans, all ending at ``at``, as the default exporter sends them. ``in_a_request``: each
    has a parent, as a call made while serving one has; without it they're root spans."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": service, **({"service.version": version} if version else {})}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("e2e")
    end = int(at.timestamp() * 1e9)
    parent = set_span_in_context(NonRecordingSpan(SpanContext(
        trace_id=0x1234, span_id=0x5678, is_remote=False, trace_flags=TraceFlags(TraceFlags.SAMPLED),
    ))) if in_a_request else None

    def span(http_status: int | None = 200, millis: int = FAST_MS, status: StatusCode | None = None) -> None:
        attributes = {"http.request.method": operation.split()[0], **({"http.response.status_code": http_status} if http_status else {})}
        started = tracer.start_span(operation, context=parent, kind=kind, start_time=end - millis * 1_000_000, attributes=attributes)
        if status is not None:
            started.set_status(Status(status))
        started.end(end_time=end)

    for _ in range(good):
        span()
    for _ in range(errors):
        span(None, status=StatusCode.ERROR)  # the status alone says so
    for _ in range(http_500):
        span(500)  # status unset: a 5xx on a SERVER span says so
    for _ in range(slow):
        span(millis=SLOW_MS)
    finished = exporter.get_finished_spans()
    assert not [k for s in finished for k in {**s.attributes, **s.resource.attributes} if k.startswith("agenttel.")]
    response = await client.post("/v1/traces", content=encode_spans(finished).SerializeToString(), headers=PROTOBUF)
    assert response.status_code == 200, response.text


async def _past_warm_up(service: str = SERVICE) -> None:
    """Ingest dates a new service by when it first saw it, whatever its spans say, so this one
    was first seen days ago. Its operation is discovered from the spans, and has their history."""
    await storage.save_service(Service(name=service, first_seen=_ago(days=3)))


async def _plain_app(client: AsyncClient, good: int, *, version: str | None = None) -> None:
    await _past_warm_up()
    await _send(client, _ago(days=3), good=good, version=version)


async def _slos() -> tuple[SloDefinition, SloDefinition]:
    availability = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)
    latency = await save_slo(SloType.LATENCY, THRESHOLD_MS, SERVICE, OPERATION)  # 99 % of requests
    return availability, latency


async def _rows(action_type: str) -> list:
    return (await storage.query_audit_entries(AuditQuery(action_types=(action_type,)), limit=20)).entries


@pytest.fixture(autouse=True)
def _clean_streaming_state():
    yield
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


@pytest.fixture
def budget_agent(monkeypatch):
    """Running under require-approval with no LLM, and registered so an approval runs through it."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    before = agent_registry.get(AGENT)
    agent = _agent("require-approval")
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(AGENT)
    if before is not None:
        agent_registry.register(before)


@pytest.fixture
def cycle(heuristic_slo_agent, budget_agent: ErrorBudgetAgent, isolated_test_tenant):
    """What the worker does between two batches of spans: derive, then each agent's cycle."""

    async def run() -> None:
        await derive_pass.derive_tenant(isolated_test_tenant)
        heuristic_slo_agent._last_fingerprint_by_tenant.clear()
        await heuristic_slo_agent.run_cycle()
        await _cycle(budget_agent)

    return run


@pytest.fixture
def zone_events():
    seen: list = []

    async def handler(event) -> None:
        seen.append(event)

    coordinator.subscribe("test-plain-otel-zones", EventType.BUDGET_ZONE_CHANGED, handler)
    yield seen
    coordinator.unsubscribe("test-plain-otel-zones", EventType.BUDGET_ZONE_CHANGED)


# 1, 2: SLOs on a discovered operation, spent by failed and by slow spans


async def test_failed_and_slow_spans_spend_their_own_budgets(client: AsyncClient, budget_agent, cycle):
    await _plain_app(client, good=300)
    [operation] = await storage.get_operations(SERVICE)
    assert (operation.name, operation.span_kind) == (OPERATION, "SERVER")
    availability, latency = await _slos()

    await _send(client, _ago(minutes=1), good=89, errors=5, http_500=5, slow=1, version="1.0")
    await cycle()
    assert (await storage.get_metrics(SERVICE, OPERATION))["deploy_version_hash"] == deploy_version_hash("1.0")  # the derive pass

    # 400 requests. Availability at 95 %: 20 may fail, 5 + 5 did; 10 of the last hour's 100 burn at 0.1 / 0.05.
    left = await storage.get_slo_budget(availability.id)
    assert (left.total, left.bad, left.allowed_bad) == (400.0, 10.0, 20.0)
    assert left.budget_remaining == pytest.approx(1 - 10 / 20)
    assert left.burn_rate == pytest.approx(2.0)
    # Latency at 99 %: 4 may be over 300 ms, 1 was; 1 of the last hour's 100 burns at 0.01 / 0.01.
    left = await storage.get_slo_budget(latency.id)
    assert (left.total, left.bad, left.allowed_bad) == (400.0, 1.0, 4.0)
    assert left.budget_remaining == pytest.approx(1 - 1 / 4)
    assert left.burn_rate == pytest.approx(1.0)

    # Past warm-up, so both can set a zone: the tightest, availability's 0.5, is yellow.
    [summary] = (await budget_agent.observe())["service_summaries"]
    assert (summary["service"], summary["slo_count"], summary["min_budget_remaining"], summary["zone"]) == (SERVICE, 2, 0.5, "yellow")


# 3, 4: green to red, asked once, approved, and lifted by itself


async def _red_and_frozen(client: AsyncClient, cycle, zone_events: list) -> None:
    await _plain_app(client, good=380)
    await _slos()
    await cycle()
    assert zone_events == []  # 380 good requests: green, where a service starts

    await _send(client, _ago(minutes=1), good=1, errors=19)  # 19 of the 20 that 400 at 95 % allow: 0.05 left
    await cycle()
    assert await _requests() == []  # one cycle in the red isn't sustained
    await cycle()
    await cycle()

    [event] = zone_events
    assert (event.data["from_zone"], event.data["to_zone"], event.data["budget_remaining"]) == ("green", "red", 0.05)
    [request] = await _requests("pending")
    assert (request.agent_id, request.params["service"], request.params["budget_remaining"]) == (AGENT, SERVICE, 0.05)
    assert await storage.get_active_deploy_freeze(SERVICE) is None

    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text


async def test_a_red_zone_asks_once_and_the_approved_freeze_is_the_agents(client: AsyncClient, cycle, zone_events):
    await _red_and_frozen(client, cycle, zone_events)

    freeze = await storage.get_active_deploy_freeze(SERVICE)
    assert freeze.started_by == AGENT
    assert [r.status for r in await _rows("enforce_deployment_freeze")].count("executed") == 1
    [listed] = await active_freezes()
    assert listed["lifts_by_itself"] is True
    await cycle()  # frozen and still red: nothing more to ask
    assert len(await _requests()) == 1


async def test_good_traffic_lifts_the_agents_freeze_by_itself(client: AsyncClient, cycle, zone_events):
    await _red_and_frozen(client, cycle, zone_events)

    # 80 more: 480 requests allow 24, so 1 - 19 / 24 = 0.2083 left, over the 0.15 lift line.
    await _send(client, _ago(seconds=30), good=80)
    await cycle()

    assert await storage.get_active_deploy_freeze(SERVICE) is None
    [lifted] = await _rows("lift_deployment_freeze")
    assert (lifted.status, lifted.agent_id, lifted.service) == ("executed", AGENT, SERVICE)
    assert lifted.input_data["budget_remaining"] == pytest.approx(1 - 19 / 24, abs=1e-4)
    assert [e.data["to_zone"] for e in zone_events] == ["red", "orange"]


async def test_a_freeze_started_by_hand_stays_however_good_the_budget(client: AsyncClient, cycle):
    await _plain_app(client, good=100)
    await _slos()
    response = await client.post(f"/api/error-budget/services/{SERVICE}/freeze", json={"note": "release train"})
    assert response.status_code == 200, response.text

    await cycle()
    await cycle()

    freeze = await storage.get_active_deploy_freeze(SERVICE)
    assert freeze is not None and freeze.started_by != AGENT
    [listed] = await active_freezes()
    assert listed["lifts_by_itself"] is False
    assert await _rows("lift_deployment_freeze") == []


# 5: a deploy noticed from service.version, and the burn after it


async def test_a_burn_after_a_version_change_names_the_deploy_on_the_warning(client: AsyncClient, cycle, monkeypatch):
    tracker_clock = [0.0]
    monkeypatch.setattr(deployments, "_monotonic", lambda: tracker_clock[0])
    now = datetime.now(timezone.utc)
    bucket = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    deployed = bucket - timedelta(minutes=20) + timedelta(seconds=30)  # inside a 5-minute burn bucket

    await _plain_app(client, good=300, version="1.0")
    await _send(client, deployed - timedelta(minutes=20), good=69, version="1.0")
    await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)
    tracker_clock[0] += BASELINE_WINDOW.total_seconds()  # past where a service starts

    await _send(client, deployed, good=1, version="2.0")
    for minutes in (5, 10, 15):  # half of each 5-minute bucket fails: 0.5 / 0.05 is a burn of 10
        await _send(client, deployed + timedelta(minutes=minutes), good=5, errors=5, version="2.0")
    await cycle()
    await cycle()

    [deploy] = (await client.get("/api/deployments")).json()["data"]
    assert (deploy["version"], deploy["previous_version"], deploy["source"]) == ("2.0", "1.0", "detected")
    assert abs(datetime.fromisoformat(deploy["deployed_at"]) - deployed) < timedelta(seconds=1)  # its first span, not when ingest saw it

    [warning] = [r for r in await _rows("budget_warning") if "deploy_correlation" in r.input_data]  # once, over two cycles
    correlation = warning.input_data["deploy_correlation"]
    assert correlation["is_likely_cause"] is True
    assert (correlation["deploy_service"], correlation["deploy_version"]) == (SERVICE, "2.0")
    assert (correlation["burn_rate_before"], correlation["burn_rate_after"]) == (0.0, 10.0)
    # 400 requests, 15 failed of the 20 that 95 % allows: 0.25 left, and at 0.25 the zone is orange.
    assert (warning.input_data["budget_remaining"], warning.input_data["zone"]) == (0.25, "orange")
    assert warning.input_data["recommendation"] == f"Consider rolling back {SERVICE} v2.0"


# 6: a client span


async def test_a_client_span_is_no_entry_operation_and_spends_no_one_elses_budget(client: AsyncClient, cycle):
    await _plain_app(client, good=100)
    availability = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)

    await _send(client, _ago(minutes=1), http_500=60, kind=SpanKind.CLIENT, operation="GET inventory")
    await cycle()

    calls = next(op for op in await storage.get_operations(SERVICE) if op.name == "GET inventory")
    assert (calls.span_kind, calls.is_entry) == ("CLIENT", False)
    assert "GET inventory" not in {r["operation_name"] for r in await storage.get_slo_coverage_map()}
    left = await storage.get_slo_budget(availability.id)
    assert (left.total, left.bad, left.budget_remaining) == (100.0, 0.0, 1.0)


async def test_failed_calls_out_spend_nothing_of_a_server_operations_budget(client: AsyncClient, cycle):
    """Calling out isn't serving: 20 failed CLIENT spans of the same name as the operation used to
    spend its whole budget, at 100 good requests with 5 bad allowed."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=100)
    await _send(client, _ago(minutes=1), http_500=20, kind=SpanKind.CLIENT, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)

    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (100.0, 0.0, 1.0)


async def test_a_parentless_call_out_spends_nothing_of_a_server_operations_budget(client: AsyncClient, cycle):
    """A CLIENT span is a call out with a parent or without: the same 20 failed calls made outside any
    request spend nothing either. When a root of any kind was an entry span, 20 of 120 bad spent it all."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=100)
    await _send(client, _ago(minutes=1), http_500=20, kind=SpanKind.CLIENT)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)

    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (100.0, 0.0, 1.0)


async def _calls_out_red(client: AsyncClient, cycle):
    """A person's SLO on an operation that only calls out, red and asking to freeze: 60 of 400 failed."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=340, kind=SpanKind.CLIENT, in_a_request=True)
    await _send(client, _ago(hours=2), http_500=60, kind=SpanKind.CLIENT, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)
    for _ in range(3):
        await cycle()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (400.0, 60.0, 0.0)
    [request] = await _requests("pending")
    return slo, request


async def test_a_parentless_call_keeps_a_red_call_out_slo_and_its_freeze_request(client: AsyncClient, cycle):
    """One good call made outside any request, as a job or a lost context makes, a day ago. When a
    CLIENT root was an entry span, the SLO counted only that call: 1 request, 100% left, and the
    request to freeze expired. It's one more call out: 60 of 401 failed."""
    slo, request = await _calls_out_red(client, cycle)

    await _send(client, _ago(hours=25), good=1, kind=SpanKind.CLIENT)
    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (401.0, 60.0, 0.0)
    assert [r.id for r in await _requests("pending")] == [request.id]


async def test_a_parentless_call_doesnt_lift_the_agents_freeze_while_calls_keep_failing(client: AsyncClient, cycle):
    """Frozen, then one parentless call and 100 more failed calls: when the call took the SLO off its
    calls, the agent lifted its own freeze with 160 failed in the window."""
    slo, request = await _calls_out_red(client, cycle)
    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text

    await _send(client, _ago(hours=25), good=1, kind=SpanKind.CLIENT)
    await _send(client, _ago(minutes=5), http_500=100, kind=SpanKind.CLIENT, in_a_request=True)
    for _ in range(3):
        await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (501.0, 160.0, 0.0)
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    assert freeze is not None and freeze.started_by == AGENT
    assert await _rows("lift_deployment_freeze") == []


async def test_a_persons_slo_on_a_service_with_only_calls_out_stays_measured(client: AsyncClient, cycle):
    """Nothing here is served, so its calls are what there is to count: 60 of 400 bad at 95%."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=340, kind=SpanKind.CLIENT, in_a_request=True)
    await _send(client, _ago(minutes=1), http_500=60, kind=SpanKind.CLIENT, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)

    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (400.0, 60.0, 0.0)


async def test_a_service_wide_slo_counts_what_the_service_served(client: AsyncClient, cycle):
    await _past_warm_up()
    await _send(client, _ago(days=3), good=100)
    await _send(client, _ago(minutes=1), http_500=20, kind=SpanKind.CLIENT, in_a_request=True, operation="GET inventory")
    await _send(client, _ago(minutes=1), good=30, kind=SpanKind.INTERNAL, in_a_request=True, operation="GET compute")
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, None)

    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad) == (100.0, 0.0)


# A person's SLO on work done inside requests (INTERNAL spans with a parent), and spans of its name
# with none: lost context, a background thread. Only a span's kind decides what an operation counts,
# never a missing parent, so one stray span can't take the SLO off that work, either way.


async def _inner_red(client: AsyncClient, cycle):
    """Red and asking to freeze: 60 of 400 inner spans failed, at 95%."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=340, kind=SpanKind.INTERNAL, in_a_request=True)
    await _send(client, _ago(hours=2), errors=60, kind=SpanKind.INTERNAL, in_a_request=True)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)
    for _ in range(3):
        await cycle()
    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (400.0, 60.0, 0.0)
    [request] = await _requests("pending")
    return slo, request


async def test_a_parentless_inner_span_keeps_a_red_slo_on_inner_work_and_its_freeze_request(client: AsyncClient, cycle):
    """One good inner span with no parent, a day ago. When an INTERNAL root decided, the SLO counted
    only that span: 1 request, 100% left, and the request to freeze expired. Now: 60 of 401 failed."""
    slo, request = await _inner_red(client, cycle)

    await _send(client, _ago(hours=25), good=1, kind=SpanKind.INTERNAL)
    await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (401.0, 60.0, 0.0)
    assert [r.id for r in await _requests("pending")] == [request.id]


async def test_a_parentless_inner_span_doesnt_lift_the_agents_freeze_while_inner_work_keeps_failing(client: AsyncClient, cycle):
    """Frozen, then one parentless inner span and 100 more failed inner spans: when the span took the
    SLO off its inner work, the agent lifted its own freeze with 160 failed in the window."""
    slo, request = await _inner_red(client, cycle)
    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text

    await _send(client, _ago(hours=25), good=1, kind=SpanKind.INTERNAL)
    await _send(client, _ago(minutes=5), errors=100, kind=SpanKind.INTERNAL, in_a_request=True)
    for _ in range(3):
        await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad, left.budget_remaining) == (501.0, 160.0, 0.0)
    freeze = await storage.get_active_deploy_freeze(SERVICE)
    assert freeze is not None and freeze.started_by == AGENT
    assert await _rows("lift_deployment_freeze") == []


async def test_an_old_parentless_inner_span_doesnt_turn_failures_into_no_data(client: AsyncClient, cycle):
    """The span 45 days back, inside the lookback, and a second SLO on the service, serving fine. It
    read No data (stopped_serving) with 60 failures in the window, the other SLO turned the zone green,
    and the agent lifted its freeze."""
    slo, request = await _inner_red(client, cycle)
    decided = await client.post(f"/api/approvals/{request.id}", json={"approved": True})
    assert decided.json()["data"]["execution_status"] == "executed", decided.text
    await _send(client, _ago(days=3), good=200, operation="GET /health")
    other = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, "GET /health")
    end = _ago(days=45)  # ingest refuses spans this old: straight into the store
    await telemetry_store.write_spans(get_tenant_id(), [SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id="", service_name=SERVICE,
        operation_name=OPERATION, span_kind="INTERNAL", start_time=end - timedelta(milliseconds=FAST_MS), end_time=end,
        duration_ms=float(FAST_MS), status_code=1, is_error=False, sample_weight=1.0,
    )])

    for _ in range(3):
        await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.has_data, left.total, left.bad, left.budget_remaining) == (True, 400.0, 60.0, 0.0)
    assert (await storage.get_slo_budget(other.id)).budget_remaining == 1.0
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    assert await _rows("lift_deployment_freeze") == []


async def test_a_few_failed_parentless_inner_spans_dont_red_zone_healthy_inner_work(client: AsyncClient, cycle):
    """1,000 good inner spans in requests, and 6 failed ones with no parent, as a retry loop that lost
    its context. When those decided, the SLO counted only them, 6 of 6 failed, and asked to freeze.
    Now: 6 of 1,006, 88% left, and no request."""
    await _past_warm_up()
    await _send(client, _ago(days=3), good=1000, kind=SpanKind.INTERNAL, in_a_request=True)
    await _send(client, _ago(hours=26), errors=1, kind=SpanKind.INTERNAL)
    await _send(client, _ago(hours=2), errors=5, kind=SpanKind.INTERNAL)
    slo = await save_slo(SloType.AVAILABILITY, 0.95, SERVICE, OPERATION)

    for _ in range(3):
        await cycle()

    left = await storage.get_slo_budget(slo.id)
    assert (left.total, left.bad) == (1006.0, 6.0)
    assert left.budget_remaining == pytest.approx(1 - 6 / (1006 * 0.05), abs=1e-4)
    assert await _requests("pending") == []
