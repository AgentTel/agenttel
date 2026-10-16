"""Coordinator request/response messaging between agents."""

from __future__ import annotations

from agenttel_server.agents.coordinator import AgentMessage, coordinator


async def test_coordinator_budget_query():
    """An agent queries the SLO agent for its budget through the coordinator."""
    # Register a mock SLO handler
    async def mock_slo_handler(message: AgentMessage) -> dict[str, object]:
        return {
            "status": "ok",
            "service": str(message.params.get("service", "")),
            "budgets": [
                {
                    "slo_id": "slo-1",
                    "budget_remaining": 0.22,
                    "burn_rate": 2.5,
                },
            ],
        }

    coordinator.register_handler("slo-agent", mock_slo_handler)

    response = await coordinator.send(AgentMessage(
        from_agent="error-budget-agent",
        to_agent="slo-agent",
        query="budget_status",
        params={"service": "payment-service"},
    ))

    assert response.error is None
    assert response.data["status"] == "ok"
    budgets = response.data["budgets"]
    assert len(budgets) == 1
    assert budgets[0]["budget_remaining"] == 0.22

async def test_coordinator_unregistered_agent():
    response = await coordinator.send(AgentMessage(
        from_agent="error-budget-agent",
        to_agent="nonexistent-agent",
        query="anything",
    ))
    assert response.error is not None
    assert "no registered handler" in response.error
