"""SLO Agent tests — observe/reason/decide cycle, budget tracking."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from tests.sli_traffic import write_history, write_traffic

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _seed_service(
    name: str = "payment-service",
    tier: str = "critical",
    operations: list[tuple[str, dict[str, float]]] | None = None,
    first_seen: datetime | None = None,
) -> None:
    """Seed a service with operations and metrics into storage."""
    svc = Service(
        name=name,
        tier=tier,
        first_seen=first_seen or datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_service(svc)

    if operations is None:
        operations = [
            (
                "POST /api/payments",
                {
                    "error_rate": 0.002,
                    "baseline_error_rate": 0.002,
                    "latency_p99_ms": 180.0,
                    "baseline_latency_p99_ms": 180.0,
                    "throughput_rpm": 500.0,
                    "latency_p50_ms": 45.0,
                },
            ),
        ]

    for op_name, metrics in operations:
        op = Operation(
            name=op_name,
            service_name=name,
            last_seen=datetime.now(timezone.utc),
        )
        await storage.save_operation(op)
        await storage.record_metrics(name, op_name, metrics)


def _make_llm_response(content: object) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


# ---------------------------------------------------------------------------
# observe()
# ---------------------------------------------------------------------------


async def test_observe_returns_service_data():
    await _seed_service()
    agent = SloAgent()

    obs = await agent.observe()

    assert "services" in obs
    svc_list = obs["services"]
    assert isinstance(svc_list, list)
    assert len(svc_list) == 1
    entry = svc_list[0]
    assert entry["service"] == "payment-service"
    assert entry["operation"] == "POST /api/payments"
    assert entry["tier"] == "critical"
    assert float(entry["error_rate"]) == pytest.approx(0.002)


async def test_observe_empty_storage():
    agent = SloAgent()
    obs = await agent.observe()
    assert obs == {}


async def test_observe_includes_budget_for_existing_slo(memory_telemetry_store):
    await _seed_service(first_seen=datetime.now(timezone.utc) - timedelta(days=3))  # past warming up: alerts fire
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=10_000, errors=20)
    slo = SloDefinition(
        id="slo-1",
        name="payment-avail",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)
    await write_history(memory_telemetry_store, slo.service_name, slo.operation_name)

    agent = SloAgent()
    obs = await agent.observe()

    assert "budgets" in obs
    budgets = obs["budgets"]
    assert isinstance(budgets, list)
    assert len(budgets) == 1
    assert budgets[0]["slo_id"] == "slo-1"
    assert budgets[0]["burn_rate"] == pytest.approx(2.0)  # 0.2% errors against 0.1% allowed
    # 2x over 3 days and 6 hours is a ticket (threshold 1x), not a page (6x, 14.4x)
    assert [a["severity"] for a in budgets[0]["burn_alerts"]] == ["medium"]


async def test_observe_leaves_out_slos_with_no_traffic(memory_telemetry_store):
    """#143: a silent service has no budget to report; it is saved as no data
    and never alerts."""
    await _seed_service()
    slo = SloDefinition(
        id="slo-quiet", name="quiet", service_name="payment-service",
        operation_name="POST /api/payments", slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)

    obs = await SloAgent().observe()

    assert obs["budgets"] == []
    saved = await storage.get_slo_budget("slo-quiet")
    assert saved is not None and saved.has_data is False


async def test_observe_keeps_saved_budgets_when_the_telemetry_store_is_down(memory_telemetry_store):
    await _seed_service()
    slo = SloDefinition(
        id="slo-down", name="down", service_name="payment-service",
        operation_name="POST /api/payments", slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=1000, errors=500)
    await SloAgent().observe()
    before = await storage.get_slo_budget("slo-down")

    memory_telemetry_store.available = False
    obs = await SloAgent().observe()

    assert obs["budgets"] == []  # nothing to alert on from a store that can't answer
    assert await storage.get_slo_budget("slo-down") == before


# ---------------------------------------------------------------------------
# reason() — with mocked LLM
# ---------------------------------------------------------------------------


async def test_reason_proposes_slos_via_llm():
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    llm_proposals = [
        {
            "service": "payment-service",
            "operation": "POST /api/payments",
            "type": "availability",
            "target": 0.999,
            "baseline": 0.998,
            "headroom_pct": 10.0,
            "reasoning": "High traffic critical service",
            "confidence": 0.9,
        },
    ]

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(llm_proposals))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "proposals" in analysis
    proposals = analysis["proposals"]
    assert len(proposals) == 1
    assert proposals[0]["target"] == 0.999
    mock_llm.analyze.assert_called_once()


async def test_reason_falls_back_to_heuristics_when_llm_fails():
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "proposals" in analysis
    # Heuristics should produce availability + latency proposals
    proposals = analysis["proposals"]
    assert len(proposals) >= 1
    types = {p["type"] for p in proposals}
    assert "availability" in types or "latency" in types


async def test_reason_skips_covered_operations():
    """Operations covered by an SLO of each type should not get proposals."""
    await _seed_service()
    for slo_type, target in ((SloType.AVAILABILITY, 0.999), (SloType.LATENCY, 300.0)):
        await storage.save_slo(SloDefinition(
            id=f"slo-{slo_type.value}",
            name="existing-slo",
            service_name="payment-service",
            operation_name="POST /api/payments",
            slo_type=slo_type,
            target=target,
        ))

    agent = SloAgent()
    obs = await agent.observe()

    # Even if LLM returns proposals, reason() should filter to uncovered only
    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response([]))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert analysis["proposals"] == []
    mock_llm.analyze.assert_not_called()  # No uncovered ops to analyze


async def test_reason_skips_low_throughput_operations():
    """Operations with throughput_rpm < 1 should be filtered before the LLM call."""
    await _seed_service(
        name="canary-service",
        tier="standard",
        operations=[
            (
                "GET /healthz",
                {
                    "error_rate": 0.0,
                    "baseline_error_rate": 0.0,
                    "latency_p99_ms": 5.0,
                    "baseline_latency_p99_ms": 5.0,
                    "latency_p50_ms": 2.0,
                    "throughput_rpm": 0.5,
                },
            ),
        ],
    )

    agent = SloAgent()
    obs = await agent.observe()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response([]))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert analysis["proposals"] == []
    mock_llm.analyze.assert_not_called()


# ---------------------------------------------------------------------------
# decide() — with mocked LLM
# ---------------------------------------------------------------------------


async def test_decide_produces_proposal_actions():
    agent = SloAgent()
    analysis = {
        "proposals": [
            {
                "service": "payment-service",
                "operation": "POST /api/payments",
                "type": "availability",
                "target": 0.999,
                "baseline": 0.998,
                "headroom_pct": 10.0,
                "reasoning": "Good target",
                "confidence": 0.9,
            },
        ],
        "budgets": [],
    }

    llm_decision = {
        "submit_proposals": [0],
        "skip_proposals": [],
        "budget_alerts": [],
    }
    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(llm_decision))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        actions = await agent.decide(analysis)

    assert len(actions) == 1
    action = actions[0]
    assert action.action_type == "propose_slo"
    assert action.params["service"] == "payment-service"
    assert action.params["target"] == 0.999


async def test_decide_submits_each_proposal_once_when_an_index_is_negative():
    """A negative index fails the decision's schema, so the agent submits every proposal, as for any
    decision it can't read: never the last one twice."""
    agent = SloAgent()
    analysis = {
        "proposals": [
            {"service": "payment-service", "operation": "POST /api/payments", "type": slo_type, "target": target,
             "confidence": 0.9}
            for slo_type, target in (("availability", 0.999), ("latency", 250.0))
        ],
        "budgets": [],
    }
    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(
        {"submit_proposals": [-1, 1], "skip_proposals": [], "budget_alerts": []},
    ))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        actions = await agent.decide(analysis)

    assert sorted(a.params["slo_type"] for a in actions if a.action_type == "propose_slo") == ["availability", "latency"]


