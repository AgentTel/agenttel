"""Error Budget Agent API endpoints."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.schemas import FreezeOverrideEnvelope
from agenttel_server.auth.dependencies import require_operator
from agenttel_server.auth.models import UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.zones import DEFAULT_LINES, override_key

router = APIRouter(prefix="/api/error-budget", tags=["error-budget"])
_operator = [Depends(require_operator)]


class FreezeRequest(BaseModel):
    initiated_by: str = "user"  # ignored: the freeze records the signed-in user
    note: str | None = None


class UnfreezeRequest(BaseModel):
    initiated_by: str = "user"
    note: str | None = None


class ThresholdUpdate(BaseModel):
    # Values that aren't numbers keep FastAPI's own 422: strict, so true, false and a number in a string fail there
    # too, and never reach the order check as 1.0, 0.0 or the number
    green: float = Field(DEFAULT_LINES.green, strict=True)
    yellow: float = Field(DEFAULT_LINES.yellow, strict=True)
    orange: float = Field(DEFAULT_LINES.orange, strict=True)


async def manual_freeze(service: str, by: str, note: str | None = None) -> dict:
    """Freeze a service by hand (a row in deploy_freezes); idempotent and audited."""
    freeze, started = await storage.start_deploy_freeze(service, reason=note or "Manual freeze", started_by=by)
    if started:
        await audit_logger.log_action(
            agent_id="error-budget-agent", action_type="enforce_deployment_freeze",
            description=f"Manual freeze: {service} by {by}", input_data={"note": note}, status="executed",
            person=by, service=service,
        )
    return {"data": {
        "service": service, "frozen": True, "already_frozen": not started,
        "started_at": freeze.started_at.isoformat(), "started_by": freeze.started_by,
    }, "error": None}


async def manual_unfreeze(service: str, by: str, note: str | None = None) -> dict:
    """Lift a service's freeze by hand; idempotent and audited. Its row names the SLO the freeze named, as the
    lift the agent makes by itself does (freeze_slo), so an SLO's drill-down lists it where the freeze is, not
    on each SLO's of the service. A freeze that named none, as one made by hand, keeps a lift that names none,
    and so does one whose SLO can't be read once it's lifted (lifted_freeze_slo): the lift still stands."""
    from agenttel_server.agents.error_budget.service_budgets import lifted_freeze_slo

    lifted = await storage.lift_deploy_freeze(service, lifted_by=by)
    if lifted:
        froze_on = await lifted_freeze_slo(lifted)
        await audit_logger.log_action(
            agent_id="error-budget-agent", action_type="lift_deployment_freeze",
            description=f"Manual unfreeze: {service} by {by}",
            input_data={"note": note, **({"slo_id": froze_on} if froze_on else {})}, status="executed",
            person=by, service=service,
        )
    return {"data": {"service": service, "frozen": False, "was_frozen": lifted is not None}, "error": None}


@router.post("/services/{service}/freeze")
async def freeze_service(service: str, body: FreezeRequest, user: UserResponse = Depends(require_operator)) -> dict:
    return await manual_freeze(service, user.username, body.note)


@router.post("/services/{service}/unfreeze")
async def unfreeze_service(service: str, body: UnfreezeRequest, user: UserResponse = Depends(require_operator)) -> dict:
    return await manual_unfreeze(service, user.username, body.note)


@router.post(
    "/services/{service}/override",
    dependencies=_operator,
    response_model=FreezeOverrideEnvelope,
    summary="Ask to override a service's freeze",
    description="Ask the Error Budget agent to lift the service's freeze. It reads the freeze on the service first, "
    "before its policy: with none on, or a read of it that fails, nobody is asked and nothing runs, whatever the "
    "policy, and the answer is approval_status \"failed\" with result \"{service} wasn't frozen\" or \"The "
    "action failed\", as the one audit row says (\"Tried to lift a freeze: Override freeze for {service}\", "
    "naming no SLO). With one on, it follows the agent's saved policy: an override requires approval, so this "
    "creates an approval request (pending_approval) that keeps that freeze, and approved, lifts it while it's "
    "still on or nothing; under record-only it's only recorded (skipped), refused by a policy that denies it "
    "(denied), or run at once by one that allows it (executed). Every answer has result, the action's result in its "
    "words, null where the action has no words yet. Operator or admin.",
)
async def override_freeze(service: str) -> dict:
    """Ask to override a freeze: the agent reads the freeze on the service, then routes it through policy, decided
    with the agent's saved settings (ErrorBudgetAgent.act). That requires approval, so this creates an approval
    request; under record-only it's only recorded (approval_status "skipped"). With no freeze on, or a read of it
    that fails, nobody is asked: "failed", and ``result`` says which. ``result`` is there on every status: the
    action's result, or null where it has none."""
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
        tenant_id=get_tenant_id(),
    )
    result = await agent.act_for_person(action)
    return {"data": {
        "service": service, "approval_status": result.status, "action_id": action.id, "result": result.result,
    }, "error": None}


