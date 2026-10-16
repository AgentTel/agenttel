"""Error Budget agent plugin: what the Error Budget agent adds to the platform."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agenttel_server.plugins import PluginContext


def register(ctx: PluginContext) -> None:
    from agenttel_server.agents.error_budget import ErrorBudgetAgent

    ctx.add_agent(lambda runtime: ErrorBudgetAgent(runtime=runtime))
