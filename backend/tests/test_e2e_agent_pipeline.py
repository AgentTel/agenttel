"""E2E agent pipeline tests — full observe/reason/decide/act/learn cycles.

Each test exercises the FULL agent pipeline:
    seed data -> observe -> reason -> decide -> act -> learn -> verify DB state + API response

All LLM calls are mocked; the focus is on verifying the data flow through
each agent's pipeline stages and the resulting storage / memory state.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_history, write_traffic

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_test_service(
    name: str = "payment-service",
    tier: str = "critical",
    operations: list[tuple[str, dict[str, float]]] | None = None,
) -> None:
    """Create a Service with Operations and metrics in storage."""
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc) - timedelta(days=30),  # steady: past warming up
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
        # The spans SLO budgets are measured from (platform/slo).
        await write_history(telemetry_store, name, op_name)
        await write_traffic(
            telemetry_store, name, op_name, requests=10_000,
            errors=10_000 * float(metrics.get("error_rate", 0)),
            latency_ms=float(metrics.get("latency_p99_ms", 100.0)),
        )


def _make_llm_response(content: object) -> LLMResponse:
    """Build a mock LLMResponse, auto-serializing dicts/lists to JSON."""
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


# ---------------------------------------------------------------------------
# SLO Agent Full Cycle
# ---------------------------------------------------------------------------


async def test_slo_agent_e2e_full_cycle():
    """Seed -> observe -> reason -> decide -> act -> learn -> verify."""
    await _seed_test_service(
        "payment-service",
        "critical",
        [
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
        ],
    )

    agent = SloAgent()
    agent_registry.register(agent)
    try:
        # -- observe --
        obs = await agent.observe()
        assert "services" in obs, "observe() must return services key"
        services_list = obs["services"]
        assert len(services_list) >= 1
        assert services_list[0]["service"] == "payment-service"

        # -- reason (mocked LLM) --
        llm_proposals = [
            {
                "service": "payment-service",
                "operation": "POST /api/payments",
                "type": "availability",
                "target": 0.995,  # within the operation's normal 99.8% (test_slo_proposal_baseline_bound.py)
                "baseline": 0.998,
                "headroom_pct": 10.0,
                "reasoning": "High-traffic critical endpoint",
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
        assert proposals[0]["target"] == 0.995

        # -- decide (mocked LLM) --
        llm_decision = {
            "submit_proposals": [0],
        }
        mock_llm2 = AsyncMock()
        mock_llm2.analyze = AsyncMock(return_value=_make_llm_response(llm_decision))

        with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm2):
            actions = await agent.decide(analysis)

        assert len(actions) >= 1, "decide() should produce at least one action"
        assert actions[0].action_type == "propose_slo"
        assert actions[0].params["service"] == "payment-service"
        assert actions[0].params["target"] == 0.995

        # -- act --
        executed = []
        for action in actions:
            result = await agent.act(action)
            executed.append(result)

        # At least the propose_slo action should be executed or pending_approval
        assert any(
            a.status in ("executed", "pending_approval") for a in executed
        ), "At least one action should be executed or pending"

        # -- learn --
        await agent.learn(executed)

        # Verify memory has recorded actions
        mem_actions = agent.memory.get("actions", [])
        assert isinstance(mem_actions, list)
        assert len(mem_actions) >= 1
        assert mem_actions[0]["action_type"] == "propose_slo"

        # -- verify DB state: SLO proposals saved --
        proposals_in_db = await storage.list_slo_proposals()
        # Proposals should exist if the action was auto-approved
        auto_approved = [a for a in executed if a.status == "executed" and a.action_type == "propose_slo"]
        if auto_approved:
            assert len(proposals_in_db) >= 1, "Proposal should be saved to storage"
            assert proposals_in_db[0].service_name == "payment-service"

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Error Budget Agent Full Cycle
# ---------------------------------------------------------------------------


async def test_error_budget_agent_e2e_budget_computation():
    """Seed service + SLO -> full error budget pipeline -> verify zone."""
    await _seed_test_service("payment-service", "critical")

    # Create an SLO with a 99.9% availability target
    slo = SloDefinition(
        id="slo-eb-1",
        name="payment-availability",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)
    try:
        # -- observe: should compute budget for existing SLO --
        obs = await agent.observe()
        budgets = obs.get("budgets", [])
        assert isinstance(budgets, list)
        assert len(budgets) >= 1, "observe() should find the SLO and compute budget"
        assert budgets[0]["slo_id"] == "slo-eb-1"

        summaries = obs.get("service_summaries", [])
        assert len(summaries) >= 1
        # Zone should be computed
        assert summaries[0]["zone"] in ("green", "yellow", "orange", "red")

        # -- reason (heuristic fallback) --
        mock_llm = AsyncMock()
        mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
            analysis = await agent.reason(obs)

        assessments = analysis.get("service_assessments", [])
        assert len(assessments) >= 1, "reason() should produce assessments"
        assert assessments[0]["service"] == "payment-service"
        assert assessments[0]["zone"] in ("green", "yellow", "orange", "red")

        # -- decide --
        actions = await agent.decide(analysis)
        # With healthy budget, we may get score updates or no actions at all
        assert isinstance(actions, list)

        # -- act + learn --
        executed = []
        for action in actions:
            result = await agent.act(action)
            executed.append(result)
        await agent.learn(executed)

        # -- verify DB state: budget saved --
        budget_in_db = await storage.get_slo_budget("slo-eb-1")
        assert budget_in_db is not None, "Budget should be saved to storage"
        assert budget_in_db.slo_id == "slo-eb-1"
        assert 0.0 <= budget_in_db.budget_remaining <= 1.0

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Agent Start/Stop Lifecycle
# ---------------------------------------------------------------------------


async def test_agent_lifecycle_start_stop():
    """Verify start/stop transitions and memory preservation."""
    agent = SloAgent()
    assert agent.status == AgentStatus.STOPPED, "Initial status should be STOPPED"

    agent.start()
    assert agent.status == AgentStatus.RUNNING, "Status should be RUNNING after start()"

    # Set some memory state
    await agent.memory.set("test_key", "test_value")

    agent.stop()
    assert agent.status == AgentStatus.STOPPED, "Status should be STOPPED after stop()"

    # Memory should be preserved after stop
    val = agent.memory.get("test_key")
    assert val == "test_value", "Memory should survive stop()"

    # Re-start should work
    agent.start()
    assert agent.status == AgentStatus.RUNNING, "Agent should restart successfully"

    val2 = agent.memory.get("test_key")
    assert val2 == "test_value", "Memory should survive restart"

    agent.stop()


# ---------------------------------------------------------------------------
# Heuristic Fallback When LLM Unavailable
# ---------------------------------------------------------------------------


async def test_heuristic_fallback_no_llm():
    """Agent should fall back to heuristics and NOT crash when LLM fails."""
    await _seed_test_service("payment-service", "critical")

    agent = SloAgent()
    agent_registry.register(agent)
    try:
        obs = await agent.observe()
        assert obs, "observe() should return data"

        # Mock LLM to raise an exception
        mock_llm = AsyncMock()
        mock_llm.analyze = AsyncMock(side_effect=Exception("LLM API is down"))

        with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
            analysis = await agent.reason(obs)

        # Heuristics should produce proposals even without LLM
        assert "proposals" in analysis
        proposals = analysis["proposals"]
        assert isinstance(proposals, list)
        assert len(proposals) >= 1, "Heuristic should produce at least one proposal"
        types = {p["type"] for p in proposals}
        assert "availability" in types or "latency" in types, (
            "Heuristic proposals should include availability or latency"
        )

        # Full cycle should complete without exception
        mock_llm2 = AsyncMock()
        mock_llm2.analyze = AsyncMock(side_effect=Exception("LLM still down"))

        with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm2):
            actions = await agent.decide(analysis)

        assert isinstance(actions, list)
        # Heuristic decide submits all proposals
        assert len(actions) >= 1

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Agent Learn Persists Actions to Memory
# ---------------------------------------------------------------------------


async def test_learn_persists_actions():
    """Verify learn() records actions in memory for future learning context."""
    await _seed_test_service("payment-service", "critical")

    agent = SloAgent()
    agent.start()
    agent_registry.register(agent)
    try:
        # Run a full cycle with heuristic fallback
        mock_llm = AsyncMock()
        mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
            executed = await agent.run_cycle()

        assert len(executed) >= 1, "Full cycle should produce actions"

        # Verify memory state after learn()
        mem_actions = agent.memory.get("actions", [])
        assert isinstance(mem_actions, list)
        assert len(mem_actions) >= 1, "learn() should persist actions to memory"

        # Check structure of stored action
        first_action = mem_actions[0]
        assert "action_id" in first_action
        assert "action_type" in first_action
        assert "timestamp" in first_action
        assert "status" in first_action

        # Verify the actions are available for the next reason() cycle
        # The learning context function reads from memory and returns a
        # summary string (or empty string if no history).
        from agenttel_server.agents.slo.learning import summarize_slo_learning

        learning_ctx = summarize_slo_learning(agent.memory)
        assert isinstance(learning_ctx, str)
        # With proposals executed, the summary should mention proposals
        assert len(learning_ctx) > 0, "Learning context should have content after learn()"
        # Saved for a person to decide on, not accepted: nothing is said about acceptance yet.
        assert "none decided by a person yet" in learning_ctx
        assert "acceptance" not in learning_ctx

    finally:
        agent.stop()
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# API Endpoint Returns Agent Insights
# ---------------------------------------------------------------------------


async def test_api_agent_insights_endpoint(client):
    """GET /api/agents/{agent_id}/insights should return valid data."""
    await _seed_test_service("payment-service", "critical")

    agent = SloAgent()
    agent_registry.register(agent)
    try:
        # Populate agent memory with some data
        await agent.memory.set("active_alerts", [])
        await agent.memory.set("recommendations", [])

        response = await client.get("/api/agents/slo-agent/insights")
        assert response.status_code == 200, (
            f"Expected 200, got {response.status_code}: {response.text}"
        )

        data = response.json()
        assert "data" in data
        insights = data["data"]
        assert "summary" in insights
        assert "coverage" in insights
        assert "budgets" in insights

        summary = insights["summary"]
        assert "total_services" in summary
        assert "total_operations" in summary
        assert "coverage_pct" in summary

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# SLO Agent run_cycle() End-to-End
# ---------------------------------------------------------------------------


async def test_slo_run_cycle_e2e():
    """run_cycle() should execute the full pipeline and persist state."""
    await _seed_test_service("payment-service", "critical")

    agent = SloAgent()
    agent.start()
    agent_registry.register(agent)
    try:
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

        assert len(actions) >= 1, "run_cycle should produce actions"
        assert any(a.action_type == "propose_slo" for a in actions)

        # Verify proposal persisted
        proposals = await storage.list_slo_proposals()
        executed_proposals = [a for a in actions if a.action_type == "propose_slo" and a.status == "executed"]
        if executed_proposals:
            assert len(proposals) >= 1
            assert proposals[0].service_name == "payment-service"

        # Verify last_run was updated
        assert agent.last_run is not None

    finally:
        agent.stop()
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Error Budget Agent with SLO Budget Warning
# ---------------------------------------------------------------------------


async def test_error_budget_agent_warning_on_high_burn():
    """Error Budget Agent should emit warnings when burn rate is high."""
    await _seed_test_service(
        "payment-service",
        "critical",
        [
            (
                "POST /api/payments",
                {
                    "error_rate": 0.05,
                    "baseline_error_rate": 0.002,
                    "latency_p99_ms": 180.0,
                    "baseline_latency_p99_ms": 180.0,
                    "throughput_rpm": 500.0,
                    "latency_p50_ms": 45.0,
                },
            ),
        ],
    )

    slo = SloDefinition(
        id="slo-high-burn",
        name="payment-availability",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=15),
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)
    try:
        obs = await agent.observe()
        budgets = obs.get("budgets", [])
        assert len(budgets) >= 1

        # burn_rate = 0.05 / 0.001 = 50.0 — very high
        # This should put the service in "red" zone
        budget_entry = budgets[0]
        assert budget_entry["burn_rate"] > 1.0, "Burn rate should be very high"

        mock_llm = AsyncMock()
        mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

        with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
            analysis = await agent.reason(obs)

        assessments = analysis.get("service_assessments", [])
        assert len(assessments) >= 1

        # With such high burn rate, the zone should be red or orange
        zone = assessments[0]["zone"]
        assert zone in ("red", "orange"), f"Expected red/orange zone, got {zone}"

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Multiple Agents Register/Unregister Cleanly
# ---------------------------------------------------------------------------


async def test_multiple_agents_register_unregister():
    """Verify the built-in agents can be registered and unregistered without leaks."""
    agents = [
        SloAgent(),
        ErrorBudgetAgent(),
    ]

    try:
        for agent in agents:
            agent_registry.register(agent)

        # All should be registered
        all_agents = agent_registry.list_all()
        registered_ids = {a.id for a in all_agents}
        expected_ids = {a.id for a in agents}
        assert expected_ids.issubset(registered_ids), (
            f"All agents should be registered. Missing: {expected_ids - registered_ids}"
        )

        # Start and stop each
        for agent in agents:
            agent.start()
            assert agent.status == AgentStatus.RUNNING

        for agent in agents:
            # ErrorBudgetAgent.stop() is async, others are sync
            stop_result = agent.stop()
            if hasattr(stop_result, "__await__"):
                await stop_result
            assert agent.status == AgentStatus.STOPPED

    finally:
        for agent in agents:
            agent_registry._agents.pop(agent.id, None)
