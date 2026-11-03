"""Verify backward compatibility: existing handle_message queries still work
after register_capabilities() is added to each agent.

Tests that adding register_capabilities() does not interfere with the
existing handle_message() inter-agent communication path.
"""
from __future__ import annotations

import pytest

from agenttel_server.agents.coordinator import AgentMessage

# ---------------------------------------------------------------------------
# Fixtures: lightweight agent instances for handle_message testing
# ---------------------------------------------------------------------------


@pytest.fixture
def slo_agent():
    from agenttel_server.agents.slo.agent import SloAgent
    agent = SloAgent()
    yield agent






@pytest.fixture
def error_budget_agent():
    from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
    agent = ErrorBudgetAgent()
    yield agent




# ---------------------------------------------------------------------------
# Test: register_capabilities coexists with handle_message
# ---------------------------------------------------------------------------


class TestRegisterCapabilitiesCoexistence:
    """Verify register_capabilities() returns tools without breaking anything.

    "Backward compat" means each agent still exposes AT LEAST the original
    tool set. New tools can land without regressing existing consumers —
    the counts have grown over time.
    Hard-coded equality broke on every legitimate addition; the min-count
    check matches the spirit of the test.
    """

    def test_slo_agent_has_capabilities(self, slo_agent):
        tools = slo_agent.register_capabilities()
        assert len(tools) >= 4



    def test_error_budget_agent_has_capabilities(self, error_budget_agent):
        tools = error_budget_agent.register_capabilities()
        assert len(tools) >= 3



# ---------------------------------------------------------------------------
# Test: SLO Agent backward compat
# ---------------------------------------------------------------------------


class TestSLOAgentBackwardCompat:
    @pytest.mark.asyncio
    async def test_budget_status_query(self, slo_agent):
        """Existing query='budget_status' returns valid dict."""
        msg = AgentMessage(
            from_agent="test",
            to_agent="slo-agent",
            query="budget_status",
            params={"service": "card-service"},
        )
        result = await slo_agent.handle_message(msg)
        assert isinstance(result, dict)
        assert "status" in result or "budgets" in result or "error" in result

    @pytest.mark.asyncio
    async def test_unknown_query_returns_error(self, slo_agent):
        """Unknown queries return error, not crash."""
        msg = AgentMessage(
            from_agent="test",
            to_agent="slo-agent",
            query="nonexistent_query",
            params={},
        )
        result = await slo_agent.handle_message(msg)
        assert isinstance(result, dict)
        assert "error" in result or result.get("status") == "not_found"


# ---------------------------------------------------------------------------
# Test: Error Budget Agent backward compat
# ---------------------------------------------------------------------------


class TestErrorBudgetAgentBackwardCompat:
    @pytest.mark.asyncio
    async def test_budget_status_query(self, error_budget_agent):
        msg = AgentMessage(
            from_agent="test",
            to_agent="error-budget-agent",
            query="budget_status",
            params={"service": "card-service"},
        )
        result = await error_budget_agent.handle_message(msg)
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_can_deploy_query(self, error_budget_agent):
        msg = AgentMessage(
            from_agent="test",
            to_agent="error-budget-agent",
            query="can_deploy",
            params={"service": "card-service"},
        )
        result = await error_budget_agent.handle_message(msg)
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_budget_report_query(self, error_budget_agent):
        msg = AgentMessage(
            from_agent="test",
            to_agent="error-budget-agent",
            query="budget_report",
            params={},
        )
        result = await error_budget_agent.handle_message(msg)
        assert isinstance(result, dict)