class WhatIfRequest(BaseModel):
    service: str
    # A fraction (0.01 = 1 %). Leave it out to model the service's current error rate.
    assumed_error_rate: float | None = None


async def _measured_budgets(service: str, *, availability_only: bool = False):
    """The service's budget from its measured SLOs, or 404 when it has none
    (no SLOs, none saw requests, or all are still warming up): no made-up budget to compute from."""
    from agenttel_server.agents.error_budget.service_budgets import summarize
    from agenttel_server.models.slo import SloType

    slos = await storage.list_slos(service_name=service)
    if availability_only:
        slos = [s for s in slos if s.slo_type == SloType.AVAILABILITY]
    sb = summarize(slos, await storage.get_all_slo_budgets()).get(service)
    if sb is None:
        kind = "availability SLO" if availability_only else "SLO"
        raise HTTPException(
            404, f"{service} has no measured {kind} budget yet (or it's warming up: under 24 h of history)",
        )
    return slos, sb


@router.post("/what-if")
async def what_if_scenario(body: WhatIfRequest) -> dict:
    """What happens to the service's tightest availability budget if its error rate changes."""
    from agenttel_server.agents.error_budget.forecasting import compute_what_if_scenario
    from agenttel_server.agents.error_budget.service_budgets import default_zone
    from agenttel_server.platform.slo.reads import supposing
    from agenttel_server.platform.telemetry_store import (
        TelemetryQueryLimitError,
        TelemetryStoreUnavailableError,
    )

    slos, sb = await _measured_budgets(body.service, availability_only=True)
    agent = agent_registry.get_agent("error-budget-agent")
    current_zone = (
        agent._classify_zone(sb.min_budget_remaining, service=body.service)
        if agent else default_zone(sb.min_budget_remaining)
    )
    # No requests in the last hour: no current rate, so what-if needs one assumed.
    current_error_rate = (
        round((1.0 - sb.objective) * sb.tightest_burn_rate, 6) if sb.tightest_burn_rate is not None else None
    )
    assumed = current_error_rate if body.assumed_error_rate is None else body.assumed_error_rate
    if assumed is None:
        raise HTTPException(
            422, f"{body.service} had no requests in the last hour, so there's no current error rate: give assumed_error_rate",
        )
    try:
        tightest = next(slo for slo in slos if slo.id == sb.tightest_slo_id)
        supposed = await supposing(get_tenant_id(), tightest, datetime.now(timezone.utc))
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        supposed = None  # what's in the window can't be read: taken as evenly spread
    result = compute_what_if_scenario(
        current_budget_remaining=sb.min_budget_remaining,
        current_burn_rate=sb.tightest_burn_rate,
        assumed_error_rate=assumed,
        target=sb.objective,
        window_days=sb.window_days,
        supposing=supposed,
    )
    # No burn means the budget never runs out: null, since JSON has no infinity.
    for key in ("projected_exhaustion_hours", "projected_exhaustion_days"):
        if not math.isfinite(result[key]):  # type: ignore[arg-type]
            result[key] = None
    return {
        "data": {
            "service": body.service,
            "current_error_rate": current_error_rate,
            "current_burn_rate": sb.tightest_burn_rate,
            "assumed_error_rate": assumed,
            "current_budget_remaining": sb.min_budget_remaining,
            "current_zone": current_zone,
            **result,
        },
        "error": None,
    }


