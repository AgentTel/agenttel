"""Contract tests: verify API response shapes match frontend TypeScript expectations.

These tests prevent the #1 recurring production issue: schema drift between
backend agent memory, API responses, and frontend TypeScript types.

Each test:
1. Seeds agent memory with realistic data (the shape agents actually write)
2. Calls the insights API function
3. Verifies the response has ALL fields the frontend expects
4. Verifies field types match (string, number, array, etc.)
"""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.agents.registry import agent_registry
from agenttel_server.platform.context import clear_tenant_id, set_tenant_id


# These tests seed memory directly under the ``"default"`` tenant key.  Force
# the tenant ContextVar to ``"default"`` before each test so reads via
# ``mem.get(...)`` resolve to the same partition the seed wrote to.
@pytest.fixture(autouse=True)
def default_tenant_context():
    clear_tenant_id()
    set_tenant_id("default")
    yield
    clear_tenant_id()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def assert_has_fields(data: dict, required_fields: dict[str, type | tuple]) -> None:
    """Assert data dict has all required fields with correct types.

    ``required_fields`` maps field names to either a single type or a tuple of
    types (e.g. ``(int, float)``).  ``None`` skips the type check.
    """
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


def assert_list_items_have_fields(items: list, required_fields: dict[str, type | tuple]) -> None:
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


# ---------------------------------------------------------------------------
# SLO Agent Contract
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_slo_insights_contract():
    """SLO insights response matches frontend SloAgentInsights type.

    Frontend type: SloAgentInsights (client.ts lines 452-474)
    Backend function: _slo_agent_insights (agents.py line 100)
    """
    from agenttel_server.agents.slo import SloAgent

    agent = SloAgent()
    agent_registry.register(agent)

    # Seed memory with data the agent actually writes
    agent.memory._stores.setdefault("default", {})["active_alerts"] = [
        {"slo_id": "slo-1", "slo_name": "API Availability", "service": "api",
         "operation": "GET /users", "severity": "critical", "burn_rate": 2.5,
         "budget_remaining": 0.45, "alert_window": {
             "long_window_hours": 6, "short_window_minutes": 30,
             "long_avg_burn_rate": 2.0, "short_avg_burn_rate": 3.0,
         }, "projected_exhaustion_hours": 12.0, "fired_at": "2026-01-01T00:00:00"}
    ]
    agent.memory._stores.setdefault("default", {})["recommendations"] = ["Scale up API servers"]
    agent.memory._stores.setdefault("default", {})["incident_correlations"] = []

    try:
        from agenttel_server.api.agents import _slo_agent_insights
        result = await _slo_agent_insights(agent)

        # Frontend SloAgentInsights top-level fields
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
            "latest_report": None,  # null or dict, skip type check
            "report_history": list,
        })

        # Frontend SloAgentInsights.summary fields
        summary = result["summary"]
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

        # coverage items match ServiceCoverage
        if result["coverage"]:
            assert_list_items_have_fields(result["coverage"], {
                "service_name": str,
                "tier": str,
                "operations": list,
                "coverage_pct": (int, float),
            })

        # budget items match BudgetHealth
        if result["budgets"]:
            assert_list_items_have_fields(result["budgets"], {
                "slo_id": str,
                "slo_name": str,
                "service_name": str,
                "operation_name": str,
                "slo_type": str,
                "target": (int, float),
                "budget_remaining": (int, float),
                "burn_rate": (int, float),
                "budget_minutes_remaining": (int, float),
            })

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Error Budget Agent Contract
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_error_budget_insights_contract():
    """Error Budget insights response matches frontend ErrorBudgetAgentInsights type.

    Frontend type: ErrorBudgetAgentInsights (client.ts lines 571-588)
    Backend function: _error_budget_agent_insights (agents.py line 699)
    """
    from agenttel_server.agents.error_budget import ErrorBudgetAgent

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)

    # Seed with data the agent writes
    agent.memory._stores.setdefault("default", {})["freeze_history_api"] = [
        {"action": "freeze", "event": "freeze_enforced", "service": "api",
         "burn_rate": 5.0, "budget_remaining": 0.08, "timestamp": "2026-01-01T00:00:00"}
    ]
    agent.memory._stores.setdefault("default", {})["actions"] = [
        {"action_type": "freeze", "service": "api", "timestamp": "2026-01-01T00:00:00"}
    ]

    try:
        from agenttel_server.api.agents import _error_budget_agent_insights
        result = await _error_budget_agent_insights(agent)

        # Frontend ErrorBudgetAgentInsights top-level fields
        assert_has_fields(result, {
            "agent": dict,
            "summary": dict,
            "service_budgets": list,
            "recent_actions": list,
            "budget_snapshots": list,
            "burn_rate_trends": dict,          # Record<string, BurnRateTrendEntry[]>
            "freeze_history": dict,            # Record<string, FreezeHistoryEntry[]>
            "deploy_correlations": list,
            "incident_correlations": list,
            "zone_transitions": list,
        })

        # summary must have frontend-expected keys
        assert_has_fields(result["summary"], {
            "total_services": int,
            "zone_counts": dict,
            "frozen_services": int,
            "services_at_risk": int,
            "total_actions": int,
        })

        # service_budgets items match ErrorBudgetServiceStatus
        if result["service_budgets"]:
            assert_list_items_have_fields(result["service_budgets"], {
                "service": str,
                "slo_count": int,
                "min_budget_remaining": (int, float),
                "avg_budget_remaining": (int, float),
                "max_burn_rate": (int, float),
                "zone": str,
                "is_frozen": bool,
                "headline": str,
            })

            # min_budget_remaining should be 0-100 scale, not 0-1
            for sb in result["service_budgets"]:
                assert sb["min_budget_remaining"] >= 0, "Budget cannot be negative"
                # After scaling, the value should be >= 0 (could be > 100 if fully remaining)
                assert sb["min_budget_remaining"] <= 100 or sb["min_budget_remaining"] == 0, \
                    f"Budget should be 0-100 scale, got {sb['min_budget_remaining']}"

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Cross-cutting contract: agent field in all insights responses
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_all_insights_include_agent_field():
    """Every insights response must contain an 'agent' dict matching AgentInfo.

    Frontend type: AgentInfo (client.ts lines 143-151)
    """
    from agenttel_server.agents.slo import SloAgent

    agent = SloAgent()
    agent_registry.register(agent)

    try:
        from agenttel_server.api.agents import _slo_agent_insights
        result = await _slo_agent_insights(agent)

        assert "agent" in result
        agent_info = result["agent"]
        assert_has_fields(agent_info, {
            "id": str,
            "name": str,
            "description": str,
            "status": str,
            "config": dict,
            "recent_actions": list,
        })

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# Error Budget: budget_remaining scale 0-100
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_error_budget_remaining_scale():
    """Error Budget agent stores budget_remaining as 0-1 fraction internally,
    but the API must return it as 0-100 percentage for the frontend.

    Frontend type: ErrorBudgetServiceStatus.min_budget_remaining is a number
    displayed as percentage (client.ts lines 561-569)
    """
    from datetime import datetime, timezone

    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.data.storage import storage
    from agenttel_server.models.service import Service
    from agenttel_server.models.slo import SloDefinition, SloType

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)

    svc = Service(name="api", tier="critical", first_seen=datetime.now(timezone.utc), last_seen=datetime.now(timezone.utc))
    await storage.save_service(svc)

    slo = SloDefinition(
        id="slo-test-1",
        name="API Availability",
        service_name="api",
        operation_name="GET /users",
        slo_type=SloType.AVAILABILITY,
        target=99.9,
        window_days=30,
    )
    await storage.save_slo(slo)

    try:
        from agenttel_server.api.agents import _error_budget_agent_insights
        from agenttel_server.models.slo import SloBudget

        # Not measured yet: no budget to report, so no service row
        assert (await _error_budget_agent_insights(agent))["service_budgets"] == []

        await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.42, burn_rate=1.5))
        result = await _error_budget_agent_insights(agent)

        [sb] = result["service_budgets"]
        # A 0.42 fraction is 42 % on the 0-100 scale the pages read
        assert sb["min_budget_remaining"] == 42.0
        assert sb["avg_budget_remaining"] == 42.0

    finally:
        agent_registry._agents.pop(agent.id, None)


