"""Error Budget Agent — handler functions for executing budget-related actions."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import datetime, timezone

from agenttel_server.agents.error_budget.policy import get_deployment_policy, zone_recommendation
from agenttel_server.agents.error_budget.service_budgets import (
    NOT_FROZEN,
    WarmingUpHold,
    lifted_freeze_slo,
)
from agenttel_server.agents.error_budget.warning_delivery import (
    KeptWarning,
    WarningDelivery,
    channels_now,
    forget_warning,
    kept_warning,
    replaced_in_the_bell,
)
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.deployment import DeployFreeze
from agenttel_server.models.slo import format_threshold
from agenttel_server.platform.actions import RefusedBeforePolicy
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.notifications import Alert, goes_to_channels, inbox_severity
from agenttel_server.platform.slo.windows import (
    burn_or_none,
    format_budget_left,
    format_burn,
    measured_over,
)
from agenttel_server.platform.telemetry_store.series import to_utc
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

# The agent's notices, in the bell: the title says what happened and where, the line under it how low
# the budget is and what that means for deploys. {left} is the budget left as the screens show it,
# {measured} the span it covers when that's less than its SLO's window, " (measured over 1.1 of 30 days)",
# else nothing (budget_measured), {burn} the last hour's burn, {lift} the line the freeze lifts over by
# itself, as the agent's page shows it. Each body is also its action's line in the activity on Home and
# on the service page.
#
# A freeze's or a lift's body is the budget it was decided on, then what that means for deploys. The agent's
# own freeze or lift that didn't happen (only recorded, refused by its policy, or run on a service already
# frozen, or no longer frozen) reads the first sentence alone (freeze_budget, lift_budget). A lift's notice ends with
# the advice of the zone it's back in, as its reason does: "Its budget is back to 90.0% left (measured over 1.1 of 30
# days): safe to deploy."; one on no budget read, as for an override, says deploys can go ahead.
FREEZE_TITLE = "Deployment freeze recorded on {service}"
FREEZE_BURNING = "Its budget is down to {left} left{measured}, burning at {burn} over the last hour."
# The last hour had requests, and none of them spent any budget.
FREEZE_NONE_SPENT = "Its budget is down to {left} left{measured}, with none of it spent in the last hour."
FREEZE_NO_REQUESTS = "Its budget is down to {left} left{measured}, with no requests in the last hour."
# What a budget still warming up that holds deploys adds to its sentence (hold_recovery): once it's spent and no
# alert fires, when the last one cleared and what brings it back above 0%; held only by a firing alert, when it ends.
HOLD_ALERT_CLEARED = "The alert cleared {ago}."
HOLD_BACK = "Its budget is back above 0% once {requests}{time}."
HOLD_BACK_TIME = ": {time} at its rate so far"
HOLD_BACK_IN_HOURS = "in about {n} hours"
HOLD_BACK_IN_AN_HOUR = "in about an hour"
HOLD_BACK_SOON = "in under an hour"
HOLD_BY_ALERT = "The hold ends when the alert clears, unless the budget is spent by then."
FREEZE_HOLDS = "No deploys until it's back above {lift}."
# Asked for through a tool, which reads no budget: whoever asked gave a reason.
FREEZE_BODY_ASKED = "Reason given: {reason}"
LIFT_TITLE = "Deployment freeze lifted on {service}"
LIFT_BUDGET = "Its budget is back to {left} left{measured}."
LIFT_ADVICE = "Its budget is back to {left} left{measured}: {advice}."
LIFT_GO_AHEAD = "Deploys can go ahead."
WARNING_TITLE = "Budget warning on {service}"
WARNING_BUDGET = "Its budget is down to {left} left{measured}"
# The agent page's deploy advice (deployAdvice.ts), by the zone read from the service's own thresholds: safe to
# deploy above the green line, with care from there down to the yellow, fixes only from the yellow down to the
# orange, and hold under the orange line. A frozen service reads as red there, whatever its budget. Every freeze,
# lift and warning reason ends with its zone's advice; green's is "safe to deploy", from the green deploy headline.
# A warning about a deploy in green gives none (deploy_advice): "safe to deploy" beside "Consider rolling back"
# contradicts itself.
DEPLOY_ADVICE = {
    "green": "safe to deploy", "yellow": "deploy with care", "orange": "deploy fixes only", "red": "hold deploys",
}
# What the reasoning for a service opens with, an LLM's or with none the agent's own, the "Why" a person reads on a
# freeze or a lift they approve: its notices' words, naming the service (WARNING_BUDGET and a freeze's, or
# LIFT_BUDGET), never a zone's colour.
REASONING_DOWN = "{service}'s budget is down to {left} left{measured}"
REASONING_BACK = "{service}'s budget is back to {left} left{measured}"


def _recommended(params: dict[str, object], zone: str) -> str:
    """What the agent recommends beyond the deploy advice, as a sentence of its own, or "" when nothing:
    a deploy to roll back, or an LLM's words. Its heuristics' own recommendation, the zone's deployment
    policy ("Deploy with approval", "Bug fixes only") and its forecast, is that advice in other words."""
    text = str(params.get("recommendation") or "").strip()
    forecast = params.get("forecast")
    if text == zone_recommendation(zone, forecast if isinstance(forecast, dict) else {}):
        return ""
    text = text.removeprefix(f"{get_deployment_policy(zone)['description']}. ").strip()
    return text if not text or text.endswith((".", "?", "!")) else f"{text}."


def budget_measured(params: Mapping[str, object]) -> str:
    """What a decision's budget left is followed by: " (measured over 1.1 of 30 days)" while the budget it was
    decided on covers less than its SLO's window (``budget_span``: ServiceBudget.budget_span, its tightest
    SLO's), else nothing, as for one decided before decisions carried it."""
    span = params.get("budget_span")
    return measured_over(span if isinstance(span, str) else None)


