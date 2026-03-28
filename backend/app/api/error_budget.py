"""Error Budget Agent API endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.agents.registry import agent_registry
from app.core.audit import audit_logger

router = APIRouter(prefix="/api/error-budget", tags=["error-budget"])


class FreezeRequest(BaseModel):
    initiated_by: str = "user"
    note: str | None = None


class UnfreezeRequest(BaseModel):
    initiated_by: str = "user"
    note: str | None = None


class ThresholdUpdate(BaseModel):
    green: float = 0.50
    yellow: float = 0.25
    orange: float = 0.10


@router.post("/services/{service}/freeze")
async def freeze_service(service: str, body: FreezeRequest) -> dict:
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    now = datetime.now(timezone.utc).isoformat()
    freeze = {"reason": "manual", "started_at": now, "initiated_by": body.initiated_by, "note": body.note}
    await agent.memory.set(f"freeze_active_{service}", freeze)
    await audit_logger.log(
        agent_id="error-budget-agent", action_type="enforce_deployment_freeze",
        description=f"Manual freeze: {service}", status="executed",
    )
    return {"data": {"service": service, "frozen": True, "started_at": now}, "error": None}


@router.post("/services/{service}/unfreeze")
async def unfreeze_service(service: str, body: UnfreezeRequest) -> dict:
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    await agent.memory.set(f"freeze_active_{service}", None)
    await audit_logger.log(
        agent_id="error-budget-agent", action_type="lift_deployment_freeze",
        description=f"Manual unfreeze: {service}", status="executed",
    )
    return {"data": {"service": service, "frozen": False}, "error": None}


@router.post("/services/{service}/override")
async def override_freeze(service: str) -> dict:
    """Override freeze through approval workflow."""
    from ulid import ULID

    from app.core.policy import policy_engine
    from app.models.agent import AgentAction

    action = AgentAction(
        id=str(ULID()),
        agent_id="error-budget-agent",
        action_type="override_deployment_freeze",
        description=f"Override freeze for {service}",
        params={"service": service},
    )
    decision = await policy_engine.evaluate(action)
    return {"data": {"service": service, "approval_status": decision.value, "action_id": action.id}, "error": None}


@router.post("/what-if")
async def what_if_scenario(body: dict) -> dict:
    service = body.get("service", "")
    assumed_error_rate = body.get("assumed_error_rate", 0.01)
    target = 0.999
    scenario_burn_rate = assumed_error_rate / max(1.0 - target, 0.0001)

    return {
        "data": {
            "service": service,
            "assumed_error_rate": assumed_error_rate,
            "scenario_burn_rate": round(scenario_burn_rate, 2),
            "current_zone": "green",
            "scenario_zone": "orange" if scenario_burn_rate > 1.5 else "yellow",
            "scenario_forecast_hours": max(1, 720 / max(scenario_burn_rate, 0.01)),
        },
        "error": None,
    }


@router.get("/services/{service}/forecast")
async def service_forecast(service: str) -> dict:
    from app.agents.error_budget.forecasting import forecast_exhaustion_with_confidence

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
async def attribution_treemap(service: str | None = Query(None)) -> dict:
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    attributions = agent.memory.get("burn_attributions") or []
    if service:
        attributions = [a for a in attributions if a.get("service") == service]

    total_burn = sum(a.get("burn_contribution", 0) for a in attributions)
    nodes = []
    for a in attributions:
        share = round(a.get("burn_contribution", 0) / max(total_burn, 0.0001), 4)
        nodes.append({
            "service": a.get("service", ""),
            "operation": a.get("operation", ""),
            "burn_share": share,
            "burn_rate": a.get("burn_rate", 0),
            "error_rate": a.get("error_rate", 0),
        })
    nodes.sort(key=lambda n: n["burn_share"], reverse=True)
    return {"data": {"nodes": nodes, "total_burn": total_burn}, "error": None}


@router.put("/services/{service}/thresholds")
async def update_zone_thresholds(service: str, body: ThresholdUpdate) -> dict:
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    thresholds = {"green": body.green, "yellow": body.yellow, "orange": body.orange}
    await agent.memory.set(f"zone_thresholds_{service}", thresholds)
    return {"data": {"service": service, "thresholds": thresholds}, "error": None}