@router.get("/services/{service}/forecast")
async def service_forecast(service: str) -> dict:
    """When the service's tightest budget runs out at its current burn, with
    confidence bands from the last day's 5-minute burn."""
    from agenttel_server.agents.error_budget.forecasting import forecast_exhaustion_with_confidence
    from agenttel_server.agents.error_budget.service_budgets import service_burn_history
    from agenttel_server.platform.slo.reads import supposing
    from agenttel_server.platform.telemetry_store import (
        TelemetryQueryLimitError,
        TelemetryStoreUnavailableError,
    )

    slos, sb = await _measured_budgets(service)
    supposed = None
    try:
        # The bands read the SLO the forecast is about, not the service's fastest.
        about = [slo for slo in slos if slo.id == sb.forecast_slo_id]
        now = datetime.now(timezone.utc)
        history = (await service_burn_history(get_tenant_id(), about, now)).get(service, [])
        if sb.forecast_firing and about and sb.forecast_remaining > 0:
            supposed = await supposing(get_tenant_id(), about[0], now)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        history = []  # no bands: too few samples to read

    result = forecast_exhaustion_with_confidence(
        budget_remaining=sb.forecast_remaining,
        burn_rate=sb.forecast_burn_rate,
        window_days=sb.forecast_window_days,
        burn_rate_history=history,
        sustained=sb.forecast_firing,
        slo_name=sb.forecast_slo_name if sb.forecast_firing else None,
        runs_out=lambda _: sb.forecast_hours,
        supposing=supposed,
        served_none=sb.forecast_served_none,
    )
    result["slo_id"] = sb.forecast_slo_id
    result["slo_name"] = sb.forecast_slo_name
    result["service"] = service

    return {"data": result, "error": None}


# Why a service's own lines were refused: they must read as zones, 0 < orange < yellow < green < 1. The 422 names
# the lines it checked after it.
LINES_OUT_OF_ORDER = "Lines are fractions between 0 and 1, with green above yellow above orange."


# The PUT replaces a service's lines in full: a line left out takes its default, not the line saved before.
@router.put(
    "/services/{service}/thresholds",
    dependencies=_operator,
    description=f"A line left out takes its default: green {DEFAULT_LINES.green}, yellow {DEFAULT_LINES.yellow}, "
    f"orange {DEFAULT_LINES.orange}.",
)
async def update_zone_thresholds(service: str, body: ThresholdUpdate) -> dict:
    # In order, so the at-risk line of every line set saved here is its yellow line (ZoneLines.at_risk_line).
    # A comparison with NaN is false, so NaN is refused too.
    if not 0 < body.orange < body.yellow < body.green < 1:
        # The lines as checked, a line left out at its default, each as Python writes a float: 0.25, 0.1
        raise HTTPException(
            422, f"{LINES_OUT_OF_ORDER} Got green {body.green}, yellow {body.yellow}, orange {body.orange}."
        )
    agent = agent_registry.get_agent("error-budget-agent")
    if not agent:
        raise HTTPException(404, "Error Budget agent not found")

    thresholds = {"green": body.green, "yellow": body.yellow, "orange": body.orange}
    await agent.memory.set(override_key(service), thresholds)
    return {"data": {"service": service, "thresholds": thresholds}, "error": None}
