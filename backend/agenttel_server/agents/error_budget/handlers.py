"""Error Budget Agent — handler functions for executing budget-related actions."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from agenttel_server.core.audit import audit_logger
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.notifications import inbox_severity
from agenttel_server.platform.slo.windows import burn_or_none, burn_words
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


async def execute_freeze(
    agent_id: str,
    action: AgentAction,
) -> AgentAction:
    """Enforce a deployment freeze on a service (a row in ``deploy_freezes``). One already on, as when a
    person froze it before the request was approved, stays as it is: the run did nothing, and its row
    and result say so ("checkout was already frozen")."""
    svc = str(action.params.get("service", ""))
    # The loop's own request rests on a budget. One asked for through the tool is whoever asked's.
    on_budget = "budget_remaining" in action.params
    started_by = agent_id if on_budget else str(action.params.get("requested_by") or "freeze tool")
    # What the budget it rests on counted: a request from before that rule recorded nothing.
    recorded = action.params.get("sli_sets")
    freeze, started = await storage.start_deploy_freeze(
        svc, reason=action.description, started_by=started_by,
        sli_sets={str(k): str(v) for k, v in recorded.items()} if on_budget and isinstance(recorded, dict) else None,
    )

    action.executed_at = datetime.now(timezone.utc)
    if not started:
        action.status, action.result = "failed", f"{svc} was already frozen"
        await audit_logger.log_action(
            agent_id=agent_id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"service": svc, "freeze_active": True, "freeze_id": freeze.id, "result": action.result},
            status="failed",
            outcome_detail=action.result,
        )
        return action

    action.status = "executed"
    action.result = f"Deployment freeze enforced on {svc}"

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        output_data={"service": svc, "freeze_active": True, "freeze_id": freeze.id},
        status="executed",
    )

    try:
        await event_bus.publish(
            "deployment_freeze_enforced",
            {
                "service": svc,
                "budget_remaining": action.params.get("budget_remaining"),
                "burn_rate": action.params.get("burn_rate"),
            },
            agent_id=agent_id,
        )
    except Exception as e:
        logger.warning("Failed to publish deployment_freeze_enforced event: %s", e)

    # A freeze asked for through a tool read no budget, so it names none.
    why = (
        f"Error budget at {float(action.params['budget_remaining']) * 100:.1f}%. "
        f"Burn rate: {burn_words(burn_or_none(action.params.get('burn_rate')))}. "
        f"No deployments allowed until the budget recovers."
    ) if "budget_remaining" in action.params else f"Reason: {action.params.get('reason') or action.description}"
    try:
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=f"Deployment Freeze: {svc}",
            body=f"Deployment freeze enforced on {svc}. {why}",
            event_type="agent_action",
            severity="high",
            link="/agents/error-budget-agent",
        )
    except Exception as e:
        logger.warning("Failed to send deployment freeze notification: %s", e)

    return action


async def execute_lift_freeze(
    agent_id: str,
    action: AgentAction,
) -> AgentAction:
    """Lift a deployment freeze on a service. None on, as when a person asked to override a freeze that
    ended before it was approved, or on a service that wasn't frozen: the run did nothing, and its row and
    result say so ("checkout wasn't frozen"), with no word that a freeze was lifted."""
    svc = str(action.params.get("service", ""))
    lifted = await storage.lift_deploy_freeze(svc, lifted_by=agent_id)
    action.executed_at = datetime.now(timezone.utc)
    if lifted is None:
        action.status, action.result = "failed", f"{svc} wasn't frozen"
        await audit_logger.log_action(
            agent_id=agent_id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"service": svc, "freeze_active": False, "result": action.result},
            status="failed",
            outcome_detail=action.result,
        )
        return action
    freeze_start = lifted.started_at.isoformat()

    action.status = "executed"
    action.result = f"Deployment freeze lifted on {svc}"

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        output_data={
            "service": svc,
            "freeze_active": False,
            "freeze_duration_started": str(freeze_start),
        },
        status="executed",
        approved_by=action.approved_by,  # a person approved it: Activity words the lift from them
    )

    try:
        await event_bus.publish(
            "deployment_freeze_lifted",
            {
                "service": svc,
                "budget_remaining": action.params.get("budget_remaining", 0),
            },
            agent_id=agent_id,
        )
    except Exception as e:
        logger.warning("Failed to publish deployment_freeze_lifted event: %s", e)

    try:
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=f"Freeze Lifted: {svc}",
            body=(
                f"Deployment freeze lifted on {svc}. "
                f"Error budget recovered to "
                f"{float(action.params.get('budget_remaining', 0)) * 100:.1f}%. "
                f"Deployments are now allowed."
            ),
            event_type="agent_action",
            severity="info",
            link="/agents/error-budget-agent",
        )
    except Exception as e:
        logger.warning("Failed to send freeze lifted notification: %s", e)

    return action


async def execute_budget_warning(
    agent_id: str,
    action: AgentAction,
) -> AgentAction:
    """Issue a budget warning notification."""
    svc = str(action.params.get("service", ""))
    zone = str(action.params.get("zone", "yellow"))
    severity = str(action.params.get("severity", "medium"))

    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Budget warning issued for {svc} — {zone} zone, "
        f"severity {severity}"
    )

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )

    try:
        await event_bus.publish(
            "budget_warning",
            {
                "service": svc,
                "zone": zone,
                "severity": severity,
                "budget_remaining": action.params.get("budget_remaining", 0),
                "burn_rate": action.params.get("burn_rate", 0),
                "recommendation": action.params.get("recommendation", ""),
            },
            agent_id=agent_id,
        )
    except Exception as e:
        logger.warning("Failed to publish budget_warning event: %s", e)

    try:
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=f"Budget Warning [{severity.upper()}]: {svc}",
            body=(
                f"Service {svc} is in the {zone} budget zone. "
                f"Budget remaining: "
                f"{float(action.params.get('budget_remaining', 0)) * 100:.1f}%. "
                f"Recommendation: {action.params.get('recommendation', 'N/A')}."
            ),
            event_type="slo_alert",
            severity=inbox_severity(severity),
            link="/agents/error-budget-agent",
        )
    except Exception as e:
        logger.warning("Failed to send budget warning notification: %s", e)

    return action


async def execute_reallocation(
    agent_id: str,
    action: AgentAction,
) -> AgentAction:
    """Record a budget reallocation recommendation."""
    from_svc = str(action.params.get("from_service", ""))
    to_svc = str(action.params.get("to_service", ""))

    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Budget reallocation recommended: {from_svc} -> {to_svc}"
    )

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )

    try:
        await event_bus.publish(
            "budget_reallocation_recommended",
            {
                "from_service": from_svc,
                "to_service": to_svc,
                "reasoning": action.params.get("reasoning", ""),
            },
            agent_id=agent_id,
        )
    except Exception as e:
        logger.warning("Failed to publish budget_reallocation_recommended event: %s", e)

    return action


async def execute_budget_report(
    agent_id: str,
    action: AgentAction,
) -> AgentAction:
    """Generate and publish a budget report."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Budget report generated for "
        f"{action.params.get('service_count', 0)} services"
    )

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data={"summary": action.params.get("summary", "")},
        output_data={
            "service_count": action.params.get("service_count", 0),
        },
        status="executed",
    )

    try:
        await event_bus.publish(
            "budget_report_generated",
            {
                "summary": action.params.get("summary", ""),
                "service_count": action.params.get("service_count", 0),
            },
            agent_id=agent_id,
        )
    except Exception as e:
        logger.warning("Failed to publish budget_report_generated event: %s", e)

    return action