async def test_decide_returns_empty_for_no_proposals():
    agent = SloAgent()
    actions = await agent.decide({"proposals": [], "budgets": []})
    assert actions == []


# ---------------------------------------------------------------------------
# Full run_cycle() — end-to-end with mocked LLM
# ---------------------------------------------------------------------------


async def test_full_run_cycle():
    await _seed_service()
    agent = SloAgent()
    agent.start()
    assert agent.status == AgentStatus.RUNNING

    llm_proposals = [
        {
            "service": "payment-service",
            "operation": "POST /api/payments",
            "type": "latency",
            "target": 250.0,
            "baseline": 180.0,
            "headroom_pct": 35.0,
            "reasoning": "P99 latency SLO",
            "confidence": 0.85,
        },
    ]
    llm_decision = {
        "submit_proposals": [0],
        "skip_proposals": [],
        "budget_alerts": [],
    }

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(
        side_effect=[
            _make_llm_response(llm_proposals),
            _make_llm_response(llm_decision),
        ]
    )

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        actions = await agent.run_cycle()

    assert len(actions) >= 1
    assert any(a.action_type == "propose_slo" for a in actions)

    # Verify proposal was saved to storage
    proposals = await storage.list_slo_proposals()
    assert len(proposals) >= 1
    assert proposals[0].service_name == "payment-service"


# ---------------------------------------------------------------------------
# Budget tracking
# ---------------------------------------------------------------------------


async def test_budget_computation_availability(memory_telemetry_store):
    """Budget over the SLO window: 0.2% errors against a 99.9% target burns at 2x
    and has used twice the budget allowed for what was served."""
    slo = SloDefinition(
        id="slo-avail-1",
        name="payment-availability",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
    )
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=100_000, errors=50,
                        at=datetime.now(timezone.utc) - timedelta(days=3))
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=1000, errors=2)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    # errors 52 of 101,000; allowed 0.1% of 101,000 = 101 → 51.5% used
    assert budget.slo_id == "slo-avail-1"
    assert budget.burn_rate == pytest.approx(2.0, abs=0.01)  # the last hour
    assert budget.budget_remaining == pytest.approx(1 - 52 / 101, abs=1e-3)
    assert budget.has_data


async def test_budget_computation_latency(memory_telemetry_store):
    slo = SloDefinition(
        id="slo-lat-1",
        name="payment-latency",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.LATENCY,
        target=250.0,
        window_days=30,
    )
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=500, latency_ms=180.0)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.burn_rate == 0.0  # none of them over 250 ms
    assert budget.budget_remaining == 1.0
    assert budget.sli == 1.0
    assert budget.p99_ms == pytest.approx(180.0, rel=0.025)  # to read


async def test_observe_saves_budget_to_storage(memory_telemetry_store):
    """After observe(), SLO budgets should be persisted."""
    await _seed_service()
    await write_traffic(memory_telemetry_store, "payment-service", "POST /api/payments", requests=1000, errors=2)

    slo = SloDefinition(
        id="slo-persist",
        name="test-slo",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)

    agent = SloAgent()
    await agent.observe()

    budget = await storage.get_slo_budget("slo-persist")
    assert budget is not None
    assert budget.slo_id == "slo-persist"
    assert budget.burn_rate > 0
