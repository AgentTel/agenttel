"""Error Budget Agent tests — budget computation, freeze/lift enforcement,
zone classification, and handler execution with mocked LLM."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget.handlers import (
    execute_budget_report,
    execute_freeze,
    execute_lift_freeze,
)
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_history, write_traffic

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _seed_service(
    name: str = "order-service",
    tier: str = "critical",
    error_rate: float = 0.02,
    latency_p99_ms: float = 120.0,
) -> None:
    """Seed a service with operations and metrics in storage."""
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc) - timedelta(days=30),  # steady: past warming up
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_service(svc)

    op = Operation(
        name="POST /api/orders",
        service_name=name,
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_operation(op)

    await storage.record_metrics(name, "POST /api/orders", {
        "error_rate": error_rate,
        "baseline_error_rate": 0.01,
        "latency_p99_ms": latency_p99_ms,
        "baseline_latency_p99_ms": 100.0,
        "throughput_rpm": 800.0,
    })
    # The spans budgets are measured from (platform/slo, telemetry store).
    await write_history(telemetry_store, name, "POST /api/orders")
    await write_traffic(
        telemetry_store, name, "POST /api/orders",
        requests=100_000, errors=100_000 * error_rate, latency_ms=latency_p99_ms,
    )


async def _seed_slo(
    slo_id: str = "slo-avail-1",
    name: str = "Order Availability",
    service_name: str = "order-service",
    operation_name: str = "POST /api/orders",
    slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
    window_days: int = 30,
    created_at: datetime = None,
) -> SloDefinition:
    """Seed an SLO definition in storage and return it.

    The ``slos`` table has a global ``id PRIMARY KEY`` (no tenant prefix in
    the PK) and ``ON CONFLICT(id) DO UPDATE`` does not refresh ``tenant_id``,
    so reusing the same literal ``slo_id`` across tests would silently leave
    the row under the first test's tenant — making subsequent tenants'
    ``list_slos()`` return empty. Suffix with a uuid to keep ids unique.
    """
    if created_at is None:
        created_at = datetime.now(timezone.utc) - timedelta(days=1)
    slo_id = f"{slo_id}-{uuid.uuid4().hex[:8]}"
    slo = SloDefinition(
        id=slo_id,
        name=name,
        service_name=service_name,
        operation_name=operation_name,
        slo_type=slo_type,
        target=target,
        window_days=window_days,
        created_at=created_at,
    )
    await storage.save_slo(slo)
    return slo


def _make_llm_response(content: object) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


LLM_ANALYSIS = {
    "service_assessments": [
        {
            "service": "order-service",
            "zone": "red",
            "avg_budget_remaining": 0.05,
            "min_budget_remaining": 0.03,
            "avg_burn_rate": 3.0,
            "max_burn_rate": 5.0,
            "needs_freeze": True,
            "can_lift_freeze": False,
            "deployment_recommendation": "Deployment freeze — budget critically low",
            "reasoning": "Budget is at 3% remaining with 5x burn rate",
        },
    ],
    "reallocation_recommendations": [],
    "overall_summary": "1 service in red zone, immediate action required",
}


# ---------------------------------------------------------------------------
# observe() — 4 tests
# ---------------------------------------------------------------------------


async def test_observe_returns_budget_data():
    """Seed SLOs + metrics, verify budgets are computed and returned."""
    await _seed_service()
    slo = await _seed_slo()

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    assert "budgets" in obs
    assert "service_summaries" in obs
    assert "active_freezes" in obs

    budgets = obs["budgets"]
    assert len(budgets) == 1
    assert budgets[0]["slo_id"] == slo.id
    assert budgets[0]["service"] == "order-service"
    assert "budget_remaining" in budgets[0]
    assert "burn_rate" in budgets[0]

    summaries = obs["service_summaries"]
    assert len(summaries) == 1
    assert summaries[0]["service"] == "order-service"
    assert summaries[0]["zone"] in ("green", "yellow", "orange", "red")


async def test_observe_empty_no_slos():
    """No SLOs in storage should return empty dict."""
    agent = ErrorBudgetAgent()
    obs = await agent.observe()
    assert obs == {}


async def test_observe_availability_budget_computation():
    """Verify availability burn_rate = error_rate / error_budget."""
    await _seed_service(error_rate=0.005)  # 0.5% error rate
    slo = await _seed_slo(target=0.999)    # error_budget = 0.001

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    budgets = obs["budgets"]
    assert len(budgets) == 1
    # burn_rate = error_rate / error_budget = 0.005 / 0.001 = 5.0
    assert float(budgets[0]["burn_rate"]) == pytest.approx(5.0, rel=0.01)


async def test_observe_latency_budget_computation():
    """Every request in the last hour over the threshold: 100x at a 99% objective."""
    await _seed_service(latency_p99_ms=250.0)
    await _seed_slo(
        slo_id="slo-lat-1",
        name="Order Latency",
        slo_type=SloType.LATENCY,
        target=200.0,  # 200ms target
    )

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    budgets = obs["budgets"]
    assert len(budgets) == 1
    assert float(budgets[0]["burn_rate"]) == pytest.approx(100.0, rel=0.01)


# ---------------------------------------------------------------------------
# reason() — 3 tests
# ---------------------------------------------------------------------------


async def test_reason_with_llm_analysis():
    """Mock LLM returns zone recommendations; verify they flow through."""
    agent = ErrorBudgetAgent()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(LLM_ANALYSIS))

    observations = {
        "service_summaries": [
            {
                "service": "order-service",
                "slo_count": 1,
                "avg_budget_remaining": 0.05,
                "min_budget_remaining": 0.03,
                "avg_burn_rate": 3.0,
                "max_burn_rate": 5.0,
                "zone": "red",
                "slos": [],
            },
        ],
        "active_freezes": [],
    }

    with patch(
        "agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm
    ):
        analysis = await agent.reason(observations)

    assert "service_assessments" in analysis
    assessments = analysis["service_assessments"]
    assert len(assessments) == 1
    assert assessments[0]["service"] == "order-service"
    assert assessments[0]["zone"] == "red"
    assert assessments[0]["needs_freeze"] is True


def _green_summary(max_burn_rate: float) -> dict:
    return {
        "service": "search-service", "slo_count": 1,
        "avg_budget_remaining": 0.6, "min_budget_remaining": 0.6,
        "avg_burn_rate": max_burn_rate, "max_burn_rate": max_burn_rate,
        "forecast_remaining": 0.6, "forecast_burn_rate": max_burn_rate, "forecast_window_days": 30,
        "forecast_hours": 22.0 if max_burn_rate > 1 else None,
        "forecast_firing": True, "forecast_slo_name": "search",
        "zone": "green", "slos": [],
    }


@pytest.mark.parametrize(("max_burn_rate", "llm_called"), [
    (20.0, True),  # 60% left, 30-day window: exhausted in ~22 h
    (0.5, False),  # steady: no reason to spend an LLM call
])
async def test_llm_runs_for_a_green_service_only_when_exhaustion_is_under_48h(max_burn_rate, llm_called):
    agent = ErrorBudgetAgent()
    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(LLM_ANALYSIS))

    with patch(
        "agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm
    ):
        await agent.reason({"service_summaries": [_green_summary(max_burn_rate)], "active_freezes": []})

    assert mock_llm.analyze.called is llm_called


async def test_reason_fallback_to_heuristics():
    """LLM fails, heuristic fallback classifies zones correctly."""
    agent = ErrorBudgetAgent()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))

    observations = {
        "service_summaries": [
            {
                "service": "order-service",
                "slo_count": 1,
                "avg_budget_remaining": 0.05,
                "min_budget_remaining": 0.05,
                "avg_burn_rate": 3.0,
                "max_burn_rate": 5.0,
                "zone": "red",
                "slos": [],
            },
            {
                "service": "user-service",
                "slo_count": 1,
                "avg_budget_remaining": 0.80,
                "min_budget_remaining": 0.80,
                "avg_burn_rate": 0.2,
                "max_burn_rate": 0.3,
                "zone": "green",
                "slos": [],
            },
        ],
        "active_freezes": [],
    }

    with patch(
        "agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm
    ):
        analysis = await agent.reason(observations)

    assessments = analysis["service_assessments"]
    assert len(assessments) == 2

    red_svc = [a for a in assessments if a["service"] == "order-service"][0]
    green_svc = [a for a in assessments if a["service"] == "user-service"][0]

    assert red_svc["zone"] == "red"
    assert red_svc["needs_freeze"] is True
    assert green_svc["zone"] == "green"
    assert green_svc["needs_freeze"] is False

    # Heuristic should also suggest reallocation from green to red
    reallocations = analysis.get("reallocation_recommendations", [])
    assert len(reallocations) >= 1
    assert reallocations[0]["from_service"] == "user-service"
    assert reallocations[0]["to_service"] == "order-service"


async def test_reason_zone_classification():
    """Verify GREEN/YELLOW/ORANGE/RED threshold classifications."""
    agent = ErrorBudgetAgent()

    # Test classify_zone directly
    assert agent._classify_zone(0.60) == "green"    # >50%
    assert agent._classify_zone(0.51) == "green"     # >50%
    assert agent._classify_zone(0.50) == "yellow"    # =50% (not >50%)
    assert agent._classify_zone(0.35) == "yellow"    # 25-50%
    assert agent._classify_zone(0.25) == "orange"    # =25% (not >25%)
    assert agent._classify_zone(0.15) == "orange"    # 10-25%
    assert agent._classify_zone(0.10) == "red"       # =10% (not >10%)
    assert agent._classify_zone(0.05) == "red"       # <10%
    assert agent._classify_zone(0.0) == "red"        # 0%


# ---------------------------------------------------------------------------
# decide() — 6 tests
# ---------------------------------------------------------------------------


async def test_decide_freeze_after_sustained_red():
    """RED zone for N consecutive cycles produces a freeze action."""
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "red",
                "min_budget_remaining": 0.03,
                "max_burn_rate": 5.0,
                "needs_freeze": True,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deployment freeze",
                "reasoning": "Budget critically low",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "overall_summary": "1 service in red zone",
    }

    # First cycle: increments counter to 1, no freeze yet (threshold = 2)
    actions1 = await agent.decide(analysis)
    freeze_actions1 = [a for a in actions1 if a.action_type == "enforce_deployment_freeze"]
    assert len(freeze_actions1) == 0

    # Second cycle: counter reaches 2, freeze triggered
    actions2 = await agent.decide(analysis)
    freeze_actions2 = [a for a in actions2 if a.action_type == "enforce_deployment_freeze"]
    assert len(freeze_actions2) == 1
    assert "order-service" in freeze_actions2[0].description


async def test_decide_no_freeze_first_red_cycle():
    """First RED cycle increments counter but does not freeze."""
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "red",
                "min_budget_remaining": 0.05,
                "max_burn_rate": 4.0,
                "needs_freeze": True,
                "can_lift_freeze": False,
                "deployment_recommendation": "Freeze",
                "reasoning": "Low budget",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "overall_summary": "Red zone",
    }

    actions = await agent.decide(analysis)
    freeze_actions = [a for a in actions if a.action_type == "enforce_deployment_freeze"]
    assert len(freeze_actions) == 0

    # Verify the counter was incremented in memory
    count = agent.memory.get("freeze_count_order-service")
    assert int(count) == 1


async def test_decide_warning_for_yellow_zone():
    """YELLOW zone produces a warning after sustained cycles."""
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "yellow",
                "min_budget_remaining": 0.35,
                "max_burn_rate": 1.5,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deploy with caution",
                "reasoning": "Budget in yellow zone",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "overall_summary": "Caution needed",
    }

    # First cycle: counter = 1, no warning yet (threshold = 2)
    actions1 = await agent.decide(analysis)
    warnings1 = [a for a in actions1 if a.action_type == "budget_warning"]
    assert len(warnings1) == 0

    # Second cycle: counter = 2, warning produced
    actions2 = await agent.decide(analysis)
    warnings2 = [a for a in actions2 if a.action_type == "budget_warning"]
    assert len(warnings2) == 1
    assert warnings2[0].params["zone"] == "yellow"
    assert warnings2[0].params["severity"] == "medium"


async def test_decide_lift_freeze_when_green():
    """Recovery from active freeze to GREEN lifts freeze: the one on the service, which the lift names."""
    agent = ErrorBudgetAgent()
    freeze, _ = await storage.start_deploy_freeze("order-service", reason="r", started_by=agent.id)

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "green",
                "min_budget_remaining": 0.60,
                "max_burn_rate": 0.3,
                "needs_freeze": False,
                "can_lift_freeze": True,
                "deployment_recommendation": "Deploy freely",
                "reasoning": "Budget recovered",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": ["order-service"],
        "overall_summary": "Recovery",
    }

    actions = await agent.decide(analysis)
    lift_actions = [a for a in actions if a.action_type == "lift_deployment_freeze"]
    assert len(lift_actions) == 1
    assert lift_actions[0].params["service"] == "order-service"
    assert lift_actions[0].params["freeze_id"] == freeze.id
    # Decided as the question it would ask; lifted, its row reads its notice
    assert lift_actions[0].description == "Lift the deployment freeze on order-service?"
    assert float(lift_actions[0].params["budget_remaining"]) == 0.60


async def test_decide_budget_report_interval(monkeypatch):
    """The budget report goes out at most once an hour while nothing changes
    (it went out every 10 cycles, about 5 minutes, before)."""
    from agenttel_server.agents import report_cadence

    clock = {"now": datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(report_cadence, "utcnow", lambda: clock["now"])
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "green",
                "min_budget_remaining": 0.70,
                "max_burn_rate": 0.2,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deploy freely",
                "reasoning": "Healthy",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "overall_summary": "All systems healthy",
    }

    def reports(actions):
        return [a for a in actions if a.action_type == "generate_budget_report"]

    # The first run reports (nothing was reported before) ...
    first = reports(await agent.decide(analysis))
    assert len(first) == 1
    assert "All systems healthy" in first[0].description

    # ... then every 30-second cycle for the next 59 minutes stays quiet.
    for _ in range(118):
        clock["now"] += timedelta(seconds=30)
        assert reports(await agent.decide(analysis)) == []

    # An hour after the last report: the next one.
    clock["now"] += timedelta(minutes=1)
    assert len(reports(await agent.decide(analysis))) == 1


async def test_decide_no_self_reallocation():
    """from_svc == to_svc guard prevents self-reallocation."""
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "order-service",
                "zone": "green",
                "min_budget_remaining": 0.70,
                "max_burn_rate": 0.2,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deploy freely",
                "reasoning": "Healthy",
            },
        ],
        "reallocation_recommendations": [
            {
                "from_service": "order-service",
                "to_service": "order-service",
                "reasoning": "Self-reallocation should be skipped",
            },
        ],
        "active_freezes": [],
        "overall_summary": "Test",
    }

    actions = await agent.decide(analysis)
    realloc_actions = [a for a in actions if a.action_type == "recommend_budget_reallocation"]
    assert len(realloc_actions) == 0


# ---------------------------------------------------------------------------
# act() — 4 tests
# ---------------------------------------------------------------------------


async def test_act_freeze_auto_approved():
    """Freeze goes through policy engine and executes when auto-approved."""
    from ulid import ULID

    agent = ErrorBudgetAgent()
    agent.config.policy = "auto-approve"

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="enforce_deployment_freeze",
        description="Freeze order-service",
        params={
            "service": "order-service",
            "zone": "red",
            "budget_remaining": 0.03,
            "burn_rate": 5.0,
            "sustained_cycles": 2,
            "reasoning": "Budget critically low",
        },
        tenant_id=get_tenant_id(),
    )

    result = await agent.act(action)

    assert result.status == "executed"
    assert "order-service" in result.result
    # The freeze is a row in deploy_freezes
    assert await storage.get_active_deploy_freeze("order-service") is not None


async def test_act_denied_action():
    """Policy denies action, status set to denied."""
    from ulid import ULID

    agent = ErrorBudgetAgent()

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="delete_service",
        description="Delete order-service",
        params={"service": "order-service"},
        tenant_id=get_tenant_id(),
    )

    result = await agent.act(action)

    assert result.status == "denied"
    assert "denied" in result.result.lower()


async def test_act_handler_exception_caught():
    """Handler throws exception; agent catches it and sets status to failed."""
    from ulid import ULID

    agent = ErrorBudgetAgent()
    agent.config.policy = "auto-approve"

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="enforce_deployment_freeze",
        description="Freeze order-service",
        params={
            "service": "order-service",
            "zone": "red",
            "budget_remaining": 0.03,
            "burn_rate": 5.0,
            "sustained_cycles": 2,
            "reasoning": "Test",
        },
        tenant_id=get_tenant_id(),
    )

    with patch.object(
        agent, "_execute_freeze", side_effect=RuntimeError("disk full")
    ):
        result = await agent.act(action)

    assert result.status == "failed"
    assert result.result == ACTION_FAILED_MESSAGE  # "disk full" stays in the log


async def test_act_creates_audit_entry():
    """Verify an audit log entry is created when action executes."""
    from ulid import ULID

    agent = ErrorBudgetAgent()
    agent.config.policy = "auto-approve"

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="enforce_deployment_freeze",
        description="Freeze order-service for audit test",
        params={
            "service": "order-service",
            "zone": "red",
            "budget_remaining": 0.05,
            "burn_rate": 4.0,
            "sustained_cycles": 2,
            "reasoning": "Audit test",
        },
        tenant_id=get_tenant_id(),
    )

    await agent.act(action)

    entries = await audit_logger.list_entries(agent_id="error-budget-agent")
    assert len(entries) >= 1

    matching = [
        e for e in entries
        if e.action_type == "enforce_deployment_freeze"
        and e.input_data.get("service") == "order-service"
    ]
    assert len(matching) >= 1
    assert matching[0].status == "executed"
    # The freeze's row reads its notice: the budget, the hour's burn and the line it lifts over
    assert matching[0].description == (
        "Its budget is down to 5.0% left, burning at 4× over the last hour. No deploys until it's back above 15%."
    )


# ---------------------------------------------------------------------------
# handle_message() — 2 tests
# ---------------------------------------------------------------------------


async def test_handle_budget_status_query():
    """Returns budget data for a specific service."""
    await _seed_service()
    slo = await _seed_slo()

    # Pre-compute and save a budget so the query can find it
    budget = SloBudget(
        slo_id=slo.id,
        budget_remaining=0.75,
        burn_rate=0.5,
        budget_minutes_remaining=300.0,
    )
    await storage.save_slo_budget(budget)

    agent = ErrorBudgetAgent()

    msg = AgentMessage(
        from_agent="responder-agent",
        to_agent="error-budget-agent",
        query="budget_status",
        params={"service": "order-service"},
    )

    result = await agent.handle_message(msg)

    assert result["status"] == "ok"
    assert result["service"] == "order-service"
    assert result["overall_zone"] == "green"
    budgets = result["budgets"]
    assert len(budgets) == 1
    assert budgets[0]["budget_remaining"] == 0.75


async def test_handle_unknown_query():
    """Returns error for unknown query type."""
    agent = ErrorBudgetAgent()

    msg = AgentMessage(
        from_agent="slo-agent",
        to_agent="error-budget-agent",
        query="some_unknown_query",
        params={},
    )

    result = await agent.handle_message(msg)

    assert result["status"] == "error"
    assert "Unknown query" in result["error"]


# ---------------------------------------------------------------------------
# Budget computation — 3 tests
# ---------------------------------------------------------------------------


async def test_budget_green_zone():
    """Budget > 50% is classified as green."""
    await _seed_service(error_rate=0.0001)  # very low error rate
    slo = await _seed_slo(target=0.999)     # error_budget = 0.001

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    summaries = obs["service_summaries"]
    assert len(summaries) == 1
    # burn_rate = 0.0001 / 0.001 = 0.1, budget barely consumed
    assert summaries[0]["zone"] == "green"
    assert float(summaries[0]["min_budget_remaining"]) > 0.50


async def test_budget_red_zone():
    """Budget < 10% is classified as red."""
    # High error rate relative to error_budget to burn through budget quickly
    await _seed_service(error_rate=0.05)
    slo = await _seed_slo(
        target=0.999,        # error_budget = 0.001
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=15),  # half the window elapsed
    )

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    summaries = obs["service_summaries"]
    assert len(summaries) == 1
    # burn_rate = 0.05 / 0.001 = 50.0 => budget consumed >> 1.0
    # budget_remaining should be 0.0 (clamped)
    assert summaries[0]["zone"] == "red"
    assert float(summaries[0]["min_budget_remaining"]) < 0.10


async def test_budget_is_errors_against_what_the_window_allows():
    """A rolling-window budget is the errors served against the errors the
    target allows for that traffic: half the allowed error rate leaves half."""
    await _seed_service(error_rate=0.0005)
    await _seed_slo(target=0.999, window_days=30, created_at=datetime.now(timezone.utc))

    obs = await ErrorBudgetAgent().observe()

    budget = obs["budgets"][0]
    assert budget["burn_rate"] == pytest.approx(0.5, rel=0.01)
    assert budget["budget_remaining"] == pytest.approx(0.5, abs=0.01)


async def test_a_stale_saved_budget_is_measured_again():
    """If the SLO agent stopped saving budgets, the Error Budget agent doesn't
    act on an old one: it measures the SLO itself."""
    await _seed_service(error_rate=0.05)  # 50x burn in the spans
    slo = await _seed_slo(target=0.999)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.99, burn_rate=0.1,
        computed_at=datetime.now(timezone.utc) - timedelta(hours=2),
    ))

    obs = await ErrorBudgetAgent().observe()

    assert obs["budgets"][0]["burn_rate"] == pytest.approx(50.0, rel=0.01)
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == 0.0


async def test_slos_with_no_traffic_get_no_zone():
    """An SLO on a silent operation is "No data", not a green zone."""
    svc = Service(name="quiet-service", tier="standard",
                  first_seen=datetime.now(timezone.utc), last_seen=datetime.now(timezone.utc))
    await storage.save_service(svc)
    slo = await _seed_slo(service_name="quiet-service")

    obs = await ErrorBudgetAgent().observe()

    assert obs["budgets"] == [] and obs["service_summaries"] == []
    assert obs["no_data_slos"] == [slo.id]
    assert (await storage.get_slo_budget(slo.id)).has_data is False


# ---------------------------------------------------------------------------
# Handlers — 3 tests
# ---------------------------------------------------------------------------


async def test_handler_execute_freeze():
    """execute_freeze starts a freeze in deploy_freezes and publishes an event."""
    from ulid import ULID

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="enforce_deployment_freeze",
        description="Freeze cart-service",
        params={
            "service": "cart-service",
            "zone": "red",
            "budget_remaining": 0.04,
            "burn_rate": 6.0,
            "sustained_cycles": 2,
            "reasoning": "Handler test",
        },
        tenant_id=get_tenant_id(),
    )

    with in_the_gate("error-budget-agent"):
        result = await execute_freeze("error-budget-agent", action, lift="15%")

    assert result.status == "executed"
    assert "cart-service" in result.result
    freeze = await storage.get_active_deploy_freeze("cart-service")
    assert freeze is not None and freeze.started_by == "error-budget-agent"


async def test_handler_execute_lift_freeze():
    """execute_lift_freeze lifts the active freeze."""
    from ulid import ULID

    await storage.start_deploy_freeze("cart-service", reason="test", started_by="error-budget-agent")

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="lift_deployment_freeze",
        description="Lift freeze on cart-service",
        params={
            "service": "cart-service",
            "zone": "green",
            "budget_remaining": 0.55,
            "burn_rate": 0.3,
            "reasoning": "Budget recovered",
        },
        tenant_id=get_tenant_id(),
    )

    with in_the_gate("error-budget-agent"):
        result = await execute_lift_freeze("error-budget-agent", action)

    assert result.status == "executed"
    assert "cart-service" in result.result
    assert await storage.get_active_deploy_freeze("cart-service") is None


async def test_handler_execute_budget_report():
    """execute_budget_report publishes budget snapshot."""
    from ulid import ULID

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="generate_budget_report",
        description="Error budget report: all healthy",
        params={
            "service_count": 3,
            "assessments": [
                {"service": "svc-a", "zone": "green"},
                {"service": "svc-b", "zone": "yellow"},
                {"service": "svc-c", "zone": "green"},
            ],
            "summary": "3 services, 2 green, 1 yellow",
        },
        tenant_id=get_tenant_id(),
    )

    with in_the_gate("error-budget-agent"):
        result = await execute_budget_report("error-budget-agent", action)

    assert result.status == "executed"
    assert "3 services" in result.result

    # Verify audit entry was created
    entries = await audit_logger.list_entries(agent_id="error-budget-agent")
    budget_report_entries = [
        e for e in entries if e.action_type == "generate_budget_report"
    ]
    assert len(budget_report_entries) >= 1