def freeze_budget(params: Mapping[str, object]) -> str | None:
    """The budget a freeze was decided on, its notice's first sentence: "Its budget is down to 4.2% left,
    burning at 3.1× over the last hour.", "Its budget is down to 4.2% left (measured over 1.1 of 30 days),
    burning at 3.1× over the last hour." on a day of history. None for one asked for through a tool, which
    read no budget."""
    if "budget_remaining" not in params:
        return None
    left = format_budget_left(float(params["budget_remaining"]))  # type: ignore[arg-type]
    measured = budget_measured(params)
    burn = burn_or_none(params.get("burn_rate"))
    if burn is None:
        return FREEZE_NO_REQUESTS.format(left=left, measured=measured)
    if burn == 0:
        return FREEZE_NONE_SPENT.format(left=left, measured=measured)
    return FREEZE_BURNING.format(left=left, measured=measured, burn=format_burn(burn))


def _ago(at: datetime, now: datetime) -> str:
    """How long ago, in whole units rounded down, as formatWhen does on the screens."""
    minutes = max(0, int((now - to_utc(at)).total_seconds() // 60))
    if minutes < 1:
        return "less than a minute ago"
    if minutes < 60:
        return "1 minute ago" if minutes == 1 else f"{minutes} minutes ago"
    return "about an hour ago" if minutes < 120 else f"about {minutes // 60} hours ago"


def _more_requests(n: int, threshold_ms: float | None) -> str:
    """"about 1,200 more requests succeed", "1 more request is under 250 ms": up to two figures from 10,
    exact and without "about" below."""
    step = 10 ** max(0, len(str(n)) - 2)
    count = f"about {math.ceil(n / step) * step:,}" if n >= 10 else str(n)
    if threshold_ms is None:
        return f"{count} more request succeeds" if n == 1 else f"{count} more requests succeed"
    under = format_threshold(threshold_ms)
    return f"{count} more request is under {under}" if n == 1 else f"{count} more requests are under {under}"


def hold_recovery(hold: WarmingUpHold, now: datetime) -> str:
    """What follows freeze_budget's sentence for a budget still warming up that holds deploys: "The alert
    cleared 19 minutes ago. Its budget is back above 0% once about 1,200 more requests succeed: in about 2
    hours at its rate so far." Held with budget left, by a firing alert alone: when that ends. "" for a spent
    one whose alert still fires, or with nothing to go by."""
    if hold.budget_remaining > 0:
        return HOLD_BY_ALERT
    said = []
    if hold.alert_cleared_at is not None:
        said.append(HOLD_ALERT_CLEARED.format(ago=_ago(hold.alert_cleared_at, now)))
    if hold.requests_to_recover is not None:
        time = ""
        if hold.hours_to_recover is not None:
            hours = math.ceil(hold.hours_to_recover)
            time = HOLD_BACK_TIME.format(time=(
                HOLD_BACK_SOON if hold.hours_to_recover < 1
                else HOLD_BACK_IN_AN_HOUR if hours == 1 else HOLD_BACK_IN_HOURS.format(n=hours)
            ))
        said.append(HOLD_BACK.format(requests=_more_requests(hold.requests_to_recover, hold.threshold_ms), time=time))
    return " ".join(said)


def hold_reason(hold: WarmingUpHold, now: datetime) -> str:
    """Why a budget still warming up holds deploys, and until when: Ask Agent's answer and the deploy tool's."""
    return " ".join(said for said in (freeze_budget(hold.params), hold_recovery(hold, now)) if said)


def freeze_notice(params: dict[str, object], description: str, lift: str) -> tuple[str, str]:
    """A freeze's title and body. ``lift``: the line it lifts over by itself, "15%"."""
    title = FREEZE_TITLE.format(service=params.get("service", ""))
    budget = freeze_budget(params)
    if budget is None:
        return title, FREEZE_BODY_ASKED.format(reason=params.get("reason") or description)
    return title, f"{budget} {FREEZE_HOLDS.format(lift=lift)}"


def lift_budget(params: Mapping[str, object]) -> str | None:
    """The budget a lift was decided on, its notice's first sentence: "Its budget is back to 18.4% left."
    None when none was read, as for an override."""
    if params.get("budget_remaining") is None:
        return None
    return LIFT_BUDGET.format(
        left=format_budget_left(float(params["budget_remaining"])), measured=budget_measured(params),  # type: ignore[arg-type]
    )


def lift_notice(params: dict[str, object]) -> tuple[str, str]:
    """A lift's title and body: the budget it lifted on, with the span it covers, and the advice of the zone it's
    back in ("Its budget is back to 90.0% left (measured over 1.1 of 30 days): safe to deploy."). With no budget
    read, as for an override, deploys can go ahead; with no zone, as for one decided before lifts carried it, the
    budget and then that."""
    title = LIFT_TITLE.format(service=params.get("service", ""))
    budget = lift_budget(params)
    if budget is None:
        return title, LIFT_GO_AHEAD
    advice = DEPLOY_ADVICE.get(str(params.get("zone", "")))
    if advice is None:
        return title, f"{budget} {LIFT_GO_AHEAD}"
    return title, LIFT_ADVICE.format(
        left=format_budget_left(float(params["budget_remaining"])), measured=budget_measured(params), advice=advice,  # type: ignore[arg-type]
    )


def deploy_advice(zone: str, *, frozen: bool, deploy_warning: bool = False) -> str | None:
    """The deploy advice a freeze, lift or warning reason or notice gives: its zone's, a frozen service's being to
    hold deploys. A warning about a deploy in green (``deploy_warning``) gives none: "safe to deploy" beside
    "Consider rolling back" contradicts itself."""
    if frozen:
        return DEPLOY_ADVICE["red"]
    if deploy_warning and zone == "green":
        return None
    return DEPLOY_ADVICE.get(zone)


def warning_notice(params: dict[str, object], frozen: bool) -> tuple[str, str]:
    """A budget warning's title and body: the deploy advice of its zone, as the agent's page gives it, a
    frozen service's being to hold deploys, then any recommendation. One about a deploy in green gives no advice
    ("Its budget is down to 80.0% left. Consider rolling back checkout v1.2.3.")."""
    zone = str(params.get("zone", "yellow"))
    budget = WARNING_BUDGET.format(
        left=format_budget_left(float(params.get("budget_remaining", 0))), measured=budget_measured(params),  # type: ignore[arg-type]
    )
    advice = deploy_advice(zone, frozen=frozen, deploy_warning="deploy_correlation" in params)
    body = f"{budget}: {advice}." if advice else f"{budget}."
    recommended = _recommended(params, zone)
    return WARNING_TITLE.format(service=params.get("service", "")), f"{body} {recommended}" if recommended else body


def reasoning_opening(
    service: str, budget_remaining: float, zone: str, *, frozen: bool, lifts: bool, span: str | None = None,
    deploy_warning: bool = False,
) -> str:
    """What the reasoning for a service opens with, an LLM's or the agent's own, as its notices word it: its
    budget, then the deploy advice of its zone, a frozen service's being to hold deploys ("checkout's budget is
    down to 4.2% left: hold deploys."). ``lifts``: its budgets lift its freeze (can_lift_freeze), so its budget is back, with the advice
    of the zone it's back in ("checkout's budget is back to 35.0% left: deploy with care."), back in green
    green's ("checkout's budget is back to 90.0% left: safe to deploy."). One in green and not frozen, shown
    only when every service is green and the LLM is asked about a forecast or a correlation, ends with green's
    advice too ("checkout's budget is down to 90.0% left: safe to deploy."), unless a deploy looks like the cause
    of its burn.
    ``span``: how much of its window the budget covers when that's less (ServiceBudget.budget_span),
    said as its notices say it ("checkout's budget is down to 4.2% left (measured over 1.1 of 30 days): hold
    deploys."). ``deploy_warning``: a deploy looks like the cause of its burn, so in green it gives no advice
    ("checkout's budget is down to 80.0% left (measured over 1.1 of 30 days).")."""
    budget = (REASONING_BACK if lifts else REASONING_DOWN).format(
        service=service, left=format_budget_left(budget_remaining), measured=measured_over(span),
    )
    advice = DEPLOY_ADVICE.get(zone) if lifts else deploy_advice(zone, frozen=frozen, deploy_warning=deploy_warning)
    return f"{budget}: {advice}." if advice else f"{budget}."


@gate_only
async def execute_freeze(
    agent_id: str,
    action: AgentAction,
    *,
    lift: str,
) -> AgentAction:
    """Enforce a deployment freeze on a service (a row in ``deploy_freezes``). One already on, as when a
    person froze it before the request was approved, stays as it is: the run did nothing, and its row
    and result say so ("checkout was already frozen"). ``lift``: the line it lifts over by itself, for
    its notice ("15%"). The agent's own freeze, recorded, has its notice's body as its row's description,
    its line in the activity, as a lift the agent asked about has its own words once it lifts; not
    recorded, the budget it was decided on, its notice's first sentence. One asked for through a tool
    keeps the asker's words there, as on its card, the same as when its policy lets the action gate run it."""
    svc = str(action.params.get("service", ""))
    # The loop's own request rests on a budget. One asked for through the tool is whoever asked's.
    on_budget = "budget_remaining" in action.params
    started_by = agent_id if on_budget else str(action.params.get("requested_by") or "freeze tool")
    # A freeze asked for through a tool read no budget, so its notice names none.
    title, body = freeze_notice(action.params, action.description, lift)
    # What the budget it rests on counted: a request from before that rule recorded nothing.
    recorded = action.params.get("sli_sets")
    freeze, started = await storage.start_deploy_freeze(
        # The agent's request asks a question; its freeze's reason is the budget it rests on. A person's
        # through a tool keeps their words.
        svc, reason=body if on_budget else action.description, started_by=started_by,
        sli_sets={str(k): str(v) for k, v in recorded.items()} if on_budget and isinstance(recorded, dict) else None,
    )

    action.executed_at = datetime.now(timezone.utc)
    if not started:
        action.status, action.result = "failed", f"{svc} was already frozen"
        await audit_logger.log_action(
            agent_id=agent_id,
            action_type=action.action_type,
            description=freeze_budget(action.params) or action.description,
            input_data=action.params,
            output_data={"service": svc, "freeze_active": True, "freeze_id": freeze.id, "result": action.result},
            status="failed",
            outcome_detail=action.result,
        )
        return action

    action.status = "executed"
    action.result = f"Deployment freeze enforced on {svc}"
    if on_budget:
        action.description = body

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

    try:
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=title,
            body=body,
            event_type="agent_action",
            severity="high",
            link="/agents/error-budget-agent",
        )
    except Exception as e:
        logger.warning("Failed to send deployment freeze notification: %s", e)

    return action


@gate_only
async def execute_lift_freeze(
    agent_id: str,
    action: AgentAction,
    *,
    reads_notice: bool = False,
    names_its_freeze: bool = False,
    already_lifted: DeployFreeze | None = None,
) -> AgentAction:
    """Lift a deployment freeze on a service. None on, as when a request that kept no freeze (saved before
    requests kept the one they were asked about) is approved with none on: the run did nothing, and its row and
    result say so ("checkout wasn't frozen": lift_found_nothing), with no word that a freeze was lifted. One
    that kept its freeze, and the agent's own lift, which names the freeze it decided to lift, lift nothing once
    that one ended, and say why before they come here (ErrorBudgetAgent._lift_only). ``reads_notice``: the
    agent's own lift, decided as the question it asks ("Lift the deployment freeze on checkout?"), has its
    notice's body as its row's description once it lifts, as its own freeze has once recorded, and the
    budget it was decided on, its notice's first sentence, when it lifts nothing. An override, and a lift
    a person approved, keep their words. Its row names the SLO its params name, lifted or not: the agent's
    own lift its freeze's (_lift), and an approved request's run the one its ask named, which the request
    gave it (platform/approval.py). ``names_its_freeze``: an override's run or the run of a lift the agent
    asked a person about, whose request kept no SLO (saved before requests kept their ask's, run at once, or
    whose ask's read of the freeze's row failed), names the SLO the freeze it lifted named, read once it lifts
    (lifted_freeze_slo), in its params from then on, so the person's approval names it too; one of a freeze
    that named none names none, and so does one whose SLO can't be read once it's lifted, which is still
    done. ``already_lifted``: the freeze the run lifted itself, the one its request was asked about, lifted
    only while it was on (ErrorBudgetAgent._lift_only): recorded here as any lift is."""
    svc = str(action.params.get("service", ""))
    lifted = already_lifted or await storage.lift_deploy_freeze(svc, lifted_by=agent_id)
    if lifted is None:
        return await lift_found_nothing(agent_id, action, NOT_FROZEN.format(service=svc), reads_notice=reads_notice)
    action.executed_at = datetime.now(timezone.utc)
    freeze_start = lifted.started_at.isoformat()
    froze_on = await lifted_freeze_slo(lifted) if names_its_freeze and not action.params.get("slo_id") else None
    if froze_on:
        action.params = {**action.params, "slo_id": froze_on}

    action.status = "executed"
    action.result = f"Deployment freeze lifted on {svc}"
    title, body = lift_notice(action.params)
    if reads_notice:
        action.description = body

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
            subject=title,
            body=body,
            event_type="agent_action",
            severity="info",
            link="/agents/error-budget-agent",
        )
    except Exception as e:
        logger.warning("Failed to send freeze lifted notification: %s", e)

    return action


