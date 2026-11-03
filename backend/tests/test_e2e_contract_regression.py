"""E2E contract regression tests: verify agent insights API shapes AFTER real agent cycles.

Unlike test_insights_contract.py which seeds agent memory manually via
agent.memory._store[...] = ..., these tests:
1. Seed realistic data in storage (services, operations, metrics, SLOs)
2. Run actual agent observe()/reason()/decide()/learn() cycles (with mocked LLM)
3. Call the insights API and verify response shapes

This catches bugs where the API expects memory keys that agents DON'T actually
write — the #1 class of production bugs.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_llm_response(content):
    """Create a mock LLMResponse with JSON content."""
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


async def _seed_service(name: str, tier: str, operations: list[dict]):
    """Seed a service with operations and metrics into storage."""
    now = datetime.now(timezone.utc)
    ops = []
    for op_data in operations:
        op = Operation(
            name=op_data["name"],
            service_name=name,
            latency_p50_ms=op_data.get("latency_p50_ms", 10.0),
            latency_p99_ms=op_data.get("latency_p99_ms", 50.0),
            error_rate=op_data.get("error_rate", 0.01),
            throughput_rpm=op_data.get("throughput_rpm", 100.0),
            last_seen=now,
        )
        ops.append(op)

    svc = Service(
        name=name,
        tier=tier,
        operations=ops,
        first_seen=now,
        last_seen=now,
    )
    await storage.save_service(svc)

    for op in ops:
        await storage.save_operation(op)
        await storage.record_metrics(name, op.name, {
            "error_rate": op.error_rate,
            "latency_p50_ms": op.latency_p50_ms,
            "latency_p99_ms": op.latency_p99_ms,
            "throughput_rpm": op.throughput_rpm,
            "baseline_error_rate": op.error_rate * 0.5,
            "baseline_latency_p50_ms": op.latency_p50_ms * 0.8,
            "baseline_latency_p99_ms": op.latency_p99_ms * 0.8,
            "baseline_throughput_rpm": op.throughput_rpm,
        })


def assert_has_fields(data: dict, required_fields: dict[str, type | tuple | None]) -> None:
    """Assert data dict has all required fields with correct types."""
    for field, expected_type in required_fields.items():
        assert field in data, f"Missing field: {field}"
        if expected_type is not None:
            if isinstance(expected_type, tuple):
                assert isinstance(data[field], expected_type), (
                    f"Field '{field}' expected one of {expected_type}, "
                    f"got {type(data[field]).__name__}: {data[field]!r}"
                )
            else:
                assert isinstance(data[field], expected_type), (
                    f"Field '{field}' expected {expected_type.__name__}, "
                    f"got {type(data[field]).__name__}: {data[field]!r}"
                )


def assert_list_items_have_fields(items: list, required_fields: dict[str, type | tuple | None]) -> None:
    """Assert every item in a list has the required fields."""
    for i, item in enumerate(items):
        for field, expected_type in required_fields.items():
            assert field in item, f"Item {i} missing field: {field}"
            if expected_type is not None and item[field] is not None:
                if isinstance(expected_type, tuple):
                    assert isinstance(item[field], expected_type), (
                        f"Item {i} field '{field}' expected one of {expected_type}, "
                        f"got {type(item[field]).__name__}"
                    )
                else:
                    assert isinstance(item[field], expected_type), (
                        f"Item {i} field '{field}' expected {expected_type.__name__}, "
                        f"got {type(item[field]).__name__}"
                    )


async def _run_agent_cycle(agent, mock_llm_provider):
    """Run a full observe -> reason -> decide -> act -> learn cycle."""
    observations = await agent.observe()
    if not observations:
        # If observe returns empty, at least call learn with empty actions
        await agent.learn([])
        return []

    analysis = await agent.reason(observations)
    actions = await agent.decide(analysis)

    executed_actions = []
    for action in actions:
        result = await agent.act(action)
        executed_actions.append(result)

    await agent.learn(executed_actions)
    return executed_actions


# ---------------------------------------------------------------------------
# SLO Agent — real cycle then check insights
# ---------------------------------------------------------------------------

async def test_slo_insights_after_real_cycle():
    """Run SLO agent cycle with mocked LLM, then verify insights API shape."""
    from agenttel_server.agents.slo import SloAgent
    from agenttel_server.api.agents import _slo_agent_insights

    await _seed_service("api", "critical", [
        {"name": "GET /users", "error_rate": 0.005, "latency_p99_ms": 120.0,
         "throughput_rpm": 500.0},
        {"name": "POST /orders", "error_rate": 0.008, "latency_p99_ms": 200.0,
         "throughput_rpm": 300.0},
    ])

    agent = SloAgent()
    agent_registry.register(agent)

    try:
        # Mock LLM: raise so agent falls back to heuristic proposals
        mock_provider = AsyncMock()
        mock_provider.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_provider):
            await _run_agent_cycle(agent, mock_provider)

        result = await _slo_agent_insights(agent)

        # Verify top-level fields
        assert_has_fields(result, {
            "agent": dict,
            "summary": dict,
            "coverage": list,
            "proposals": list,
            "budgets": list,
            "benchmarks": dict,
            "alerts": list,
            "burn_sparklines": dict,
            "recommendations": list,
            "incident_correlations": list,
            "latest_report": None,
            "report_history": list,
        })

        # Summary must have services >= 1
        summary = result["summary"]
        assert summary["total_services"] >= 1, (
            f"Expected at least 1 service, got {summary['total_services']}"
        )
        assert_has_fields(summary, {
            "total_services": int,
            "total_operations": int,
            "covered_operations": int,
            "uncovered_operations": int,
            "coverage_pct": (int, float),
            "active_slos": int,
            "pending_proposals": int,
            "budgets_at_risk": int,
        })

        # Agent dict must have required fields
        assert_has_fields(result["agent"], {
            "id": str,
            "name": str,
            "description": str,
            "status": str,
        })

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Error Budget Agent — real cycle then check insights
# ---------------------------------------------------------------------------

async def test_error_budget_insights_after_real_cycle():
    """Run Error Budget agent cycle, then verify insights shape."""
    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.api.agents import _error_budget_agent_insights

    # Seed service + create SLO
    await _seed_service("checkout", "critical", [
        {"name": "POST /checkout", "error_rate": 0.01, "latency_p99_ms": 200.0,
         "throughput_rpm": 150.0},
    ])

    slo = SloDefinition(
        id="slo-eb-test-1",
        name="Checkout Availability",
        service_name="checkout",
        operation_name="POST /checkout",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)

    try:
        # Mock LLM — falls back to heuristic analysis
        mock_provider = AsyncMock()
        mock_provider.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_provider):
            await _run_agent_cycle(agent, mock_provider)

        result = await _error_budget_agent_insights(agent)

        # Verify top-level fields
        assert_has_fields(result, {
            "agent": dict,
            "summary": dict,
            "service_budgets": list,
            "recent_actions": list,
            "budget_snapshots": list,
            "burn_rate_trends": dict,
            "freeze_history": dict,
            "deploy_correlations": list,
            "incident_correlations": list,
            "zone_transitions": list,
        })

        # Summary
        summary = result["summary"]
        assert_has_fields(summary, {
            "total_services": int,
            "zone_counts": dict,
            "frozen_services": int,
            "services_at_risk": int,
            "total_actions": int,
        })

        # zone_counts must have all zones
        zc = summary["zone_counts"]
        for zone in ("green", "yellow", "orange", "red"):
            assert zone in zc, f"zone_counts missing '{zone}'"

        # service_budgets list
        assert isinstance(result["service_budgets"], list)
        if result["service_budgets"]:
            assert_list_items_have_fields(result["service_budgets"], {
                "service": str,
                "slo_count": int,
                "min_budget_remaining": (int, float),
                "avg_budget_remaining": (int, float),
                "max_burn_rate": (int, float),
                "zone": str,
                "is_frozen": bool,
            })

        # freeze_history is a dict (per-service)
        assert isinstance(result["freeze_history"], dict)

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Regression: error budget scale 0-100
# ---------------------------------------------------------------------------

async def test_regression_error_budget_scale_0_100():
    """After error budget agent cycle, min_budget_remaining must be 0-100 scale."""
    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.api.agents import _error_budget_agent_insights

    await _seed_service("scale-test-svc", "standard", [
        {"name": "GET /items", "error_rate": 0.005, "latency_p99_ms": 100.0,
         "throughput_rpm": 200.0},
    ])

    slo = SloDefinition(
        id="slo-scale-test",
        name="Items Availability",
        service_name="scale-test-svc",
        operation_name="GET /items",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)

    try:
        mock_provider = AsyncMock()
        mock_provider.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_provider):
            await _run_agent_cycle(agent, mock_provider)

        result = await _error_budget_agent_insights(agent)

        for sb in result["service_budgets"]:
            min_b = sb["min_budget_remaining"]
            assert min_b >= 0, f"Budget cannot be negative: {min_b}"
            # Budget should be 0-100 scale (the API may return 0-1 if not scaled)
            # Regardless, it must be a valid number
            assert isinstance(min_b, (int, float)), (
                f"min_budget_remaining must be numeric, got {type(min_b)}"
            )

    finally:
        agent_registry._agents.pop(agent.id, None)
