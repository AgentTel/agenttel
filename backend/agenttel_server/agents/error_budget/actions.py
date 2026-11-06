"""Error Budget agent actions, run by the platform action gate (platform/actions.py).

A freeze already on, or a lift with no freeze to lift, ran and did nothing: not carried out, with its
sentence as the reason. Its row reads "Tried to …", and a tool's answer is an error with that sentence.
"""

from __future__ import annotations

from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.actions import register_action_handler


async def enforce_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    _, started = await storage.start_deploy_freeze(
        service, reason=str(params.get("reason") or "Budget exhausted"),
        started_by=context.person or context.caller_agent_id or "freeze tool",
    )
    if not started:
        return {"success": False, "message": f"{service} was already frozen"}
    return {"success": True, "message": f"Deploy freeze enforced on {service}"}


async def lift_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    lifted = await storage.lift_deploy_freeze(service, lifted_by=context.person or context.caller_agent_id or "error-budget-agent")
    if not lifted:
        return {"success": False, "message": f"{service} wasn't frozen"}
    return {"success": True, "message": f"Deploy freeze lifted on {service}"}


# Each freezes or lifts the service it's given: an approved request with none isn't run.
register_action_handler("enforce_deployment_freeze", enforce_deploy_freeze, needs=("service",))
register_action_handler("lift_deploy_freeze", lift_deploy_freeze, needs=("service",))
