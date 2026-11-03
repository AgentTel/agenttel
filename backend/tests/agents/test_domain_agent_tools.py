"""Verify the built-in agents' tools are registered and produce valid SynthesisContribution.

Tests the create_tools() functions from each agent's tools.py module and
validates that all output models produce correct SynthesisContribution via
to_synthesis().
"""
from __future__ import annotations

from agenttel_server.models.capabilities import AgentTool, SynthesisContribution

# Expected tool registrations per agent
EXPECTED_TOOLS = {
    "slo-agent": [
        "get_budget_status",
        "list_slo_proposals",
        "get_burn_rate_history",
        "get_slo_compliance",
        "forecast_slo_breach",
        "create_slo",
        "adjust_slo_target",
    ],
    "error-budget-agent": [
        "get_budget_status",
        "check_deploy_safety",
        "get_budget_report",
        "enforce_deploy_freeze",
        "lift_deploy_freeze",
    ],
}


# ---------------------------------------------------------------------------
# T14a: Test create_tools() returns correct AgentTool lists
# ---------------------------------------------------------------------------


class TestSloTools:
    def test_create_tools_count(self):
        from agenttel_server.agents.slo.tools import create_tools
        tools = create_tools()
        assert len(tools) == 7

    def test_tool_names(self):
        from agenttel_server.agents.slo.tools import create_tools
        names = {t.name for t in create_tools()}
        assert names == set(EXPECTED_TOOLS["slo-agent"])

    def test_all_tools_have_required_fields(self):
        from agenttel_server.agents.slo.tools import create_tools
        for tool in create_tools():
            assert isinstance(tool, AgentTool)
            assert tool.input_schema is not None
            assert tool.output_schema is not None
            assert tool.handler is not None
            assert len(tool.when_to_use) > 0
            assert len(tool.description) > 0






class TestErrorBudgetTools:
    def test_create_tools_count(self):
        from agenttel_server.agents.error_budget.tools import create_tools
        assert len(create_tools()) == 5

    def test_tool_names(self):
        from agenttel_server.agents.error_budget.tools import create_tools
        names = {t.name for t in create_tools()}
        assert names == set(EXPECTED_TOOLS["error-budget-agent"])




# ---------------------------------------------------------------------------
# T14b: Total tool count across all agents
# ---------------------------------------------------------------------------


class TestTotalToolCount:
    def test_built_in_tool_total(self):
        from agenttel_server.agents.error_budget.tools import create_tools as eb_tools
        from agenttel_server.agents.slo.tools import create_tools as slo_tools

        assert len(slo_tools()) + len(eb_tools()) == 12


# ---------------------------------------------------------------------------
# T14c: to_synthesis() produces valid SynthesisContribution
# ---------------------------------------------------------------------------


class TestToSynthesis:
    """Verify every output model produces valid SynthesisContribution."""

    def test_slo_budget_status_synthesis(self):
        from agenttel_server.agents.slo.tools import SLOBudgetItem, SLOBudgetStatusOutput

        output = SLOBudgetStatusOutput(
            service="card-service",
            budgets=[
                SLOBudgetItem(
                    slo_id="s1",
                    slo_name="checkout-latency",
                    slo_type="latency",
                    target=0.99,
                    budget_remaining=0.23,
                    burn_rate=4.2,
                    budget_minutes_remaining=120,
                )
            ],
        )
        synth = output.to_synthesis()
        assert isinstance(synth, SynthesisContribution)
        assert len(synth.evidence) > 0
        assert "checkout-latency" in synth.evidence[0]
        assert synth.severity in ("critical", "high", "medium", "info")
        assert synth.confidence > 0

    def test_slo_budget_high_burn_rate_severity(self):
        from agenttel_server.agents.slo.tools import SLOBudgetItem, SLOBudgetStatusOutput

        output = SLOBudgetStatusOutput(
            service="svc",
            budgets=[
                SLOBudgetItem(
                    slo_id="s1",
                    slo_name="avail",
                    burn_rate=12.0,
                    budget_remaining=0.05,
                    firing_alert={"severity": "critical", "threshold": 14.4},
                )
            ],
        )
        synth = output.to_synthesis()
        assert synth.severity in ("critical", "high")




    def test_error_budget_deploy_safety_synthesis(self):
        from agenttel_server.agents.error_budget.tools import DeploySafetyOutput

        blocked = DeploySafetyOutput(
            service="api",
            can_deploy=False,
            reason="Budget exhausted",
            zone="red",
        )
        synth = blocked.to_synthesis()
        assert synth.severity == "critical"
        assert synth.root_cause is not None

    def test_empty_output_synthesis_not_none(self):
        """Empty results should still produce a valid SynthesisContribution."""
        from agenttel_server.agents.error_budget.tools import ErrorBudgetStatusOutput
        from agenttel_server.agents.slo.tools import SLOBudgetStatusOutput

        for cls in [SLOBudgetStatusOutput, ErrorBudgetStatusOutput]:
            synth = cls().to_synthesis()
            assert isinstance(synth, SynthesisContribution)
            assert isinstance(synth.summary, str)