@pytest.mark.asyncio
async def test_error_budget_warming_up_holds_contract():
    """A service a budget still warming up holds deploys to (a critical burn alert firing) is listed in
    warming_up_holds, as the frontend's WarmingUpHold reads it: its budget left on the 0-100 scale. It stays
    in warming_up_services and sets no zone."""
    from datetime import datetime, timedelta, timezone

    from agenttel_server.agents.error_budget import ErrorBudgetAgent
    from agenttel_server.api.agents import _error_budget_agent_insights
    from agenttel_server.data.storage import storage
    from agenttel_server.models.service import Service
    from agenttel_server.models.slo import SloBudget, SloDefinition, SloType

    agent = ErrorBudgetAgent()
    agent_registry.register(agent)
    now = datetime.now(timezone.utc)
    # This file's tests share the "default" tenant: a service of its own
    service = f"held-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, tier="critical", first_seen=now, last_seen=now))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="API Availability", service_name=service, operation_name="GET /users",
        slo_type=SloType.AVAILABILITY, target=99.9, window_days=30,
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.123, burn_rate=40.0, warming_up=True, covered_from=now - timedelta(hours=2),
        firing_alert={"severity": "critical", "threshold": 14.4, "long_window_hours": 1.0, "short_window_minutes": 5.0,
                      "long_burn_rate": 40.0, "short_burn_rate": 41.0, "covered": True},
    ))

    try:
        result = await _error_budget_agent_insights(agent)

        assert isinstance(result.get("warming_up_holds"), list)
        assert_list_items_have_fields(result["warming_up_holds"], {
            "service": str, "slo_id": str, "headline": str, "min_budget_remaining": (int, float),
        })
        assert [h for h in result["warming_up_holds"] if h["service"] == service] == [
            {"service": service, "slo_id": slo.id, "headline": f"Hold deploys to {service}", "min_budget_remaining": 12.3,
             "alert_cleared_at": None, "requests_to_recover": None, "hours_to_recover": None},
        ]
        assert service in result["warming_up_services"]
        assert service not in {b["service"] for b in result["service_budgets"]}

    finally:
        agent_registry._agents.pop(agent.id, None)


# ---------------------------------------------------------------------------
# capacity_alerts enrichment
# ---------------------------------------------------------------------------



def test_a_burn_alert_with_no_run_out_serves_null_not_0():
    from agenttel_server.api.insights_schemas import BurnAlertEntry, SloAgentInsights

    assert BurnAlertEntry(projected_exhaustion_hours=None).projected_exhaustion_hours is None
    assert BurnAlertEntry().projected_exhaustion_hours is None
    assert BurnAlertEntry(projected_exhaustion_hours=12.0).projected_exhaustion_hours == 12.0
    # What the insights route validates: a row at a burn of just over 1 stored null and raised here.
    insights = SloAgentInsights.model_validate({"alerts": [{"slo_name": "n", "projected_exhaustion_hours": None}]})
    assert insights.alerts[0].projected_exhaustion_hours is None
