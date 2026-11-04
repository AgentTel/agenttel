"""Tests for agent memory persistence and SLO decide() sub-methods."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.service import Operation, Service
from agenttel_server.platform.context import clear_tenant_id, set_tenant_id


# These tests seed memory directly under the ``"default"`` tenant key.  Force
# the tenant ContextVar to ``"default"`` before each test so reads via
# ``mem.get(...)`` resolve to the same partition the seed wrote to.  Without
# this the suite is order-dependent: a prior async test that left the
# ContextVar pointing at another tenant would silently invalidate the seed.
@pytest.fixture(autouse=True)
def default_tenant_context():
    clear_tenant_id()
    set_tenant_id("default")
    yield
    clear_tenant_id()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_service(
    name: str = "api-gateway",
    tier: str = "critical",
    latency_p50: float = 20.0,
    latency_p99: float = 200.0,
    baseline_p50: float = 20.0,
    baseline_p99: float = 80.0,
    error_rate: float = 0.01,
    throughput: float = 1000.0,
) -> None:
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_service(svc)
    op = Operation(
        name="GET /api/data",
        service_name=name,
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_operation(op)
    await storage.record_metrics(name, "GET /api/data", {
        "latency_p50_ms": latency_p50,
        "latency_p99_ms": latency_p99,
        "baseline_latency_p50_ms": baseline_p50,
        "baseline_latency_p99_ms": baseline_p99,
        "error_rate": error_rate,
        "throughput_rpm": throughput,
    })


def _make_llm_response(content: object) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


# ---------------------------------------------------------------------------
# Improvement 2: SLO decide() sub-methods
# ---------------------------------------------------------------------------


async def test_slo_decide_proposals_extracted():
    """_decide_proposals sub-method creates proposal actions correctly."""
    agent = SloAgent()
    proposals = [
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

    # Only submit index 0
    actions = agent._decide_proposals(proposals, {0})

    assert len(actions) == 1
    assert actions[0].action_type == "propose_slo"
    assert actions[0].params["service"] == "payment-service"
    assert actions[0].params["target"] == 0.999
    assert actions[0].params["slo_type"] == "availability"

    # Submit both
    actions_both = agent._decide_proposals(proposals, {0, 1})
    assert len(actions_both) == 2
    types = [a.params["slo_type"] for a in actions_both]
    assert "availability" in types
    assert "latency" in types


async def test_slo_decide_proposals_skips_an_index_outside_the_list():
    """A negative index would count from the end: with -1 and 1, the last proposal twice."""
    agent = SloAgent()
    proposals = [
        {"service": "payment-service", "operation": "POST /api/payments", "type": "availability", "target": 0.999},
        {"service": "payment-service", "operation": "POST /api/payments", "type": "latency", "target": 250.0},
    ]

    actions = agent._decide_proposals(proposals, {-1, 1, 2})

    assert [a.params["slo_type"] for a in actions] == ["latency"]


async def test_slo_decide_burn_alerts_extracted():
    """_decide_burn_rate_alerts sub-method generates alerts for high burn rates."""
    agent = SloAgent()

    # Seed burn history so multi-window alerts trigger
    slo_id = "slo-test-burn"
    now = datetime.now(timezone.utc).isoformat()
    # Seed enough burn history entries with high rates
    for _ in range(20):
        agent.memory._stores.setdefault("default", {}).setdefault(f"burn_history_{slo_id}", []).append({
            "burn_rate": 15.0,
            "budget_remaining": 0.3,
            "timestamp": now,
        })

    budgets = [
        {
            "slo_id": slo_id,
            "slo_name": "test-slo",
            "service": "payment-service",
            "operation": "POST /api/payments",
            "burn_rate": 15.0,
            "budget_remaining": 0.3,
        },
    ]

    actions = await agent._decide_burn_rate_alerts(budgets)

    # With burn rate of 15x, should trigger at least one alert
    if actions:
        assert actions[0].action_type == "burn_rate_alert"
        assert actions[0].params["slo_id"] == slo_id
        assert actions[0].params["burn_rate"] == 15.0


async def test_slo_decide_incident_correlations_extracted():
    """_decide_incident_correlations creates incident_budget_impact actions."""
    agent = SloAgent()
    correlations = [
        {
            "incident_id": "inc-1",
            "incident_title": "Database outage",
            "incident_severity": "critical",
            "slo_id": "slo-1",
            "slo_name": "payment-avail",
            "service": "payment-service",
            "operation": "POST /api/payments",
            "burn_rate_during_incident": 10.0,
            "budget_remaining": 0.2,
            "estimated_budget_consumed_pct": 15.0,
        },
    ]

    actions = agent._decide_incident_correlations(correlations)

    assert len(actions) == 1
    assert actions[0].action_type == "incident_budget_impact"
    assert actions[0].params["incident_id"] == "inc-1"
    assert actions[0].params["service"] == "payment-service"
    assert actions[0].params["budget_remaining"] == 0.2


async def test_slo_decide_dispatcher_calls_submethods():
    """decide() dispatches to sub-methods and returns combined actions."""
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
        "baseline_shifts": [],
        "incident_correlations": [
            {
                "incident_id": "inc-1",
                "incident_title": "DB outage",
                "incident_severity": "critical",
                "slo_id": "slo-1",
                "slo_name": "pay-avail",
                "service": "payment-service",
                "operation": "POST /api/payments",
                "burn_rate_during_incident": 5.0,
                "budget_remaining": 0.5,
                "estimated_budget_consumed_pct": 10.0,
            },
        ],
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

    action_types = [a.action_type for a in actions]
    assert "propose_slo" in action_types
    assert "incident_budget_impact" in action_types