def nothing_lifted(action: AgentAction, why: str, *, reads_notice: bool = False) -> RefusedBeforePolicy:
    """The row and result of a lift that found no freeze to lift (lift_found_nothing): failed, saying ``why``, with
    ``freeze_active`` false. As data, so the gate can write it for a check before policy (gate_action)."""
    return RefusedBeforePolicy(
        status="failed",
        result=why,
        description=(lift_budget(action.params) if reads_notice else None) or action.description,
        output_data={"service": str(action.params.get("service", "")), "freeze_active": False, "result": why},
        action_type=action.action_type,
        outcome_detail=why,
    )


@gate_only
async def lift_found_nothing(
    agent_id: str, action: AgentAction, why: str, *, reads_notice: bool = False,
) -> AgentAction:
    """A lift that found no freeze to lift: failed, and its row and result say ``why`` ("checkout wasn't frozen"),
    with ``freeze_active`` false and no word that a freeze was lifted; nothing is published or sent. A run of
    execute_lift_freeze with none on writes it, and so does a person's override refused before policy with no
    freeze on (ErrorBudgetAgent._override_asks_about), so the two read alike, and the agent's own lift whose freeze
    ended or was replaced ("Nothing lifted: the freeze on checkout had already ended.":
    ErrorBudgetAgent._execute_lift_freeze), as does an approved override, lift through a tool or ask of the agent's
    whose freeze did (_execute_override_freeze, _execute_tool_lift, _execute_asked_lift). There ``freeze_active``
    false describes the freeze the row is about, the one decided on or asked about, which isn't on, not the
    service, which a newer freeze may hold.
    ``reads_notice``: the agent's own lift reads the budget it was decided on, as execute_lift_freeze says."""
    row = nothing_lifted(action, why, reads_notice=reads_notice)
    action.executed_at = datetime.now(timezone.utc)
    action.status, action.result = row.status, row.result
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=row.description,
        input_data=action.params,
        output_data=row.output_data,
        status=row.status,
        outcome_detail=row.outcome_detail,
    )
    return action


