"""SLO agent plugin: what the SLO agent adds to the platform."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agenttel_server.plugins import PluginContext


def register(ctx: PluginContext) -> None:
    from agenttel_server.agents.slo import (
        SloAgent,
        actions,  # noqa: F401 — registers its action handlers
    )

    ctx.add_agent(lambda runtime: SloAgent(runtime=runtime))
    ctx.add_viewer_tools("slo-agent", [
        "get_budget_status",
        "list_slo_proposals",
        "get_burn_rate_history",
        "get_slo_compliance",
        "forecast_slo_breach",
    ])
