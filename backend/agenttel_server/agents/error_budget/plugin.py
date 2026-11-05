"""Error Budget agent plugin: what the Error Budget agent adds to the platform."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agenttel_server.plugins import PluginContext

# The version of the agent plugin API this plugin was built for (agenttel_server.plugins).
AGENT_API_VERSION = 1


def register(ctx: PluginContext) -> None:
    from agenttel_server.agents.error_budget import (
        ErrorBudgetAgent,
        actions,  # noqa: F401 — registers its action handlers
    )

    ctx.add_agent(lambda runtime: ErrorBudgetAgent(runtime=runtime))
    ctx.add_viewer_tools("error-budget-agent", [
        "get_budget_status",
        "check_deploy_safety",
        "get_budget_report",
    ])