@gate_only
async def execute_budget_warning(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Issue a budget warning: its audit row, its event and its notice. A high or critical one goes to the bell and
    every channel the tenant has on (``notification_service.send_alert``) that hasn't had one within a day about this
    zone or a worse one (``WarningDelivery``), one about a deploy to every one of them; a medium or low one to the
    bell alone.

    One decided again because somebody missed it (``finishes``, see ``warning_delivery``) goes to whoever is still
    owed it and is the same warning: no second row or event."""
    svc = str(action.params.get("service", ""))
    if action.finishes:
        return await _send_warning_again(memory, svc, action)
    zone = str(action.params.get("zone", "yellow"))
    severity = str(action.params.get("severity", "medium"))

    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Budget warning issued for {svc} — {zone} zone, "
        f"severity {severity}"
    )

    frozen = False
    try:
        # Frozen, the agent's page says to hold deploys, whatever the zone.
        frozen = await storage.get_active_deploy_freeze(svc) is not None
        notice: tuple[str, str] | None = warning_notice(action.params, frozen=frozen)
    except Exception as e:
        logger.warning("Failed to read whether %s is frozen for its budget warning: %s", svc, e)
        notice = None
    # Its row says what its notice says, unless it's about a deploy, whose row names the deploy.
    if notice is not None and "deploy_correlation" not in action.params:
        action.description = notice[1]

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

    if notice is None:
        return action
    title, body = notice
    alert = Alert(subject=title, body=body, severity=inbox_severity(severity), link="/agents/error-budget-agent")
    try:
        if goes_to_channels(alert.severity):
            delivery = WarningDelivery(memory, KeptWarning(
                service=svc, zone=zone, raised_at=action.executed_at, alert=alert,
                about_deploy="deploy_correlation" in action.params, frozen=frozen, decided_at=action.created_at,
            ), await channels_now())
            await delivery.keep()
            await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert")
        else:
            await replaced_in_the_bell(memory, svc)
            await notification_service.send(
                channel_type="in_app",
                recipient="ops-team",
                subject=alert.subject,
                body=alert.body,
                event_type="slo_alert",
                severity=alert.severity,
                link=alert.link,
            )
    except Exception as e:
        logger.warning("Failed to send budget warning notification: %s", type(e).__name__)

    return action


async def _send_warning_again(memory: AgentMemory, service: str, action: AgentAction) -> AgentAction:
    """The service's last warning, for whoever missed it. One replaced since this was decided isn't sent, nor one
    the service's freeze has ended (``over_once_frozen_is``)."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = "Sent the budget warning again to whoever missed it"
    warning = kept_warning(memory, service)
    if warning is None or warning.raised_at != action.finishes.get(service):
        return action
    try:
        frozen = await storage.get_active_deploy_freeze(service) is not None
        kept = kept_warning(memory, service)
        if kept is None or kept.raised_at != warning.raised_at:  # replaced while the freeze was read
            return action
        if warning.over_once_frozen_is(frozen):
            await forget_warning(memory, service)
            action.result = "Didn't send the budget warning again: the service's freeze has changed since"
            return action
        delivery = WarningDelivery(memory, warning, await channels_now())
        await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert")
    except Exception as e:
        logger.warning("Failed to send the budget warning on %s again: %s", service, type(e).__name__)
    return action


@gate_only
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


@gate_only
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
