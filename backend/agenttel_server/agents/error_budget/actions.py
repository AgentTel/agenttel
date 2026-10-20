"""Error Budget agent actions, run by the platform action gate (platform/actions.py)."""

from __future__ import annotations

from datetime import datetime, timezone

from agenttel_server.agents.memory import memory_for
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.actions import register_action_handler


async def enforce_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    memory = await memory_for("error-budget-agent")
    freezes = memory.get("deploy_freezes", {})
    freezes[service] = {"active": True, "reason": params.get("reason", "Budget exhausted"), "since": datetime.now(timezone.utc).isoformat()}
    await memory.set("deploy_freezes", freezes)
    return {"success": True, "message": f"Deploy freeze enforced on {service}"}


async def lift_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    memory = await memory_for("error-budget-agent")
    freezes = memory.get("deploy_freezes", {})
    if service in freezes:
        freezes[service]["active"] = False
        freezes[service]["lifted_at"] = datetime.now(timezone.utc).isoformat()
        await memory.set("deploy_freezes", freezes)
    return {"success": True, "message": f"Deploy freeze lifted on {service}"}


register_action_handler("enforce_deploy_freeze", enforce_deploy_freeze)
register_action_handler("lift_deploy_freeze", lift_deploy_freeze)
