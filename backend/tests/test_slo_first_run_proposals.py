"""First-run SLO proposals on plain OpenTelemetry (#186, #187).

    span kind 2 / "SPAN_KIND_SERVER" / "server" ──▶ span_records.span_kind() ──▶ "SERVER"
    discovery ──▶ operations.span_kind ──▶ the SLO agent proposes, and coverage
                  counts, only operations where requests come in
    p99 under 1 ms ──▶ latency_target_ms() rounds up in 0.01 ms steps, never to 0

Found by the web session on a FastAPI app with no SDK: half the proposals were
for its INTERNAL "http send" / "http receive" spans, and a 0.3 ms p99 got a 0 ms target.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.benchmarks import heuristic_latency_target, latency_target_ms
from agenttel_server.data.discovery import service_discovery
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion

METRICS = {
    "error_rate": 0.002,
    "baseline_error_rate": 0.002,
    "latency_p99_ms": 180.0,
    "baseline_latency_p99_ms": 180.0,
    "throughput_rpm": 500.0,
    "latency_p50_ms": 45.0,
}


async def _service(operations: dict[str, str], metrics: dict[str, float] = METRICS) -> str:
    """A service whose operations were discovered with these span kinds."""
    name = f"svc-{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=name, tier="standard", first_seen=now, last_seen=now))
    for operation, kind in operations.items():
        await storage.save_operation(Operation(name=operation, service_name=name, last_seen=now, span_kind=kind))
        await storage.record_metrics(name, operation, metrics)
    return name


async def _proposals(service: str) -> dict[tuple[str, str], dict]:
    agent = SloAgent()
    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
        analysis = await agent.reason(await agent.observe())
    return {(p["operation"], p["type"]): p for p in analysis["proposals"] if p["service"] == service}


# --- #187: only entry operations ----------------------------------------------------------------


async def test_internal_work_and_calls_out_get_no_proposals():
    service = await _service({
        "POST /api/checkout": "SERVER",
        "orders consume": "CONSUMER",
        "POST /api/checkout http send": "INTERNAL",
        "GET inventory": "CLIENT",
        "orders publish": "PRODUCER",
        "legacy op": "",  # discovered before kinds were recorded: still a candidate
    })

    proposed = {operation for operation, _ in await _proposals(service)}

    assert proposed == {"POST /api/checkout", "orders consume", "legacy op"}


async def test_ingest_records_each_operations_span_kind():
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await telemetry_ingestion.ingest([
        {"service_name": service, "operation_name": "POST /api/checkout", "span_kind": "SPAN_KIND_SERVER",
         "duration_ms": 20.0, "status_code": 200},
        {"service_name": service, "operation_name": "POST /api/checkout http send", "span_kind": 1,
         "duration_ms": 1.0},
    ])

    kinds = {op.name: op.span_kind for op in await storage.get_operations(service)}

    assert kinds == {"POST /api/checkout": "SERVER", "POST /api/checkout http send": "INTERNAL"}


async def test_an_entry_kind_replaces_a_non_entry_one_but_not_the_other_way():
    service = await _service({"op": "INTERNAL", "entry": "SERVER", "unknown": ""})

    for operation, kind in (("op", "SERVER"), ("entry", "INTERNAL"), ("unknown", "CLIENT")):
        await service_discovery.discover_operation(service, operation, {"span_kind": kind})

    kinds = {op.name: op.span_kind for op in await storage.get_operations(service)}
    assert kinds == {"op": "SERVER", "entry": "SERVER", "unknown": "CLIENT"}


async def test_a_save_that_doesnt_know_the_kind_keeps_the_recorded_one():
    """The derive pass saves operations it rebuilt without a kind."""
    service = await _service({"POST /api/checkout http send": "INTERNAL"})

    await storage.save_operation(Operation(name="POST /api/checkout http send", service_name=service))

    [operation] = await storage.get_operations(service)
    assert operation.span_kind == "INTERNAL"


async def test_coverage_counts_only_entry_operations_or_ones_with_an_slo():
    service = await _service({"POST /api/checkout": "SERVER", "http send": "INTERNAL", "GET inventory": "CLIENT"})
    await storage.save_slo(SloDefinition(
        id=str(uuid.uuid4()), name="inventory calls", service_name=service, operation_name="GET inventory",
        slo_type=SloType.AVAILABILITY, target=0.99,
    ))

    rows = {r["operation_name"] for r in await storage.get_slo_coverage_map() if r["service_name"] == service}

    assert rows == {"POST /api/checkout", "GET inventory"}


# --- #186: sub-millisecond latency targets -----------------------------------------------------


@pytest.mark.parametrize(("value", "target"), [
    (0.0004, 0.01), (0.361, 0.37), (0.36, 0.36), (1.23, 1.3), (9.99, 10.0), (12.2, 13.0), (250.0, 250.0),
])
def test_latency_targets_round_up_at_a_precision_that_fits(value, target):
    assert latency_target_ms(value) == target


def test_a_sub_millisecond_p99_gets_a_target_above_it():
    target, normal = heuristic_latency_target(0.3, 0.3, 0.0, "standard")

    assert normal == 0.3
    assert 0.3 < target < 1.0


async def test_a_sub_millisecond_operation_is_proposed_a_real_target():
    service = await _service(
        {"GET /healthz": "SERVER"},
        {**METRICS, "latency_p99_ms": 0.3, "baseline_latency_p99_ms": 0.3, "latency_p50_ms": 0.1},
    )

    proposal = (await _proposals(service))[("GET /healthz", "latency")]

    assert proposal["target"] > 0.3
    assert proposal["headroom_pct"] > 0
