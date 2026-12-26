"""Error Budget agent actions, run by the platform action gate (platform/actions.py).

A freeze already on, or a lift with no freeze to lift, ran and did nothing: not carried out, with its
sentence as the reason. Its row reads "Tried to …", and a tool's answer is an error with that sentence.
A lift asked for through a tool names the SLO the freeze on its service named, read once, before policy, by
the tool (tools.py; ErrorBudgetAgent.ask_slo), which asks nobody with no freeze on or a read of the freeze that
fails: its request keeps it and gives it to the run in its params, so its row names it, lifted or not, and so
do the person's approval or rejection (platform/approval.py), and an SLO's drill-down lists them where the
freeze is. One whose params name no SLO, run at once or from a request that kept none,
names the SLO the freeze it lifted named, read once it lifts (lifted_freeze_slo), as its slo_id, as a lift by
hand does. One of a freeze that named none names none, and so does one whose SLO can't be read once it's
lifted, which is still done. Its request keeps the freeze it was asked about too: approved, the agent lifts
that freeze or nothing (ErrorBudgetAgent._execute_tool_lift), and this records the one it lifted.
"""

from __future__ import annotations

from agenttel_server.agents.error_budget.service_budgets import NOT_FROZEN, lifted_freeze_slo
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.deployment import DeployFreeze
from agenttel_server.platform.actions import register_action_handler
from agenttel_server.platform.gate_scope import gate_only


@gate_only
async def enforce_deploy_freeze(params: dict, context: ToolCallContext, service: str) -> dict:
    _, started = await storage.start_deploy_freeze(
        service, reason=str(params.get("reason") or "Budget exhausted"),
        started_by=context.person or context.caller_agent_id or "freeze tool",
    )
    if not started:
        return {"success": False, "message": f"{service} was already frozen"}
    return {"success": True, "message": f"Deploy freeze enforced on {service}"}


@gate_only
async def lift_deploy_freeze(
    params: dict, context: ToolCallContext, service: str, *, already_lifted: DeployFreeze | None = None,
) -> dict:
    """Lift the freeze on ``service``. ``already_lifted``: the one the agent lifted itself, the freeze an
    approved request was asked about, lifted only while it was on: recorded as any lift is."""
    lifted = already_lifted or await storage.lift_deploy_freeze(
        service, lifted_by=context.person or context.caller_agent_id or "error-budget-agent",
    )
    if not lifted:
        return {"success": False, "message": NOT_FROZEN.format(service=service)}
    froze_on = None if params.get("slo_id") else await lifted_freeze_slo(lifted)
    return {"success": True, "message": f"Deploy freeze lifted on {service}", **({"slo_id": froze_on} if froze_on else {})}


# Each freezes or lifts the service it's given: an approved request with none isn't run.
register_action_handler("enforce_deployment_freeze", enforce_deploy_freeze, needs=("service",))
register_action_handler("lift_deploy_freeze", lift_deploy_freeze, needs=("service",))
