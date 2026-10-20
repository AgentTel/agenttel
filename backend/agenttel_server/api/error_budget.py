"""Error Budget Agent API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.dependencies import require_operator
from agenttel_server.auth.models import UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage

router = APIRouter(prefix="/api/error-budget", tags=["error-budget"])
_operator = [Depends(require_operator)]


class FreezeRequest(BaseModel):
    initiated_by: str = "user"  # ignored: the freeze records the signed-in user
    note: str | None = None


class UnfreezeRequest(BaseModel):
    initiated_by: str = "user"
    note: str | None = None


class ThresholdUpdate(BaseModel):
    green: float = 0.50
    yellow: float = 0.25
    orange: float = 0.10


async def manual_freeze(service: str, by: str, note: str | None = None) -> dict:
    """Freeze a service by hand (a row in deploy_freezes); idempotent and audited."""
    freeze, started = await storage.start_deploy_freeze(service, reason=note or "Manual freeze", started_by=by)
    if started:
        await audit_logger.log_action(
            agent_id="error-budget-agent", action_type="enforce_deployment_freeze",
            description=f"Manual freeze: {service} by {by}", input_data={"note": note}, status="executed",
        )
    return {"data": {
        "service": service, "frozen": True, "already_frozen": not started,
        "started_at": freeze.started_at.isoformat(), "started_by": freeze.started_by,
    }, "error": None}


async def manual_unfreeze(service: str, by: str, note: str | None = None) -> dict:
    """Lift a service's freeze by hand; idempotent and audited."""
    lifted = await storage.lift_deploy_freeze(service, lifted_by=by)
    if lifted:
        await audit_logger.log_action(
            agent_id="error-budget-agent", action_type="lift_deployment_freeze",
            description=f"Manual unfreeze: {service} by {by}", input_data={"note": note}, status="executed",
        )
    return {"data": {"service": service, "frozen": False, "was_frozen": lifted is not None}, "error": None}


@router.post("/services/{service}/freeze")
async def freeze_service(service: str, body: FreezeRequest, user: UserResponse = Depends(require_operator)) -> dict:
    return await manual_freeze(service, user.username, body.note)


@router.post("/services/{service}/unfreeze")
async def unfreeze_service(service: str, body: UnfreezeRequest, user: UserResponse = Depends(require_operator)) -> dict:
    return await manual_unfreeze(service, user.username, body.note)


@router.post("/services/{service}/override", dependencies=_operator)
async def override_freeze(service: str) -> dict:
    """Ask to override a freeze: the agent routes it through policy, which
    requires approval, so this creates an approval request."""
    from ulid import ULID

    from agenttel_server.models.agent import AgentAction

    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="override_deployment_freeze",
        description=f"Override freeze for {service}",
        params={"service": service},
    )
    result = await agent.act(action)
    return {"data": {"service": service, "approval_status": result.status, "action_id": action.id}, "error": None}


class WhatIfRequest(BaseModel):
    service: str
    assumed_error_rate: float = 0.01


@router.post("/what-if")
async def what_if_scenario(body: WhatIfRequest) -> dict:
    from agenttel_server.agents.error_budget.forecasting import compute_what_if_scenario

    agent = agent_registry.get_agent("error-budget-agent")

    # Read current budget state from agent or use defaults
    current_budget_remaining = 0.5
    current_burn_rate = 0.5
    current_error_rate = 0.0
    target = 0.999
    current_zone = "green"

    if agent:
        # Try to find service in recent observations
        budget_data = agent.memory.get(f"budget_{body.service}") or {}
        if isinstance(budget_data, dict) and budget_data:
            current_budget_remaining = float(budget_data.get("budget_remaining", 0.5))
            current_burn_rate = float(budget_data.get("burn_rate", 0.5))
            target = float(budget_data.get("target", 0.999))
        current_error_rate = (1.0 - target) * current_burn_rate
        current_zone = agent._classify_zone(current_budget_remaining, service=body.service)

    result = compute_what_if_scenario(
        current_budget_remaining=current_budget_remaining,
        current_burn_rate=current_burn_rate,
        assumed_error_rate=body.assumed_error_rate,
        target=target,
    )

    return {
        "data": {
            "service": body.service,
            "current_error_rate": round(current_error_rate, 6),
            "assumed_error_rate": body.assumed_error_rate,
            "current_budget_remaining": current_budget_remaining,
            "current_zone": current_zone,
            **result,
        },
        "error": None,
    }


@router.get("/services/{service}/forecast")
async def service_forecast(service: str) -> dict:
    from agenttel_server.agents.error_budget.forecasting import forecast_exhaustion_with_confidence

    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    # Read current budget state from agent memory
    budget_data = agent.memory.get(f"budget_{service}") or {}
    budget_remaining = float(budget_data.get("budget_remaining", 0.5))
    burn_rate = float(budget_data.get("burn_rate", 0.5))
    window_days = int(budget_data.get("window_days", 30))

    # Read burn rate history for confidence bands
    burn_history = agent.memory.get(f"burn_rate_history_{service}") or []

    result = forecast_exhaustion_with_confidence(
        budget_remaining=budget_remaining,
        burn_rate=burn_rate,
        window_days=window_days,
        burn_rate_history=burn_history,
    )
    result["service"] = service

    return {"data": result, "error": None}


@router.get("/attribution/treemap")
async def attribution_treemap(service: object = Query(None)) -> dict:
    from agenttel_server.agents.error_budget.attribution import build_attribution_treemap

    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    attributions = agent.memory.get("burn_attributions") or []
    if not isinstance(attributions, list):
        attributions = []
    if service:
        attributions = [a for a in attributions if isinstance(a, dict) and a.get("service") == service]

    nodes = build_attribution_treemap(attributions)
    total_burn = sum(float(a.get("burn_contribution", 0) or 0) for a in attributions)
    total_operations = len(nodes)

    return {"data": {"nodes": nodes, "total_burn": total_burn, "total_operations": total_operations}, "error": None}


@router.put("/services/{service}/thresholds", dependencies=_operator)
async def update_zone_thresholds(service: str, body: ThresholdUpdate) -> dict:
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    thresholds = {"green": body.green, "yellow": body.yellow, "orange": body.orange}
    await agent.memory.set(f"zone_thresholds_{service}", thresholds)
    return {"data": {"service": service, "thresholds": thresholds}, "error": None}
