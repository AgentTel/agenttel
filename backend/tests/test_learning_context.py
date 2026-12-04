"""Tests for each agent's learning summary — verifies that summarize functions bridge
learn() data back into reason() correctly for each agent."""

from __future__ import annotations

import pytest

from agenttel_server.agents.error_budget.learning import summarize_error_budget_learning
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.slo.learning import summarize_slo_learning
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
# Helpers — create memory instances with specific data
# ---------------------------------------------------------------------------


def _make_memory(agent_id: str = "test-agent") -> AgentMemory:
    """Create a fresh AgentMemory with an empty store."""
    mem = AgentMemory(agent_id)
    return mem


# ===========================================================================
# SLO Agent learning context
# ===========================================================================


class TestSummarizeSloLearning:
    def test_empty_memory_returns_empty(self):
        mem = _make_memory()
        result = summarize_slo_learning(mem)
        assert result == ""

    def test_with_proposals(self):
        mem = _make_memory()
        mem._stores.setdefault("default", {})["proposal_outcomes"] = [
            {"slo_type": "availability", "tier": "standard", "outcome": "accepted",
             "service": "svc", "operation": "op", "target": 0.999,
             "headroom_pct": 10, "timestamp": "2026-03-01T00:00:00"},
            {"slo_type": "latency", "tier": "critical", "outcome": "rejected",
             "service": "svc2", "operation": "op2", "target": 200,
             "headroom_pct": 20, "timestamp": "2026-03-02T00:00:00"},
            {"slo_type": "latency", "tier": "critical", "outcome": "proposed",
             "service": "svc3", "operation": "op3", "target": 300,
             "headroom_pct": 20, "timestamp": "2026-03-03T00:00:00"},
        ]
        result = summarize_slo_learning(mem)
        assert result != ""
        assert "3 total" in result
        assert "50% acceptance rate" in result  # of the 2 a person decided on

    def test_with_breaches_only(self):
        mem = _make_memory()
        mem._stores.setdefault("default", {})["slo_breaches"] = [
            {"slo_id": "slo-1", "service": "svc", "operation": "op",
             "burn_rate": 5.0, "budget_remaining": 0, "is_early_breach": True,
             "timestamp": "2026-03-01T00:00:00"},
        ]
        result = summarize_slo_learning(mem)
        assert result != ""
        assert "breach" in result.lower()


# ===========================================================================
# Error Budget Agent learning context
# ===========================================================================


class TestSummarizeErrorBudgetLearning:
    def test_empty_memory_returns_empty(self):
        mem = _make_memory()
        result = summarize_error_budget_learning(mem)
        assert result == ""

    def test_with_budget_events(self):
        mem = _make_memory()
        mem._stores.setdefault("default", {})["budget_events"] = [
            {"service": "svc", "event_type": "breach",
             "budget_remaining": 0.05, "burn_rate": 3.0,
             "from_zone": "", "to_zone": "",
             "timestamp": "2026-03-01T00:00:00"},
            {"service": "svc", "event_type": "breach",
             "budget_remaining": 0.02, "burn_rate": 5.0,
             "from_zone": "", "to_zone": "",
             "timestamp": "2026-03-02T00:00:00"},
        ]
        result = summarize_error_budget_learning(mem)
        assert result != ""
        assert "2 breaches" in result

    def test_with_forecast_accuracy(self):
        mem = _make_memory()
        mem._stores.setdefault("default", {})["forecast_accuracy"] = [
            {"service": "svc", "predicted_days": 5.0, "actual_days": 4.0,
             "error": 1.0, "abs_error": 1.0, "timestamp": "2026-03-01T00:00:00"},
        ]
        result = summarize_error_budget_learning(mem)
        assert result != ""
        assert "MAE" in result
