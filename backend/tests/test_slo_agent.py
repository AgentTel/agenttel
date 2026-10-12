"""SLO Agent tests — observe/reason/decide cycle, budget tracking."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.budget import compute_budget
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _seed_service(
    name: str = "payment-service",
    tier: str = "critical",
    operations: list[tuple[str, dict[str, float]]] | None = None,
) -> None:
    """Seed a service with operations and metrics into storage."""
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc),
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


async def test_observe_includes_budget_for_existing_slo():
    await _seed_service()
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

    agent = SloAgent()
    obs = await agent.observe()

    assert "budgets" in obs
    budgets = obs["budgets"]
    assert isinstance(budgets, list)
    assert len(budgets) == 1
    assert budgets[0]["slo_id"] == "slo-1"
    assert budgets[0]["burn_rate"] >= 0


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
    """Operations already covered by an SLO should not get proposals."""
    await _seed_service()
    slo = SloDefinition(
        id="slo-exist",
        name="existing-slo",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
    )
    await storage.save_slo(slo)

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


async def test_budget_computation_availability():
    """Seed an SLO + metrics, verify burn rate calculation."""
    await _seed_service()

    slo = SloDefinition(
        id="slo-avail-1",
        name="payment-availability",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)

    budget = compute_budget(
        slo,
        {"error_rate": 0.002, "latency_p99_ms": 180.0},
    )

    # error_budget = 1 - 0.999 = 0.001
    # burn_rate = 0.002 / 0.001 = 2.0
    assert budget.slo_id == "slo-avail-1"
    assert budget.burn_rate == pytest.approx(2.0, abs=0.01)
    assert 0.0 <= budget.budget_remaining <= 1.0


async def test_budget_computation_latency():
    await _seed_service()

    slo = SloDefinition(
        id="slo-lat-1",
        name="payment-latency",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.LATENCY,
        target=250.0,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await storage.save_slo(slo)

    budget = compute_budget(
        slo,
        {"latency_p99_ms": 180.0},
    )

    # burn_rate = 180 / 250 = 0.72  (within budget)
    assert budget.burn_rate == pytest.approx(0.72, abs=0.01)
    assert budget.budget_remaining > 0.9  # Barely consumed, just 1 hour elapsed


async def test_observe_saves_budget_to_storage():
    """After observe(), SLO budgets should be persisted."""
    await _seed_service()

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
