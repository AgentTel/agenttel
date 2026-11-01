"""Error Budget agent actions, run by the platform action gate (platform/actions.py)."""

from __future__ import annotations

from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.actions import register_action_handler


async def enforce_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    _, started = await storage.start_deploy_freeze(
        service, reason=str(params.get("reason") or "Budget exhausted"),
        started_by=context.person or context.caller_agent_id or "error-budget-agent",
    )
    return {"success": True, "message": f"Deploy freeze enforced on {service}" if started else f"{service} was already frozen"}


async def lift_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    lifted = await storage.lift_deploy_freeze(service, lifted_by=context.person or context.caller_agent_id or "error-budget-agent")
    return {"success": True, "message": f"Deploy freeze lifted on {service}" if lifted else f"{service} wasn't frozen"}


register_action_handler("enforce_deployment_freeze", enforce_deploy_freeze)
register_action_handler("lift_deploy_freeze", lift_deploy_freeze)
