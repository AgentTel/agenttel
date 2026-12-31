"""Error Budget Agent — enforces error budgets, manages deployment policies, and
provides data for reliability-vs-velocity tradeoff conversations."""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from functools import partial
from typing import NamedTuple

from ulid import ULID

from agenttel_server.agents.base import WOULD_HAVE_PREFIX, BaseAgent
from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget.actions import lift_deploy_freeze as lift_through_the_gate
from agenttel_server.agents.error_budget.attribution import (
    attribute_burn_to_operations,
    correlate_burn_with_deploys,
    correlate_burn_with_incidents,
)
from agenttel_server.agents.error_budget.forecasting import (
    compute_recovery_scenario,
    detect_burn_trend,
    forecast_exhaustion,
    service_forecast,
)
from agenttel_server.agents.error_budget.handlers import (
    execute_budget_report,
    execute_budget_warning,
    execute_freeze,
    execute_lift_freeze,
    execute_reallocation,
    freeze_budget,
    hold_reason,
    lift_budget,
    lift_found_nothing,
    nothing_lifted,
    reasoning_opening,
    warning_notice,
)
from agenttel_server.agents.error_budget.learning import (
    summarize_error_budget_learning,
    track_budget_event,
)
from agenttel_server.agents.error_budget.policy import get_deployment_policy, zone_recommendation
from agenttel_server.agents.error_budget.prompts import BUDGET_ANALYSIS_PROMPT, ERROR_BUDGET_SYSTEM
from agenttel_server.agents.error_budget.service_budgets import (
    LIFT_REQUEST_TYPES,
    SetChange,
    ask_stands,
    asks_about,
    burn_histories,
    counted_sets,
    freeze_slo,
    held_freezes,
    latest_lift_ask,
    liftable_freezes,
    nothing_to_lift,
    recorded_sets,
    set_change,
    summarize,
)
from agenttel_server.agents.error_budget.warning_delivery import kept_services, warnings_owed
from agenttel_server.agents.llm_helpers import parse_and_validate
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.reactive import ReactiveEventHandler
from agenttel_server.agents.report_cadence import mark_reported, report_due
from agenttel_server.agents.schemas import ErrorBudgetReasonResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import get_provider_for_scope, log_llm_fallback
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus, AskedAbout
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.deployment import DeployFreeze
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import OperationKey, SliSet
from agenttel_server.platform.actions import (
    RefusedBeforePolicy,
    gate_action,
    has_action_handler,
    run_action,
)
from agenttel_server.platform.approval import (
    FREEZE_CLOSED_BUDGET_RECOVERED,
    LIFT_CLOSED_BUDGET_LOW,
    LIFT_CLOSED_FREEZE_ENDED,
    close_freeze_requests,
    close_lift_requests,
    read_ask,
)
from agenttel_server.platform.context import get_tenant_id, in_dry_run
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.llm.killswitch import LLMDisabledError
from agenttel_server.platform.notifications import IN_APP, notification_service
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import CURRENT, sli_window
from agenttel_server.platform.slo.windows import (
    burn_or_none,
    burn_words,
    coverage_span,
    measured_over,
    measured_over_field,
    measured_over_inside,
)
from agenttel_server.platform.slo.zones import (
    DEFAULT_LINES,
    OVERRIDE_PREFIX,
    ZoneLines,
    override_key,
    zone_lines,
)
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.series import to_utc

logger = logging.getLogger(__name__)

# What the deploy check says with no budget to go on: never a made-up full one.
NO_ZONE_REASON = "No budget can set a zone yet: too few bad requests or under 24 h of history"
NEEDS_OPERATION_REASON = "This SLO covers a whole service, so it sets no budget. Create one on an operation."

# A saved budget older than this is measured again before it drives a zone or freeze.
BUDGET_MAX_AGE = timedelta(minutes=5)

# The budgets are measured again every cycle (30 s by default), so their figures change a little each
# time. The LLM's answers are kept by what it was told the budgets decide: the services shown it and, for
# each, its zone, whether it is frozen, and whether a freeze needs asking for or can be lifted. It is asked
# only when no answer is kept for what they decide now, that answer is an hour old, or a budget moved by a
# point or more since it; a freeze starting or ending anywhere drops every answer kept. So a budget that a
# re-measure puts on either side of a zone's line in turn asks once an hour for each side, not each cycle.
# The answer kept stands, opening with each service's budget as it is now; with none to keep (the call
# failed, or its reply couldn't be read), the rules' answer. A cycle that may not ask (no key, switched
# off, record-only, its token budget spent) keeps no answer either.
ASK_LLM_AGAIN_AFTER = timedelta(hours=1)
ASK_LLM_ON_BUDGET_MOVE = 0.01  # of the budget: one percentage point

# A lift that rests on a change in what the service's SLOs count goes to a person: its title, and why,
# when they now count only what it serves, or every span again. {left} to one decimal, as the lift's
# notice has it, and {measured} the span that budget covers when it's less than its SLO's window, as the
# notice has it too (handlers.budget_measured). The SLOs that changed are named by what they're on,
# unless every SLO of the service now counts only what it serves. Once a sentence names an operation, it
# ends with the service's name, not "it".
# The agent's own lift is decided with the same question; lifted, its row reads its notice, and only recorded,
# refused by its policy, or run once the freeze had ended, the budget it was decided on (lift_budget).
LIFT_ASK_TITLE = "Lift the deployment freeze on {service}?"
# The agent asks before it records a freeze (the default policy), as it does before such a lift: its card in
# Decisions and the bell read the question. Recorded, the freeze's row reads its notice instead, and only
# recorded, refused by its policy, or run on a service already frozen, the budget it was decided on
# (freeze_budget).
FREEZE_ASK_TITLE = "Record a deployment freeze on {service}?"
LIFT_ASK_SERVED = (
    "Its budget reads {left}% left{measured}, but since the freeze its SLOs count only the requests {service} serves, "
    "so the {left}% may leave out the failures that froze it."
)
LIFT_ASK_SERVED_SOME = (
    "Its budget reads {left}% left{measured}, but since the freeze its SLOs for {subjects} count only the requests it "
    "serves, so the {left}% may leave out the failures that froze {service}."
)
# {lookback}: "90 days", "1 day". An SLO on the whole service: the service hasn't served.
LIFT_ASK_EVERY_SPAN_SERVICE = (
    "Its budget reads {left}% left{measured}, but {service} hasn't served a request in {lookback}, so its SLOs "
    "count every span again, and its successful calls may hide the failures that froze it."
)
LIFT_ASK_EVERY_SPAN = (
    "Its budget reads {left}% left{measured}, but {operation} hasn't served a request in {lookback}, so its SLOs "
    "count every span again, and its successful calls may hide the failures that froze {service}."
)
# {operations}: up to three names, then "and 2 more" (_up_to_three).
LIFT_ASK_EVERY_SPAN_SEVERAL = (
    "Its budget reads {left}% left{measured}, but {operations} haven't served a request in {lookback}, so their SLOs "
    "count every span again, and their successful calls may hide the failures that froze {service}."
)
# An SLO that set the zone when it froze reads no data now: its operation stopped serving.
LIFT_ASK_STOPPED = (
    "Its budget reads {left}% left{measured}, but {operation} served no requests in its SLO's window, so the failures "
    "that froze {service} aren't counted any more."
)
# {operations}: up to three names, then "and 2 more" (_up_to_three).
LIFT_ASK_STOPPED_SEVERAL = (
    "Its budget reads {left}% left{measured}, but {operations} served no requests in their SLOs' windows, so the "
    "failures that froze {service} aren't counted any more."
)
# An SLO on the whole service.
LIFT_ASK_STOPPED_SERVICE = (
    "Its budget reads {left}% left{measured}, but {service} served no requests in its SLO's window, so the failures "
    "that froze it aren't counted any more."
)
WHOLE_SERVICE = "the whole service"
# An ask approved: the lift's own row says who approved it, the name the decision's "Approved by" row has.
LIFT_ASK_APPROVED = "Lifted the deployment freeze on {service}: approved by {approver}."
# Approved, and nothing lifted: the freeze it asked about ended or was replaced while it waited (its own ask,
# a person's override or a lift a person asked for through a tool), or, for its own ask, the budget, read
# again then, is back under the line the agent lifts over ({line}: "15%", the agent's lift threshold, or the
# service's own red line where that's higher).
LIFT_ASK_FREEZE_ENDED = "Nothing lifted: the freeze on {service} had already ended."
LIFT_ASK_BUDGET_LOW = "Nothing lifted: {service}'s budget fell back to {line} or less."


def _and(items: list[str]) -> str:
    """"a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _up_to_three(items: list[str]) -> str:
    """``_and`` of up to three; four or more name three and count the rest: "a, b, c and 2 more"."""
    return _and(items) if len(items) <= 3 else f"{', '.join(items[:3])} and {len(items) - 3} more"


def _days(n: int) -> str:
    """"1 day", "90 days"."""
    return f"{n} day" if n == 1 else f"{n} days"


def _span_of(source: Mapping[str, object]) -> str | None:
    """How much of its SLO's window the budget of a service's summary, assessment or zone covers
    (``budget_span``: "1.1 of 30 days"), when it's less; else None."""
    span = source.get("budget_span")
    return span if isinstance(span, str) and span else None


def _span(source: Mapping[str, object]) -> dict[str, object]:
    """That span, for a decision's params (``budget_span``, handlers.budget_measured): only when there is one."""
    span = _span_of(source)
    return {"budget_span": span} if span else {}


def _percent(fraction: float) -> str:
    """A threshold as the agent's page shows it: to a whole percent, a half rounding up as Math.round does
    there. 0.15 reads "15%", 0.125 "13%"."""
    return f"{Decimal(fraction * 100).to_integral_value(rounding=ROUND_HALF_UP)}%"


def _asked_freeze(request: ApprovalRequest) -> str | None:
    """The freeze a request to lift one was asked about: the one the agent's own ask names in its params, else the
    one a person's request kept as it was asked (ask_freeze_id). None for any other request, and for one that kept
    none, which is one saved before requests kept theirs: a person's ask with no freeze on, or whose read of the
    freeze failed, makes no request (nothing_to_lift)."""
    if request.action_type not in LIFT_REQUEST_TYPES:
        return None
    named = request.params.get("freeze_id")
    return named if isinstance(named, str) and named else request.ask_freeze_id


class _AskedOn(NamedTuple):
    """What the budgets decided for a service when the LLM was asked about it, and when."""

    zone: str
    frozen: bool
    needs_freeze: bool
    can_lift_freeze: bool
    budget_remaining: float
    at: datetime

    def asks_again(self, now: _AskedOn) -> bool:
        """Whether ``now`` changes what the LLM was asked about, or it was asked an hour or more ago."""
        return (
            now.at - self.at >= ASK_LLM_AGAIN_AFTER
            or (now.zone, now.frozen, now.needs_freeze, now.can_lift_freeze)
            != (self.zone, self.frozen, self.needs_freeze, self.can_lift_freeze)
            or round(abs(now.budget_remaining - self.budget_remaining), 6) >= ASK_LLM_ON_BUDGET_MOVE
        )


def _decided(services: Mapping[str, _AskedOn]) -> frozenset[tuple[str, str, bool, bool, bool]]:
    """What the budgets decided for each service the LLM is shown, without its figures: what answers are kept by."""
    return frozenset((s, on.zone, on.frozen, on.needs_freeze, on.can_lift_freeze) for s, on in services.items())


class _Asked(NamedTuple):
    """An answer from the LLM (None: it failed, or couldn't be read), what the budgets decided for each
    service it was asked about, and the opening each service's reasoning was given."""

    services: dict[str, _AskedOn]
    answer: ErrorBudgetReasonResponse | None
    openings: dict[str, str]

    def kept_answer(self, openings: Mapping[str, str]) -> ErrorBudgetReasonResponse | None:
        """The answer, each reasoning opening with its service's budget as it is now (``openings``) where it
        opened with the one it was given."""
        if self.answer is None:
            return None
        assessments = []
        for a in self.answer.service_assessments:
            given, now = self.openings.get(a.service), openings.get(a.service)
            if given and now and given != now and a.reasoning.startswith(given):
                a = a.model_copy(update={"reasoning": now + a.reasoning[len(given):]})
            assessments.append(a)
        return self.answer.model_copy(update={"service_assessments": assessments})


class _Answers(NamedTuple):
    """A tenant's answers from the LLM, by what the budgets decided when each was asked for (_decided), all
    under the freezes that were on then (``freezes``)."""

    freezes: frozenset[str]
    by_decided: dict[frozenset[tuple[str, str, bool, bool, bool]], _Asked]


def _json_safe(forecast: dict[str, object]) -> dict[str, object]:
    """A forecast that goes into an action's params and the agent's memory: "never" as None,
    since JSON has no infinity and Postgres refuses the row (and with it the whole cycle)."""
    return {k: None if isinstance(v, float) and math.isinf(v) else v for k, v in forecast.items()}


def _incident_from_event(entry: dict) -> dict:
    """An ``event_incidents`` entry as an incident: the event's data, timed by the event.

    An incident event's data can hold only the service and severity, so the
    event's own time is when the incident started (unless the data says otherwise).
    """
    data = entry.get("data")
    if not isinstance(data, dict):
        return entry
    return {"timestamp": entry.get("timestamp"), **data}


def _deploy_key(correlation: Mapping[str, object]) -> tuple[str, str]:
    return str(correlation.get("deploy_version", "")), str(correlation.get("deployed_at", ""))


def _named_by_its_slo(
    found: list[dict[str, object]], deploys: list[dict[str, object]], histories: Mapping[str, object],
) -> list[dict[str, object]]:
    """The service's deploy correlations, each one the service's burn says a deploy likely caused naming the SLO
    whose burn it moved: the deploy is correlated again with each of the service's SLOs alone (``histories``, its
    SLOs' own burn, by SLO id). Of those it's also the likely cause for, the one burning fastest after the deploy
    (a tie: the larger rise, then the id) is named, with its own burn before and after, change and confidence. When
    no single SLO passes, it names none and keeps the service's numbers. The others are as they were."""
    if not any(c.get("is_likely_cause") for c in found):
        return found
    by_slo = {
        slo_id: {_deploy_key(c): c for c in correlate_burn_with_deploys(history, deploys)}
        for slo_id, history in histories.items()
        if isinstance(history, list) and history
    }
    named: list[dict[str, object]] = []
    for correlation in found:
        passing = [
            (str(slo_id), own) for slo_id, owns in by_slo.items()
            if (own := owns.get(_deploy_key(correlation))) is not None and own.get("is_likely_cause")
        ] if correlation.get("is_likely_cause") else []
        if not passing:
            named.append(correlation)
            continue
        slo_id, own = min(passing, key=lambda p: (
            -float(p[1].get("burn_rate_after", 0) or 0), -float(p[1].get("burn_rate_change", 0) or 0), p[0],  # type: ignore[arg-type]
        ))
        named.append({
            **correlation, "slo_id": slo_id,
            **{key: own[key] for key in ("burn_rate_before", "burn_rate_after", "burn_rate_change", "correlation_confidence")},
        })
    return named


def _budgets_decide(heuristic: Mapping[str, object], answer: ErrorBudgetReasonResponse) -> dict[str, object]:
    """Budgets decide, and an LLM writes words. Every assessment is the budgets' own: its zone, figures,
    freeze and lift, for every service, whatever the answer left out. It takes an answer's words for a
    service only where they don't argue against that decision, so a request never carries an argument
    against itself."""
    said = {a.service: a for a in answer.service_assessments}
    assessments = []
    for assessment in heuristic["service_assessments"]:  # type: ignore[attr-defined]
        words = said.get(str(assessment["service"]))
        agrees = words is not None and all(
            stated is None or stated == assessment[key]
            for key, stated in (("needs_freeze", words.needs_freeze), ("can_lift_freeze", words.can_lift_freeze))
        )
        assessments.append({**assessment, **({
            "deployment_recommendation": words.deployment_recommendation or assessment["deployment_recommendation"],
            "reasoning": words.reasoning or assessment["reasoning"],
            # Whose words its reasoning is, for the cards made from it (models/explanation.py)
            "worded_by": (WordedBy.MODEL if words.reasoning else WordedBy.RULES).value,
        } if agrees else {})})
    return {**answer.model_dump(), "service_assessments": assessments, "overall_summary": answer.overall_summary or heuristic["overall_summary"]}


async def _operations_counted(keys: list[OperationKey]) -> list[dict[str, object]]:
    """Each operation's requests and bad requests over the last hour, by the SLI's rule (``bad`` is
    what attribution weighs), with its error rate and throughput from them. Nothing when the store
    can't answer: no attribution this run, rather than one from figures the budgets don't count."""
    if not keys:
        return []
    now = datetime.now(timezone.utc)
    try:
        counted = await sli_window(get_tenant_id(), keys, now - CURRENT, now, now=now)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        logger.warning("Telemetry store can't answer: no burn attribution this run")
        return []
    return [
        {
            "service": key.service_name,
            "operation": key.operation_name,
            "error_rate": bucket.errors / bucket.total if bucket.total > 0 else 0.0,
            "throughput_rpm": bucket.total / 60,
            "bad": bucket.errors,
        }
        for key, bucket in counted.items()
    ]


class ErrorBudgetAgent(BaseAgent, ReactiveEventHandler):
    """Enforces error budgets across teams, manages deployment policies when
    budget is low, and provides data for reliability-vs-velocity tradeoffs."""

    display_order = 40
    audits_own_actions = True  # act() and every execute path log
    # Under record-only no freeze is recorded or lifted, so these would be decided again
    # every run: their "would have" is written once per episode instead (BaseAgent). An
    # episode ends when the service stops needing the freeze, or the lift.
    record_only_repeats = {
        "enforce_deployment_freeze": ("service",),
        "lift_deployment_freeze": ("service",),
        "lift_deploy_freeze": ("service",),  # a lift that goes to a person, on a change in what SLOs count
        "close_freeze_request": ("service", "approval_id"),
        "close_lift_request": ("service", "approval_id"),
    }
    # What each action can't run without (BaseAgent.action_needs)
    action_needs = {
        "enforce_deployment_freeze": ("service",),
        "enforce_deploy_freeze": ("service",),  # a request saved before the tool raised enforce_deployment_freeze
        "lift_deployment_freeze": ("service",),
        "lift_deploy_freeze": ("service",),  # its own ask names the freeze too; one without is the tool's lift
        "override_deployment_freeze": ("service",),
        "budget_warning": ("service",),
        "recommend_budget_reallocation": ("from_service", "to_service"),
        "generate_budget_report": ("summary",),
        "close_freeze_request": ("service", "closed_reason"),
        "close_lift_request": ("approval_id", "closed_reason"),
    }

    def __init__(self, runtime=None) -> None:
        super().__init__(
            agent_id="error-budget-agent",
            name="Error Budget Agent",
            description=(
                "Enforces error budgets across services, manages deployment "
                "freeze policies, and provides reliability-vs-velocity insights"
            ),
            runtime=runtime,
        )
        self.memory = AgentMemory("error-budget-agent")
        # By tenant: the LLM's answers, by what reason() asked it about (_answer_kept). In this process
        # only: after a restart the first cycle asks again.
        self._asked_llm_by_tenant: dict[str, _Answers] = {}
        coordinator.register_handler(self.id, self.handle_message)

        # Initialize reactive event handling
        ReactiveEventHandler.__init_reactive__(self)
        self._register_reactive_action(
            EventType.INCIDENT_CREATED, self._reactive_recalculate_budget
        )

        # Wrap REACTIVE subscription; others stay unwrapped (PASSIVE)
        coordinator.subscribe(
            self.id, EventType.INCIDENT_CREATED,
            self._wrap_subscription_reactive(EventType.INCIDENT_CREATED, self._on_incident_created),
        )
        coordinator.subscribe(self.id, EventType.SLO_PROPOSED, self._on_slo_proposed)
        coordinator.subscribe(self.id, EventType.DEPLOY_DETECTED, self._on_deploy_detected)
        coordinator.subscribe(self.id, EventType.SLO_TARGET_CHANGED, self._on_slo_target_changed)

    def stop(self) -> None:
        """Unsubscribe from events and stop the agent."""
        self.cancel_reactive_tasks()
        try:
            coordinator.unsubscribe(self.id, EventType.DEPLOY_DETECTED)
            coordinator.unsubscribe(self.id, EventType.INCIDENT_CREATED)
            coordinator.unsubscribe(self.id, EventType.SLO_PROPOSED)
            coordinator.unsubscribe(self.id, EventType.SLO_TARGET_CHANGED)
        except Exception:
            pass
        super().stop()

    def register_capabilities(self) -> list:
        from agenttel_server.agents.error_budget.tools import create_tools
        return create_tools()

    def _param(self, key: str, default: float) -> float:
        """Read a tuning parameter from AgentConfig.params, falling back to *default*."""
        try:
            return float(self.config.params.get(key, default))
        except (ValueError, TypeError):
            return default

    # ------------------------------------------------------------------
    # observe: gather all SLOs + budgets, compute consumption rates
    # NOTE: This agent iterates SLOs (not services/operations), so the
    # shared gather_operation_metrics helper does not apply here.
    # ------------------------------------------------------------------

    async def observe(self) -> dict[str, object]:
        """Gather SLOs and their budgets, compute per-service budget stats."""
        await self._read_services_lines()
        all_slos = await storage.list_slos()
        if not all_slos:
            logger.debug("No SLOs found — skipping error budget observation")
            return {}

        budget_entries: list[dict[str, object]] = []
        by_service: dict[str, list[dict[str, object]]] = {}

        all_budgets = await self._current_budgets(all_slos)

        no_data: list[str] = []
        warming_up: list[str] = []
        for slo in all_slos:
            budget = all_budgets.get(slo.id)
            if budget is None:
                continue
            if not budget.has_data:
                no_data.append(slo.id)  # nothing served: no zone, no freeze
                continue
            if budget.warming_up:
                warming_up.append(slo.id)  # under 24 h of history: no zone, warning or freeze
                continue
            if not budget.drives_zones:
                continue  # too few bad requests behind it: no zone, warning or freeze
            entry: dict[str, object] = {
                "slo_id": slo.id,
                "slo_name": slo.name,
                "service": slo.service_name,
                "operation": slo.operation_name,
                "slo_type": slo.slo_type.value,
                "target": slo.target,
                "objective": slo.objective,
                "statement": slo.statement,
                "window_days": slo.window_days,
                "budget_remaining": budget.budget_remaining,
                "burn_rate": budget.burn_rate,
                "budget_minutes_remaining": budget.budget_minutes_remaining,
            }
            budget_entries.append(entry)
            by_service.setdefault(slo.service_name, []).append(entry)

        # Per-service budgets (the tightest SLO sets the zone)
        service_summaries: list[dict[str, object]] = []
        for svc_name, sb in summarize(all_slos, all_budgets).items():
            service_summaries.append({
                "service": svc_name,
                "slo_count": sb.slo_count,
                "avg_budget_remaining": sb.avg_budget_remaining,
                "min_budget_remaining": sb.min_budget_remaining,
                "avg_burn_rate": sb.avg_burn_rate,
                "max_burn_rate": sb.max_burn_rate,
                # The SLO that sets the zone: the forecast pairs its budget with its burn and window, and a
                # row that quotes its budget names it (decide).
                "tightest_slo_id": sb.tightest_slo_id,
                "tightest_burn_rate": sb.tightest_burn_rate,
                "tightest_window_days": sb.window_days,
                # How much of that window its budget covers, when it's less: its messages say so
                "budget_span": sb.budget_span,
                "forecast_slo_name": sb.forecast_slo_name,
                "forecast_remaining": sb.forecast_remaining,
                "forecast_burn_rate": sb.forecast_burn_rate,
                "forecast_hours": sb.forecast_hours,
                "forecast_window_days": sb.forecast_window_days,
                "forecast_firing": sb.forecast_firing,
                "forecast_served_none": sb.forecast_served_none,
                "zone": self._classify_zone(sb.min_budget_remaining, service=svc_name),
                "slos": by_service.get(svc_name, []),
            })

        # Each service's 5-minute burn and the hour's budget over the last day, from the
        # SLI series: the trend, deploy and incident correlation read it. Each SLO's own, from
        # the same read: a deploy's warning names the SLO whose burn moved.
        measured = [slo for slo in all_slos if slo.service_name in by_service]
        try:
            histories = await burn_histories(get_tenant_id(), measured, datetime.now(timezone.utc))
            burn_history, slo_burn_history = histories.services, histories.slos
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store can't answer: no burn history this run")
            burn_history, slo_burn_history = {}, {}

        # Services with an active freeze (deploy_freezes)
        await self._move_memory_freezes_to_table()
        frozen = await self._frozen_services()
        active_freezes = [str(s["service"]) for s in service_summaries if str(s["service"]) in frozen]

        # What attribution ranks: each operation's bad requests as its SLI counts them, over the hour its
        # SLOs' burn rates are of. The error rate of every span under a name would rank an operation whose
        # failures are calls out, which spend nothing of its budget, over one really failing.
        operation_metrics = await _operations_counted(sorted({
            OperationKey(str(be.get("service", "")), str(be.get("operation")))
            for be in budget_entries
            if be.get("operation")
        }, key=lambda key: (key.service_name, key.operation_name or "")))

        # Collect deploy events and incidents from memory for correlation
        deploy_events = self.memory.get("deploy_events", [])
        if not isinstance(deploy_events, list):
            deploy_events = []
        event_incidents = self.memory.get("event_incidents", [])
        if not isinstance(event_incidents, list):
            event_incidents = []

        return {
            "budgets": budget_entries,
            "no_data_slos": no_data,
            "warming_up_slos": warming_up,
            # Which set each SLO's SLI counts, by service: a freeze or request records it, and a lift or
            # a request closing on a change from it goes to a person.
            "sli_sets": counted_sets(all_slos, all_budgets),
            "service_summaries": service_summaries,
            "burn_history": burn_history,
            # Each SLO's own, by service then SLO id (burn_histories)
            "slo_burn_history": slo_burn_history,
            "active_freezes": active_freezes,
            "held_freezes": sorted(await held_freezes()),
            "operation_metrics": operation_metrics,
            "deploy_events": deploy_events,
            "event_incidents": event_incidents,
        }

    @staticmethod
    async def _current_budgets(slos: list[SloDefinition]) -> dict[str, SloBudget]:
        """The budgets the SLO agent saved on its last run. Any it hasn't measured, or measured too long
        ago (it may be stopped for this tenant), are measured here from the telemetry store the same way
        (platform/slo), and saved. Where the store can't answer, what was saved stands."""
        budgets = await storage.get_all_slo_budgets()
        fresh_after = datetime.now(timezone.utc) - BUDGET_MAX_AGE
        unmeasured = [
            slo for slo in slos
            if (b := budgets.get(slo.id)) is None
            or b.computed_at.replace(tzinfo=b.computed_at.tzinfo or timezone.utc) < fresh_after
        ]
        if unmeasured:
            try:
                statuses = await measure_slos(get_tenant_id(), unmeasured)
            except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
                logger.warning("Telemetry store can't answer: %d SLO budgets not measured", len(unmeasured))
                statuses = {}
            for slo_id, status in statuses.items():
                await storage.save_slo_budget(status.budget)
                budgets[slo_id] = status.budget
        return budgets

    async def _read_services_lines(self) -> None:
        """The services' own lines as saved, for this cycle: PUT .../thresholds may have saved them in
        another process (split roles), and an SLO's status reads the saved ones (zones.zone_book). If
        they can't be read, the ones this process last read stand, as the agent's settings do."""
        try:
            await self.memory.reload_prefix(OVERRIDE_PREFIX)
        except Exception:
            logger.warning("Could not read the services' own zone lines; using the last read", exc_info=True)

    def _zone_thresholds(self, service: object = None) -> ZoneLines:
        """The green, yellow and orange lines (platform/slo/zones.py), from a service's own lines in agent
        memory, else the agent's params. At or under the orange line a budget is red. An SLO's status reads
        the same lines, so it turns at_risk where the zone turns orange."""
        return zone_lines(self.config.params, self.memory.get(override_key(service)) if service else None)

    def _classify_zone(self, budget_remaining: float, service: object = None) -> str:
        """Map budget_remaining to a deployment zone.

        Checks per-service threshold overrides from agent memory before
        falling back to the agent's params.
        """
        return self._zone_thresholds(service).zone(budget_remaining)

    # ------------------------------------------------------------------
    # reason: LLM-powered budget health analysis with heuristic fallback
    # ------------------------------------------------------------------

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        """Analyze budget health across services, identify freeze/lift needs.

        Enriches the analysis with:
        - Per-service budget exhaustion forecasts
        - Burn rate trend detection (accelerating / stable / decelerating)
        - Operation-level burn attribution
        """
        summaries = observations.get("service_summaries", [])
        active_freezes = observations.get("active_freezes", [])
        budgets = observations.get("budgets", [])
        operation_metrics = observations.get("operation_metrics", [])
        burn_history = observations.get("burn_history", {})
        if not isinstance(burn_history, dict):
            burn_history = {}
        slo_burn_history = observations.get("slo_burn_history", {})
        if not isinstance(slo_burn_history, dict):
            slo_burn_history = {}

        if not isinstance(summaries, list) or not summaries:
            return {}

        # ----- Forecasting: per-service exhaustion + trend -----
        forecasts: dict[str, dict[str, object]] = {}
        trends: dict[str, dict[str, object]] = {}
        for summary in summaries:
            svc = str(summary["service"])
            forecasts[svc] = _json_safe(service_forecast(summary))

            # Retrieve burn rate history from memory
            history = burn_history.get(svc, [])
            if isinstance(history, list) and history:
                trends[svc] = detect_burn_trend(history)
            else:
                trends[svc] = detect_burn_trend([])

        # ----- Attribution: which operations are burning budget -----
        attributions: list[dict[str, object]] = []
        if isinstance(budgets, list) and isinstance(operation_metrics, list):
            attributions = attribute_burn_to_operations(budgets, operation_metrics)

        # ----- Deploy correlation: did a deploy cause the burn spike? -----
        # Whether it did is the service's answer. Where it did, the copies in named_correlations name the SLO
        # whose burn it moved (_named_by_its_slo): the warnings and the insights read those; the LLM is shown
        # the service's alone, as before.
        deploy_events = observations.get("deploy_events", [])
        deploy_correlations: list[dict[str, object]] = []
        named_correlations: list[dict[str, object]] = []
        if isinstance(deploy_events, list) and deploy_events:
            for summary in summaries:
                svc = str(summary["service"])
                history = burn_history.get(svc, [])
                if isinstance(history, list) and history:
                    svc_deploys = [
                        d for d in deploy_events
                        if isinstance(d, dict) and str(d.get("service", "")) == svc
                    ]
                    if svc_deploys:
                        found = correlate_burn_with_deploys(history, svc_deploys)
                        deploy_correlations.extend(found)
                        own = slo_burn_history.get(svc)
                        named_correlations.extend(
                            _named_by_its_slo(found, svc_deploys, own if isinstance(own, dict) else {})
                        )

        # ----- Incident correlation: is an incident driving budget burn? -----
        event_incidents = observations.get("event_incidents", [])
        incident_correlations: list[dict[str, object]] = []
        if isinstance(event_incidents, list) and event_incidents:
            incidents = [_incident_from_event(inc) for inc in event_incidents if isinstance(inc, dict)]
            for summary in summaries:
                svc = str(summary["service"])
                history = burn_history.get(svc, [])
                if isinstance(history, list) and history:
                    svc_incidents = [inc for inc in incidents if str(inc.get("service", "")) == svc]
                    if svc_incidents:
                        # Determine window_days for this service from budgets
                        svc_window_days = 30
                        for b in budgets:
                            if isinstance(b, dict) and str(b.get("service", "")) == svc:
                                svc_window_days = int(b.get("window_days", 30))
                                break
                        incident_correlations.extend(
                            correlate_burn_with_incidents(history, svc_incidents, window_days=svc_window_days)
                        )

        # Smart filtering: only send non-green services to LLM.
        # Green services are summarized as a single count to save tokens.
        non_green = [s for s in summaries if s.get("zone") != "green"]
        green_count = len(summaries) - len(non_green)
        non_green_names = {str(s["service"]) for s in non_green}

        filtered_summaries = non_green if non_green else summaries[:1]  # always send at least 1
        filtered_deploy_corr = [
            c for c in deploy_correlations
            if isinstance(c, dict) and str(c.get("service", "")) in non_green_names
        ] if non_green_names else deploy_correlations
        filtered_incident_corr = [
            c for c in incident_correlations
            if isinstance(c, dict) and str(c.get("service", "")) in non_green_names
        ] if non_green_names else incident_correlations

        # Build enriched data payload for LLM
        enriched_data: dict[str, object] = {
            "service_summaries": filtered_summaries,
            "active_freezes": active_freezes,
            "forecasts": {k: v for k, v in forecasts.items() if k in non_green_names} if non_green_names else forecasts,
            "trends": {k: v for k, v in trends.items() if k in non_green_names} if non_green_names else trends,
            "attributions": attributions,
            "deploy_correlations": filtered_deploy_corr,
            "incident_correlations": filtered_incident_corr,
        }
        if green_count > 0:
            # Without the zone's colour, which its overall summary, the budget report's line, could copy.
            enriched_data["stable_services_summary"] = f"{green_count} services with budget to spare (healthy, no action needed)"

        learning_ctx = summarize_error_budget_learning(self.memory)
        if learning_ctx:
            enriched_data["learning_context"] = learning_ctx

        # Tiered reasoning: run heuristics first, only call LLM for complex situations
        # A freeze held for a person isn't the agent's to lift (held_freezes), and an LLM is told so.
        held = observations.get("held_freezes", [])
        heuristic_result = self._heuristic_analysis(summaries, active_freezes, held=held if isinstance(held, list) else [])
        shown = {str(s["service"]) for s in filtered_summaries}
        frozen = set(active_freezes) if isinstance(active_freezes, list) else set()
        # With what its reasoning opens, word for word: the budget left and deploy advice as its notices give
        # them, for the LLM to copy rather than work out or round. A service in green whose burn a deploy looks
        # like the cause of is warned about it (_deploy_warnings), so its opening gives no advice, as that warning's
        # doesn't.
        warned = {
            str(c.get("deploy_service", "")) for c in deploy_correlations if isinstance(c, dict) and c.get("is_likely_cause")
        }
        openings = {
            str(a["service"]): reasoning_opening(
                str(a["service"]), float(a["min_budget_remaining"]), str(a["zone"]),
                frozen=a["service"] in frozen, lifts=bool(a["can_lift_freeze"]), span=_span_of(a),
                deploy_warning=a["service"] in warned,
            )
            for a in heuristic_result["service_assessments"] if a["service"] in shown
        }
        enriched_data["budget_decisions"] = {
            a["service"]: {
                "zone": a["zone"], "needs_freeze": a["needs_freeze"], "can_lift_freeze": a["can_lift_freeze"],
                "opening": openings[str(a["service"])],
            }
            for a in heuristic_result["service_assessments"] if a["service"] in shown
        }

        # LLM gate: only call LLM when there are non-green services, zone transitions,
        # or forecasts showing <48h exhaustion
        has_fast_burn = any(
            isinstance(f, dict) and f.get("hours_until_exhaustion") is not None and float(f["hours_until_exhaustion"]) < 48
            for f in forecasts.values()
        )
        needs_llm = bool(non_green) or has_fast_burn or bool(deploy_correlations) or bool(incident_correlations)
        # ...and then only when it has no answer kept for what the budgets decide for the services it's shown.
        now = datetime.now(timezone.utc)
        freezes = frozenset(frozen)
        asking = {
            str(a["service"]): _AskedOn(
                zone=str(a["zone"]), frozen=a["service"] in frozen, needs_freeze=bool(a["needs_freeze"]),
                can_lift_freeze=bool(a["can_lift_freeze"]), budget_remaining=float(a["min_budget_remaining"]), at=now,
            )
            for a in heuristic_result["service_assessments"] if a["service"] in shown
        }

        analysis = heuristic_result
        if needs_llm:
            # What stops a call (no key, switched off, record-only, its token budget) stops the last answer too:
            # the rules answer, as they would with none kept.
            try:
                llm = get_provider_for_scope("background")
            except Exception as e:
                log_llm_fallback(logger, "LLM analysis failed, falling back to heuristics", e)
            else:
                kept = self._answer_kept(asking, freezes)
                if kept is None:
                    try:
                        response = await llm.analyze(
                            system_prompt=ERROR_BUDGET_SYSTEM,
                            data=enriched_data,
                            question=BUDGET_ANALYSIS_PROMPT,
                        )
                    except LLMDisabledError as e:  # nothing was asked: the pause after failed calls
                        log_llm_fallback(logger, "LLM analysis failed, falling back to heuristics", e)
                    except Exception as e:  # asked, with no answer to use: not again until something changes
                        self._asked_llm(_Asked(asking, None, openings), freezes, now)
                        log_llm_fallback(logger, "LLM analysis failed, falling back to heuristics", e)
                    else:
                        validated = parse_and_validate(response.content, ErrorBudgetReasonResponse)
                        self._asked_llm(_Asked(asking, validated, openings), freezes, now)
                        if validated:
                            analysis = _budgets_decide(heuristic_result, validated)
                elif (answer := kept.kept_answer(openings)) is not None:
                    analysis = _budgets_decide(heuristic_result, answer)

        analysis["active_freezes"] = active_freezes
        analysis["sli_sets"] = observations.get("sli_sets", {})
        # Zones from the budgets themselves, never from the LLM: decide() publishes changes.
        analysis["service_zones"] = {
            str(s["service"]): {
                "zone": str(s.get("zone", "green")),
                "budget_remaining": float(s.get("min_budget_remaining", 1.0)),
                **_span(s),
            }
            for s in summaries
        }
        # The SLOs the report covers, for its cadence (a new SLO or a breach reports at once).
        budget_dicts = [b for b in budgets if isinstance(b, dict)] if isinstance(budgets, list) else []
        analysis["report_slos"] = {
            "measured": [str(b.get("slo_id", "")) for b in budget_dicts],
            "breached": [
                str(b.get("slo_id", "")) for b in budget_dicts
                if float(b.get("budget_remaining", 1.0) or 0.0) <= 0
            ],
        }
        analysis["forecasts"] = forecasts
        analysis["trends"] = trends
        analysis["attributions"] = attributions
        analysis["deploy_correlations"] = named_correlations
        analysis["incident_correlations"] = incident_correlations

        # Persist correlation results for API access
        if named_correlations:
            await self.memory.set("deploy_correlation_results", named_correlations)
        if incident_correlations:
            await self.memory.set("incident_correlation_results", incident_correlations)

        return analysis

    def _answer_kept(self, asking: Mapping[str, _AskedOn], freezes: frozenset[str]) -> _Asked | None:
        """The answer kept for what the budgets decide for the services reason() would show the LLM, if it
        still stands: under the same freezes, under an hour old, and with no budget a point or more from the one
        it was given. None: ask."""
        answers = self._asked_llm_by_tenant.get(get_tenant_id())
        if answers is None or answers.freezes != freezes:
            return None
        asked = answers.by_decided.get(_decided(asking))
        if asked is None or any(asked.services[service].asks_again(now) for service, now in asking.items()):
            return None
        return asked

    def _asked_llm(self, asked: _Asked, freezes: frozenset[str], now: datetime) -> None:
        """Keep what the LLM was just asked about, and its answer, for _answer_kept, beside the tenant's others
        from the last hour under the same freezes. A dry run leaves the next real run's alone."""
        if in_dry_run():
            return
        tenant = get_tenant_id()
        answers = self._asked_llm_by_tenant.get(tenant)
        kept = {} if answers is None or answers.freezes != freezes else {
            decided: earlier for decided, earlier in answers.by_decided.items()
            if all(now - on.at < ASK_LLM_AGAIN_AFTER for on in earlier.services.values())
        }
        kept[_decided(asked.services)] = asked
        self._asked_llm_by_tenant[tenant] = _Answers(freezes, kept)

    def _heuristic_analysis(
        self,
        summaries: list[dict[str, object]],
        active_freezes: list[str] | object,
        *,
        held: list[str] | None = None,
    ) -> dict[str, object]:
        """Fallback analysis when LLM is unavailable. ``held``: the active freezes a person holds (held_freezes),
        which the agent doesn't lift by itself, so their reasoning reads the budget down, as their warnings do."""
        if not isinstance(active_freezes, list):
            active_freezes = []

        assessments: list[dict[str, object]] = []
        red_services: list[str] = []
        green_services: list[str] = []

        for summary in summaries:
            svc = str(summary["service"])
            zone = str(summary.get("zone", "green"))
            min_remaining = float(summary.get("min_budget_remaining", 1.0))
            max_burn = burn_or_none(summary.get("max_burn_rate"))
            avg_remaining = float(summary.get("avg_budget_remaining", 1.0))

            needs_freeze = zone == "red" and svc not in active_freezes
            # Hysteresis: lift threshold is higher than freeze threshold to
            # prevent flip-flopping when budget hovers near the boundary.
            can_lift = (
                svc in active_freezes and svc not in (held or ()) and zone != "red"
                and min_remaining > self._freeze_lift_threshold()
            )

            # The graduated deployment policy, with forecast context: what runs out soonest, named
            fc = service_forecast(summary)
            forecast_summary = str(fc.get("summary", ""))
            recommendation = zone_recommendation(zone, fc)
            # The Why a person reads on a freeze or a lift opens as an LLM's does: the budget, the span it covers
            # when that's less than its window, and the zone's advice ("checkout's budget is down to 4.2% left
            # (measured over 1.1 of 30 days): hold deploys."), or, lifting, "is back to"
            opening = reasoning_opening(
                svc, min_remaining, zone, frozen=svc in active_freezes, lifts=can_lift, span=_span_of(summary),
            )

            assessments.append({
                "service": svc,
                "zone": zone,
                "avg_budget_remaining": avg_remaining,
                "min_budget_remaining": min_remaining,
                # The SLO with that least budget left, and its own burn
                "tightest_slo_id": summary.get("tightest_slo_id"),
                # How much of its window that budget covers, when it's less: every message quoting it says so
                **_span(summary),
                "tightest_burn_rate": burn_or_none(summary.get("tightest_burn_rate")),
                "avg_burn_rate": burn_or_none(summary.get("avg_burn_rate")),
                "max_burn_rate": max_burn,
                "needs_freeze": needs_freeze,
                "can_lift_freeze": can_lift,
                "deployment_recommendation": recommendation,
                "reasoning": f"{opening} Max burn rate: {burn_words(max_burn, 2)}. Forecast: {forecast_summary}",
            })

            if zone == "red":
                red_services.append(svc)
            elif zone == "green":
                green_services.append(svc)

        # Simple reallocation: suggest from green to red
        reallocations: list[dict[str, object]] = []
        for red_svc in red_services:
            for green_svc in green_services:
                reallocations.append({
                    "from_service": green_svc,
                    "to_service": red_svc,
                    "reasoning": (
                        f"{green_svc} has excess budget that could offset "
                        f"{red_svc}'s depleted budget through relaxed targets"
                    ),
                })
                break  # one suggestion per red service

        zone_counts = {"green": 0, "yellow": 0, "orange": 0, "red": 0}
        for a in assessments:
            zone_counts[str(a["zone"])] = zone_counts.get(str(a["zone"]), 0) + 1

        return {
            "service_assessments": assessments,
            "reallocation_recommendations": reallocations,
            "overall_summary": (
                f"Analyzed {len(assessments)} services: "
                f"{zone_counts['green']} green, {zone_counts['yellow']} yellow, "
                f"{zone_counts['orange']} orange, {zone_counts['red']} red."
            ),
        }

    # ------------------------------------------------------------------
    # decide: generate enforcement, warning, and reporting actions
    # ------------------------------------------------------------------

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        """Generate actions based on budget analysis.

        Uses graduated deployment policy from the policy module and enriches
        action descriptions with forecast data (e.g., "Budget exhausts in
        4.2 days at current rate").
        """
        assessments = analysis.get("service_assessments", [])
        reallocations = analysis.get("reallocation_recommendations", [])
        active_freezes = analysis.get("active_freezes", [])
        forecasts = analysis.get("forecasts", {})
        trends = analysis.get("trends", {})

        if not isinstance(assessments, list):
            assessments = []
        if not isinstance(reallocations, list):
            reallocations = []
        if not isinstance(active_freezes, list):
            active_freezes = []
        if not isinstance(forecasts, dict):
            forecasts = {}
        if not isinstance(trends, dict):
            trends = {}

        deploy_correlations = analysis.get("deploy_correlations", [])
        if not isinstance(deploy_correlations, list):
            deploy_correlations = []

        service_zones = analysis.get("service_zones", {})
        counted = analysis.get("sli_sets", {})
        if not isinstance(counted, dict):
            counted = {}
        closing: list[AgentAction] = []
        if isinstance(service_zones, dict):
            await self._publish_zone_changes(service_zones)
            closing = await self._freeze_requests_to_close(service_zones, counted)
        # An ask whose freeze ended closes whatever the budgets say.
        closing += await self._lift_requests_to_close(service_zones if isinstance(service_zones, dict) else {})

        if not assessments:
            only = [*closing, *await self._deploy_warnings(deploy_correlations, assessments, service_zones, active_freezes)]
            return [*only, *await self._warnings_to_send_again(service_zones, only)]

        actions: list[AgentAction] = closing
        # Read now, as an SLO can be removed while the run is on its way here, and once: a lift is about the freeze
        # this read found isn't held, never one a second read finds, as a person's that replaced it since.
        liftable = await liftable_freezes()

        for assessment in assessments:
            svc = str(assessment.get("service", ""))
            zone = str(assessment.get("zone", "green"))
            min_remaining = float(assessment.get("min_budget_remaining", 1.0))
            max_burn = burn_or_none(assessment.get("max_burn_rate"))
            recommendation = str(assessment.get("deployment_recommendation", ""))
            reasoning = str(assessment.get("reasoning", ""))
            # The model's words where it wrote the reasoning and they agree with the budgets (_budgets_decide)
            worded_by = WordedBy.MODEL if assessment.get("worded_by") == WordedBy.MODEL.value else WordedBy.RULES

            # Graduated policy for this zone
            policy = get_deployment_policy(zone)

            # The forecast rides in a freeze's or warning's params, and a critical one raises a warning's severity
            svc_forecast = forecasts.get(svc, {})
            is_critical_forecast = bool(svc_forecast.get("is_critical", False))

            # Trend context
            svc_trend = trends.get(svc, {})
            trend_direction = str(svc_trend.get("trend", "stable"))

            # The service's budget is its tightest SLO's: a freeze and a warning, whose rows quote that budget
            # ("Its budget is down to 16.6% left"), name that SLO, so the drill-down of another of the
            # service's SLOs leaves them out (it reads input_data.slo_id). A lift by itself names the SLO its
            # freeze named, so it's listed where the freeze is (_lift).
            tightest = assessment.get("tightest_slo_id")
            named: dict[str, object] = {"slo_id": tightest} if isinstance(tightest, str) and tightest else {}
            # The burn beside that budget is that SLO's too: a freeze quotes it ("burning at 3.1× over the
            # last hour") and a warning carries it, never another SLO's that burns faster. An assessment that
            # names no SLO keeps the service's fastest.
            burn = (
                burn_or_none(assessment.get("tightest_burn_rate"))
                if named and "tightest_burn_rate" in assessment else max_burn
            )

            # --- Deployment freeze enforcement (red zone, <10%) ---
            # Only on the budgets' own red, whatever an LLM said. Not while a freeze request is
            # waiting for approval or was just rejected.
            if (
                assessment.get("needs_freeze") and self._budgets_say_red(analysis, svc, zone)
                and svc not in active_freezes
                and not await self._freeze_already_requested(svc)
            ):
                freeze_key = f"freeze_count_{svc}"
                count = int(self.memory.get(freeze_key, 0) or 0) + 1
                await self.memory.set(freeze_key, count)

                if count >= int(self._param("freeze_sustained_cycles", 2)):
                    actions.append(AgentAction(
                        id=str(ULID()),
                        agent_id=self.id,
                        action_type="enforce_deployment_freeze",
                        # Its request's title in Decisions and the bell; recorded, its row reads its notice,
                        # and only recorded, refused by its policy, or run on a service already frozen, the
                        # budget it was decided on (freeze_budget)
                        description=FREEZE_ASK_TITLE.format(service=svc),
                        params={
                            "service": svc,
                            "zone": zone,
                            "budget_remaining": min_remaining,
                            **_span(assessment),
                            "burn_rate": burn,
                            "sustained_cycles": count,
                            "reasoning": reasoning,
                            "forecast": svc_forecast,
                            "trend": trend_direction,
                            "policy": policy,
                            # What each SLO's SLI counted: a lift or close on a change goes to a person
                            "sli_sets": recorded_sets(counted.get(svc, {})),
                            **named,
                        },
                        worded_by=worded_by,
                        tenant_id=get_tenant_id(),
                    ))
                    await self.memory.set(freeze_key, 0)
            else:
                await self.memory.set(f"freeze_count_{svc}", 0)
                # A freeze it would decide from here on is a new episode (record-only): once the budget
                # has really recovered, as a request closes. Hovering around the line isn't a new one.
                if not self._budgets_say_red(analysis, svc, zone) and min_remaining > self._freeze_lift_threshold():
                    await self.end_would_have("enforce_deployment_freeze", {"service": svc})

            # --- Lift deployment freeze (budget recovered above orange) ---
            # By itself while its SLOs count what they counted when it froze; otherwise a person decides. Held, or
            # ended by the time it decides, there's no freeze it decides to lift.
            freeze = liftable.get(svc)
            if assessment.get("can_lift_freeze") and svc in active_freezes and freeze is not None:
                lift = await self._lift(freeze, counted.get(svc, {}), {
                    "service": svc,
                    "zone": zone,
                    "budget_remaining": min_remaining,
                    **_span(assessment),
                    "burn_rate": max_burn,
                    "reasoning": reasoning,
                    "policy": policy,
                }, named)
                if lift is not None:
                    lift.worded_by = worded_by
                    actions.append(lift)
            else:
                await self.end_would_have("lift_deployment_freeze", {"service": svc})
                await self.end_would_have("lift_deploy_freeze", {"service": svc})

            # --- Budget warning (yellow or orange zone) ---
            if zone in ("yellow", "orange"):
                warn_key = f"warning_count_{svc}"
                count = int(self.memory.get(warn_key, 0) or 0) + 1
                await self.memory.set(warn_key, count)

                if count >= int(self._param("warning_sustained_cycles", 2)) and self._should_warn(svc, zone):
                    severity = "high" if zone == "orange" else "medium"
                    # Escalate severity if forecast is critical
                    if is_critical_forecast and severity == "medium":
                        severity = "high"
                    warning = {
                        "service": svc,
                        "zone": zone,
                        "severity": severity,
                        "budget_remaining": min_remaining,
                        **_span(assessment),
                        "burn_rate": burn,
                        "recommendation": recommendation,
                        "reasoning": reasoning,
                        "forecast": svc_forecast,
                        "trend": trend_direction,
                        "policy": policy,
                        **named,
                    }
                    actions.append(AgentAction(
                        id=str(ULID()),
                        agent_id=self.id,
                        action_type="budget_warning",
                        # Its line in the activity is its notice's body (sent, it's read again from the freezes)
                        description=warning_notice(warning, frozen=svc in active_freezes)[1],
                        params=warning,
                        tenant_id=get_tenant_id(),
                        worded_by=worded_by,
                    ))
                    # Under record-only a stamp of its own: a warning only recorded wasn't sent.
                    await self.stamp_decided(
                        actions[-1], self.cadence_key(f"warned_{svc}"),
                        {"zone": zone, "at": datetime.now(timezone.utc).isoformat()},
                    )
                    await self.memory.set(warn_key, 0)
            else:
                await self.memory.set(f"warning_count_{svc}", 0)
                # Warn again when it re-enters (whether the last warning went out or not).
                for key in (f"warned_{svc}", f"{WOULD_HAVE_PREFIX}warned_{svc}"):
                    if self.memory.get(key) is not None:
                        await self.memory.set(key, None)

        # --- Budget reallocation recommendations ---
        assessed_zones = {str(a.get("service")): a.get("zone") for a in assessments if isinstance(a, dict)}
        for realloc in reallocations:
            from_svc = str(realloc.get("from_service", ""))
            to_svc = str(realloc.get("to_service", ""))
            realloc_reasoning = str(realloc.get("reasoning", ""))

            # Budget goes to a service the budgets say is in need, whatever an LLM names, from one they know.
            if not self._budgets_say_red(analysis, to_svc, str(assessed_zones.get(to_svc, ""))):
                continue
            if not self._budgets_know(analysis, from_svc, from_svc in assessed_zones):
                continue

            # One per service in need, per episode: it's read as toil if it comes every pass.
            stamp = f"reallocation_for_{to_svc}"
            if self.cadence_stamp(stamp):
                continue

            # Guard: prevent self-to-self reallocation
            if from_svc and to_svc and from_svc != to_svc:
                actions.append(AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="recommend_budget_reallocation",
                    description=(
                        f"Recommend budget reallocation from {from_svc} to "
                        f"{to_svc}: {realloc_reasoning}"
                    ),
                    params={
                        "from_service": from_svc,
                        "to_service": to_svc,
                        "reasoning": realloc_reasoning,
                    },
                    tenant_id=get_tenant_id(),
                ))
                await self.stamp_decided(actions[-1], self.cadence_key(stamp))

        # The episode ends when the service is out of the red.
        for a in assessments:
            if isinstance(a, dict) and a.get("zone") != "red":
                for key in (f"reallocation_for_{a.get('service')}", f"{WOULD_HAVE_PREFIX}reallocation_for_{a.get('service')}"):
                    if self.memory.get(key) is not None:
                        await self.memory.set(key, None)

        actions.extend(await self._deploy_warnings(deploy_correlations, assessments, service_zones, active_freezes))
        actions.extend(await self._warnings_to_send_again(service_zones, actions))

        # --- Budget report: at most once an hour, or at once when a zone, the set
        # of SLOs or a breach changed (agents/report_cadence.py) ---
        overall_summary = str(analysis.get("overall_summary", ""))
        state = self._report_state(analysis, assessments)
        if (
            assessments
            and overall_summary
            and report_due(self.memory, state, timedelta(hours=self._param("report_interval_hours", 1)))
        ):
            await mark_reported(self.memory, state)
            actions.append(AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="generate_budget_report",
                description=f"Error budget report: {overall_summary}",
                params={
                    "service_count": len(assessments),
                    "assessments": assessments,
                    "summary": overall_summary,
                },
                tenant_id=get_tenant_id(),
            ))

        return actions

    async def _deploy_warnings(
        self, deploy_correlations: list[object], assessments: list[object], service_zones: object,
        active_freezes: Collection[object] = (),
    ) -> list[AgentAction]:
        """Budget warnings for deploys that look like the cause of a burn. They rest on the budgets,
        so they don't wait on an assessment. Whether one goes out is the service's answer, from its burn, its
        fastest SLO's every 5 minutes. One whose correlation names an SLO (reason, _named_by_its_slo) names it in
        its params, so its rows are listed on that SLO's drill-down alone, and its burn before and after, change
        and confidence are that SLO's own; one whose correlation names none names no SLO, with the service's.
        The budget in its params and its notice is still the service's least left, whichever SLO it names.
        ``active_freezes``: the services frozen now, whose advice is to hold deploys."""
        actions: list[AgentAction] = []
        # --- Deploy-correlated budget warnings ---
        for corr in deploy_correlations:
            if not isinstance(corr, dict):
                continue
            if not corr.get("is_likely_cause"):
                continue
            deploy_svc = str(corr.get("deploy_service", ""))
            deploy_ver = str(corr.get("deploy_version", ""))
            confidence = float(corr.get("correlation_confidence", 0) or 0)
            burn_change = float(corr.get("burn_rate_change", 0) or 0)
            # Look up actual budget_remaining for this service from assessments
            # The budgets' own zones first: an LLM's assessments leave out services it wasn't shown.
            zone_info = service_zones.get(deploy_svc) if isinstance(service_zones, dict) else None
            assessment = (
                {
                    "zone": zone_info.get("zone", "green"), "min_budget_remaining": zone_info.get("budget_remaining", 1.0),
                    **_span(zone_info),
                }
                if isinstance(zone_info, dict)
                else next((a for a in assessments if isinstance(a, dict) and str(a.get("service", "")) == deploy_svc), None)
            )
            if assessment is None:
                continue  # no budget that can set a zone: nothing true to say about one
            # Once per deploy: the correlation holds for as long as the burn stays in the day's history.
            stamp = f"deploy_warned_{deploy_svc}_{deploy_ver}_{corr.get('deployed_at', '')}"
            if self.cadence_stamp(stamp):
                continue
            deploy_budget_remaining = float(assessment.get("min_budget_remaining", 1.0))
            deploy_zone = str(assessment.get("zone", "green"))
            # Every freeze, lift and warning reason ends with its zone's advice. A deploy's warning opens as the others
            # do, with its budget and that advice, then says what the deploy did to the burn. In green it gives none:
            # "safe to deploy" beside "Consider rolling back" contradicts itself
            opening = reasoning_opening(
                deploy_svc, deploy_budget_remaining, deploy_zone, frozen=deploy_svc in active_freezes, lifts=False,
                span=_span_of(assessment), deploy_warning=True,
            )
            actions.append(AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="budget_warning",
                description=(
                    f"Deploy {deploy_svc} v{deploy_ver} correlated with "
                    f"burn rate increase of {burn_change:.2f}x "
                    f"(confidence: {confidence:.0%})"
                ),
                params={
                    "service": deploy_svc,
                    **({"slo_id": str(corr["slo_id"])} if corr.get("slo_id") else {}),
                    "zone": deploy_zone,
                    "severity": "high",
                    "budget_remaining": deploy_budget_remaining,
                    **_span(assessment),
                    "burn_rate": float(corr.get("burn_rate_after", 0)),
                    "recommendation": f"Consider rolling back {deploy_svc} v{deploy_ver}",
                    "reasoning": (
                        f"{opening} Deploy correlation: burn rate went from "
                        f"{corr.get('burn_rate_before', 0):.4f} to "
                        f"{corr.get('burn_rate_after', 0):.4f} after deploy"
                    ),
                    "deploy_correlation": corr,
                },
                tenant_id=get_tenant_id(),
            ))
            await self.stamp_decided(actions[-1], self.cadence_key(stamp))
        return actions

    async def _warnings_to_send_again(self, service_zones: object, decided: list[AgentAction]) -> list[AgentAction]:
        """A budget warning somebody missed (a channel that was down), decided again for them while it still goes in
        its service's zone (``goes_again_in``), in an action that only ``finishes`` the first: see ``warning_delivery``. Not one
        this run already warns about anew, and none under record-only or in a dry run, where nothing goes out; under
        record-only one that's over is still forgotten."""
        if in_dry_run() or not isinstance(service_zones, dict):
            return []
        if not kept_services(self.memory):  # the channels are read only for a warning that can still be owed
            return []
        try:
            channels = [channel.id for channel in await notification_service.channels_on()]
        except Exception as exc:
            logger.warning("Couldn't read the channels to see who missed a budget warning: %s", type(exc).__name__)
            channels = []
        zones = {str(svc): str(info["zone"]) for svc, info in service_zones.items() if isinstance(info, dict) and info.get("zone")}
        warned_anew = {str(a.params.get("service", "")) for a in decided if a.action_type == "budget_warning"}
        actions: list[AgentAction] = []
        for warning in await warnings_owed(self.memory, zones, [IN_APP, *channels], datetime.now(timezone.utc)):
            if self.records_only_for_tenant or warning.service in warned_anew:
                continue
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="budget_warning",
                description=warning.alert.body,
                params={"service": warning.service, "zone": warning.zone, "severity": warning.alert.severity},
                tenant_id=get_tenant_id(),
            )
            action.finishes[warning.service] = warning.raised_at
            actions.append(action)
        return actions

    def _freeze_lift_threshold(self) -> float:
        """The margin over the red line: lifting, closing a request and a new would-have episode wait for it."""
        return self._param("freeze_lift_threshold", self._param("zone_orange_threshold", DEFAULT_LINES.orange) + 0.05)

    def _lift_line(self, service: str) -> float:
        """The line ``service``'s freeze lifts over by itself: the lift threshold, or the service's own red
        line where that's higher, since a red budget never lifts."""
        return max(self._freeze_lift_threshold(), self._zone_thresholds(service)[2])

    @staticmethod
    def _budgets_say_red(analysis: Mapping[str, object], service: str, assessed_zone: str) -> bool:
        """A service's zone is red, from the budgets (``service_zones``) when reason() set them, else
        from its assessment. One the budgets have no zone for isn't red."""
        zones = analysis.get("service_zones")
        if not isinstance(zones, dict):
            return assessed_zone == "red"
        info = zones.get(service)
        return isinstance(info, dict) and info.get("zone") == "red"

    @staticmethod
    def _budgets_know(analysis: Mapping[str, object], service: str, assessed: bool) -> bool:
        """Whether the budgets have ``service`` (``service_zones``) when reason() set them, else whether it was
        assessed: a name an LLM made up is neither."""
        zones = analysis.get("service_zones")
        return service in zones if isinstance(zones, dict) else assessed

    async def _lift(
        self, freeze: DeployFreeze, counted: Mapping[str, Mapping[str, object]], params: dict[str, object],
        named: Mapping[str, object],
    ) -> AgentAction | None:
        """The lift of ``freeze`` on a recovered budget. By itself, as ever, while each of its SLOs
        counts the set it counted when the freeze was measured (DeployFreeze.sli_sets; none recorded:
        every span, from before the entry-span rule). Otherwise the recovery may be only that change: one span
        of a deciding kind takes a red worker's SLO off its failures for the whole lookback, and the
        last one leaving it lets good calls out water them down. An SLO that set the zone and stopped
        serving reads no data, so the rest can read recovered while its calls out go on failing. So it
        asks a person, as a lift asked for through a tool does, once a freeze: a person's answer stands
        for that freeze. None when it has asked already, or can't yet say why.

        The lift by itself names the SLO its freeze named (freeze_slo), so the freeze and its lift are listed
        on that SLO's drill-down even when another SLO has the least budget left now. The lift of a freeze
        that named none names ``named``, the SLO whose budget the service's is now, as its rows quote that
        budget. The ask's params name none: its rows quote no budget (the question, or a person's answer to
        it), and an SLO's removal closes a request whose params name it, which isn't the ask's to lose
        (expire_for_removed_slo). Its request keeps the SLO the freeze named beside them instead, read as it's
        asked (ask_slo), so its row, the person's answer, its run and its close name it all the same.

        The lift by itself names the freeze it decided to lift, as the ask does (``freeze_id``): run, it lifts
        that freeze or nothing (_execute_lift_freeze), never one that began since. That freeze is the one decide()
        read and found isn't held (liftable_freezes), never read again here, so neither the lift nor the ask is
        about a freeze that replaced it since, a person's held one included."""
        svc = freeze.service_name
        change = set_change(freeze.sli_sets, counted)
        left = float(params["budget_remaining"]) * 100  # type: ignore[arg-type]
        if change is None:
            froze_on = await freeze_slo(freeze)
            return AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="lift_deployment_freeze",
                # The question, as a freeze is decided. Lifted, its row reads its notice (_execute_lift_freeze);
                # only recorded, refused by its policy, or run once the freeze had ended, the budget it was
                # decided on (lift_budget), never that deploys can go ahead.
                description=LIFT_ASK_TITLE.format(service=svc),
                params={**params, "freeze_id": freeze.id, **({"slo_id": froze_on} if froze_on else named)},
                tenant_id=get_tenant_id(),
            )
        why = self._lift_ask_words(svc, left, change, counted, span=_span_of(params))
        if why is None or await self._lift_already_asked(freeze.id):
            return None
        return AgentAction(
            id=str(ULID()),
            agent_id=self.id,
            action_type="lift_deploy_freeze",  # always asks (platform/policy.py)
            description=LIFT_ASK_TITLE.format(service=svc),
            params={
                **params, "reasoning": why, "freeze_id": freeze.id,
                "sli_sets": recorded_sets(counted), "recorded_sli_sets": freeze.sli_sets,
            },
            tenant_id=get_tenant_id(),
        )

    @staticmethod
    def _lift_ask_words(
        svc: str, left: float, change: SetChange, counted: Mapping[str, Mapping[str, object]], *,
        span: str | None = None,
    ) -> str | None:
        """Why a lift goes to a person: an SLO that set the zone stopped serving, SLOs now count only what it
        serves, or every span again over the lookback the store used, named by what they're on. None until
        a budget says that lookback (one saved before the rule). ``span``: how much of its window the budget
        covers when that's less, said after its figure as the lift's notice says it ("Its budget reads 35.0%
        left (measured over 2.5 of 30 days), but …")."""
        figure = f"{left:.1f}"
        measured = measured_over(span)
        if change.stopped:
            # What failed isn't counted at all: that says more than any change of set beside it.
            if None in change.stopped:
                return LIFT_ASK_STOPPED_SERVICE.format(left=figure, measured=measured, service=svc)
            stopped = [str(op) for op in change.stopped]
            if len(stopped) == 1:
                return LIFT_ASK_STOPPED.format(left=figure, measured=measured, operation=stopped[0], service=svc)
            return LIFT_ASK_STOPPED_SEVERAL.format(
                left=figure, measured=measured, operations=_up_to_three(stopped), service=svc,
            )
        if change.to_served:
            if all(entry["set"] == SliSet.SERVED.value for entry in counted.values() if entry.get("set_matters", True)):
                return LIFT_ASK_SERVED.format(left=figure, measured=measured, service=svc)
            subjects = _and([operation or WHOLE_SERVICE for operation in change.to_served])
            return LIFT_ASK_SERVED_SOME.format(left=figure, measured=measured, subjects=subjects, service=svc)
        if change.lookback_days is None:
            logger.info("Not lifting %s's freeze yet: what its SLOs count changed, and no budget says over how long", svc)
            return None
        lookback = _days(change.lookback_days)
        # The whole service not serving means none of its operations does.
        if None in change.to_all:
            return LIFT_ASK_EVERY_SPAN_SERVICE.format(left=figure, measured=measured, service=svc, lookback=lookback)
        operations = [str(op) for op in change.to_all]
        if len(operations) == 1:
            return LIFT_ASK_EVERY_SPAN.format(
                left=figure, measured=measured, operation=operations[0], lookback=lookback, service=svc,
            )
        return LIFT_ASK_EVERY_SPAN_SEVERAL.format(
            left=figure, measured=measured, operations=_up_to_three(operations), lookback=lookback, service=svc,
        )

    async def _lift_already_asked(self, freeze_id: str) -> bool:
        """A person was asked to lift this freeze: waiting, rejected, or approved and run, their answer
        stands for it, as a rejected freeze request stands for a while (``_freeze_already_requested``).
        Only this agent's own requests name a freeze in their params: one a person made through a tool,
        under the same agent and type, keeps the freeze it was asked about beside them (ask_freeze_id), is
        theirs, and doesn't stand for it. One closed (``_lift_requests_to_close``)
        doesn't, nor one approved that lifted nothing (``_execute_asked_lift``): recovered again, it's
        asked anew (``ask_stands``)."""
        return ask_stands(await latest_lift_ask(freeze_id))

    async def _lift_requests_to_close(self, zones: Mapping[str, object]) -> list[AgentAction]:
        """Requests to lift a freeze, still waiting, that no longer hold: this agent's own (``_lift``), and a
        person's override or lift through a tool, which kept the freeze on as it was asked (ask_freeze_id).
        The freeze it was asked about ended, lifted by the agent itself, by a person, or replaced by
        another: there's nothing left to approve, and nobody is asked to approve the lift of a freeze that's
        gone. Or, for this agent's own, its service's budget is red again: the figure it asked on no longer
        holds, and approving one would lift a freeze on a spent budget. Between the red line and the lift
        line they wait, as a freeze request does, so a budget hovering around the lift line isn't asked
        about again and again. Recovered again, it's asked anew. A person's rests on their reason, not on a
        budget, so a red budget leaves it. One that kept no freeze, saved before requests kept theirs, stays,
        as before. A close names the SLO its request kept for its ask, the freeze's, as every row of the
        request does."""
        waiting = [
            request for request in await storage.list_approvals(status=ApprovalStatus.PENDING.value)
            if request.agent_id == self.id and _asked_freeze(request)
        ]
        if not waiting:
            return []
        frozen = {freeze.service_name: freeze.id for freeze in await storage.list_active_deploy_freezes()}
        actions: list[AgentAction] = []
        for request in waiting:
            service = str(request.params.get("service", ""))
            info = zones.get(service)
            if frozen.get(service) != _asked_freeze(request):
                reason = LIFT_CLOSED_FREEZE_ENDED
            elif request.params.get("freeze_id") and isinstance(info, dict) and info.get("zone") == "red":
                reason = LIFT_CLOSED_BUDGET_LOW.format(line=_percent(self._zone_thresholds(service)[2]))
            else:
                continue
            # Named as its request is, by the SLO its ask named (ask_slo), so a row of the action's own, as its
            # "would have" under record-only, is listed where the request's rows are. The close's own row is
            # close_lift_requests', which names it from the request too.
            actions.append(AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="close_lift_request",
                description=f"Close the request to lift the freeze on {service}: {reason}",
                params={
                    "service": service, "approval_id": request.id, "closed_reason": reason,
                    **({"budget_remaining": info.get("budget_remaining")} if isinstance(info, dict) else {}),
                    **({"slo_id": request.ask_slo_id} if request.ask_slo_id else {}),
                },
                tenant_id=get_tenant_id(),
            ))
        return actions

    async def _freeze_requests_to_close(
        self, zones: Mapping[str, object], counted: Mapping[str, object] | None = None,
    ) -> list[AgentAction]:
        """Requests for a freeze, still waiting, on a budget that has recovered: past the margin
        lifting a freeze uses too, so one hovering around the red line isn't asked about again and
        again. One a person asked for with a reason of its own isn't resting on a budget, and stays.
        So does one on a service whose SLOs now count another set than when it asked: the
        recovery may be only that, so it stays for the person (``set_change``)."""
        lift_threshold = self._freeze_lift_threshold()
        recovered = {
            str(service): info for service, info in zones.items()
            if isinstance(info, dict) and info.get("zone") != "red" and float(info.get("budget_remaining", 0.0)) > lift_threshold
        }
        if not recovered:
            return []
        actions: list[AgentAction] = []
        for request in await storage.list_approvals(status=ApprovalStatus.PENDING.value):
            service = str(request.params.get("service", ""))
            recorded = request.params.get("sli_sets")
            slo_id = request.params.get("slo_id")
            if (
                request.action_type in ("enforce_deployment_freeze", "enforce_deploy_freeze")
                and service in recovered and request.params.get("budget_remaining") is not None
                and set_change(recorded if isinstance(recorded, dict) else None, (counted or {}).get(service, {})) is None  # type: ignore[arg-type]
            ):
                # Named as its request is (decide), so a row of the action's own, as its "would have" under
                # record-only, is listed where the request's rows are. The close's own row is close_freeze_requests'.
                actions.append(AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="close_freeze_request",
                    description=f"Close the freeze request on {service}: {FREEZE_CLOSED_BUDGET_RECOVERED}",
                    params={
                        "service": service, "approval_id": request.id, "closed_reason": FREEZE_CLOSED_BUDGET_RECOVERED,
                        "budget_remaining": recovered[service].get("budget_remaining"),
                        **({"slo_id": slo_id} if isinstance(slo_id, str) and slo_id else {}),
                    },
                    tenant_id=get_tenant_id(),
                ))
        return actions

    @staticmethod
    def _report_state(analysis: dict[str, object], assessments: list[object]) -> dict[str, object]:
        """What the budget report is about: each service's zone, the SLOs measured
        and the ones breached (budget gone). Zones come from the budgets
        (``service_zones``) when reason() set them, else from the assessments."""
        zones = analysis.get("service_zones")
        if isinstance(zones, dict) and zones:
            by_service = {str(svc): str(info.get("zone", "")) for svc, info in zones.items() if isinstance(info, dict)}
        else:
            by_service = {
                str(a.get("service", "")): str(a.get("zone", ""))
                for a in assessments if isinstance(a, dict)
            }
        slos = analysis.get("report_slos")
        slos = slos if isinstance(slos, dict) else {}
        return {
            "zones": by_service,
            "slos": sorted(str(s) for s in slos.get("measured", [])),
            "breached": sorted(str(s) for s in slos.get("breached", [])),
        }

    async def _publish_zone_changes(self, service_zones: dict[str, object]) -> None:
        """Publish BUDGET_ZONE_CHANGED once per change of a service's zone,
        recovery included. A service seen for the first time starts from green.

        Not under record-only: no agent event goes out. ``zone_{svc}`` is the zone last
        announced, so it stays too, and acting again announces the change from there. The
        zone itself still shows in the agent's assessments and would-have warnings.
        """
        if self.records_only_for_tenant or in_dry_run():
            return
        for svc, info in service_zones.items():
            if not isinstance(info, dict):
                continue
            zone = str(info.get("zone", "green"))
            previous = str(self.memory.get(f"zone_{svc}") or "green")
            if zone == previous:
                continue
            await self.memory.set(f"zone_{svc}", zone)
            await coordinator.publish_event(AgentEvent(
                event_type=EventType.BUDGET_ZONE_CHANGED,
                source_agent=self.id,
                data={
                    "service": svc,
                    "from_zone": previous,
                    "to_zone": zone,
                    "zone": zone,
                    "budget_remaining": info.get("budget_remaining"),
                },
            ))

    def _should_warn(self, svc: str, zone: str) -> bool:
        """Warn on entering yellow or orange, then again only every
        ``warning_repeat_hours`` while the service stays in that zone."""
        warned = self.cadence_stamp(f"warned_{svc}")
        if not isinstance(warned, dict) or warned.get("zone") != zone:
            return True
        try:
            warned_at = datetime.fromisoformat(str(warned.get("at")))
        except ValueError:
            return True
        repeat = timedelta(hours=self._param("warning_repeat_hours", 24))
        return datetime.now(timezone.utc) - warned_at >= repeat

    async def _frozen_services(self) -> set[str]:
        """Services with an active deploy freeze for the current tenant."""
        return {f.service_name for f in await storage.list_active_deploy_freezes()}

    async def _move_memory_freezes_to_table(self) -> None:
        """Once per tenant: carry freezes recorded in agent memory (before
        ``deploy_freezes`` existed) into the table, so none is silently lost."""
        if self.memory.get("freezes_moved_to_table") or in_dry_run():
            return
        for key in self.memory.keys_with_prefix("freeze_active_"):
            if self.memory.get(key):
                await storage.start_deploy_freeze(
                    key.removeprefix("freeze_active_"),
                    reason="Carried over from agent memory", started_by=self.id,
                )
            await self.memory.set(key, None)
        legacy = self.memory.get("deploy_freezes", {})
        if isinstance(legacy, dict):
            for svc, freeze in legacy.items():
                if isinstance(freeze, dict) and freeze.get("active"):
                    await storage.start_deploy_freeze(
                        svc, reason=str(freeze.get("reason") or "Carried over from agent memory"),
                        started_by=self.id,
                    )
        await self.memory.set("freezes_moved_to_table", True)

    async def _refuse_freeze_after_removal(self, action: AgentAction) -> AgentAction | None:
        """An approved freeze resting on a budget, when an SLO of the service was removed after the
        request was made: that budget no longer stands, and a freeze started now would start after
        the removal, so it wouldn't be held and the next run could lift it. Removal expires a
        request still waiting; this is one approved just before. None when the freeze can go on."""
        request = await storage.get_approval_by_action_id(action.id)
        if request is None or "budget_remaining" not in action.params:
            return None  # decided this run, or a person's own reason with no budget behind it
        svc = str(action.params.get("service", ""))
        asked = to_utc(request.created_at)
        removed = await storage.list_removed_slos()
        if not any(slo.service_name == svc and to_utc(slo.removed_at) > asked for slo in removed):
            return None
        sentence = f"An SLO on {svc} was removed after this was asked, so the budget it rests on no longer stands: no freeze was recorded"
        logger.info("Agent %s: %s", self.id, sentence)
        action.status = "failed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = sentence
        await audit_logger.log_action(
            agent_id=self.id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"result": sentence},
            status="failed",
            outcome_detail=sentence,
        )
        return action

    async def _freeze_already_requested(self, svc: str) -> bool:
        """A freeze request for ``svc`` is waiting for approval, or was rejected
        within ``freeze_reask_hours``: don't ask again yet."""
        latest = await storage.get_latest_approval_for_service(self.id, "enforce_deployment_freeze", svc)
        if latest is None:
            return False
        if latest.status == ApprovalStatus.PENDING:
            return True
        if latest.status == ApprovalStatus.REJECTED and latest.resolved_at is not None:
            reask = timedelta(hours=self._param("freeze_reask_hours", 6))
            return datetime.now(timezone.utc) - latest.resolved_at < reask
        return False

    # ------------------------------------------------------------------
    # act: through the action gate (policy, approval, run, audit)
    # ------------------------------------------------------------------

    def not_done_description(self, action: AgentAction) -> str:
        """Its own freeze or lift that didn't happen, only recorded or refused by its policy, reads the budget
        it was decided on, its notice's first sentence, as one run on a service already frozen, or no longer
        frozen, does (execute_freeze, execute_lift_freeze): nobody was asked the question it's decided with,
        which drops why, and the notice's second sentence says what it would have done. Every other action
        keeps its words: a lift it asks a person about, its question, and an override, its own. Its own
        freeze and lift always carry a budget, so falling back to their words is only a guard: a freeze
        asked for through a tool, which read none, is recorded, or sent to a person, by the action gate,
        never here."""
        if action.action_type in ("enforce_deployment_freeze", "enforce_deploy_freeze"):
            return freeze_budget(action.params) or action.description
        if action.action_type == "lift_deployment_freeze":
            return lift_budget(action.params) or action.description
        return super().not_done_description(action)

    async def act(self, action: AgentAction) -> AgentAction:
        """Through the one gate (platform/actions.py gate_action). A person's override reads the freeze on its
        service first, once, before policy (_override_asks_about): with none on, or a read that fails, it asks
        nobody and runs nothing, whatever the policy; with one on, its request, or its row when nobody is asked,
        keeps that read. That read and its refusal are the gate's own first step (before_policy), so the row a
        refusal writes is written in the gate."""
        overriding = action.action_type == "override_deployment_freeze"
        return await gate_action(
            self, action, risk_level="high" if "freeze" in action.action_type else "medium",
            before_policy=self._override_asks_about if overriding else None,
        )

    async def ask_slo(self, action_type: str, params: Mapping[str, object]) -> AskedAbout | None:
        """What a request to lift or override a freeze is about, read once, in one read (BaseAgent.ask_slo,
        asks_about): a person's override and a lift a person asks for through a tool, the freeze on its service
        and the SLO it named, read before policy (_override_asks_about, and the tool's handler in tools.py), so
        with no freeze on, or a read of the freeze that fails, nobody is asked (nothing_to_lift); the agent's own
        ask to lift (_lift), whose params name the freeze it read deciding to ask, that freeze's SLO alone. The
        request keeps them beside its params, so the row saying it asked, the person's approval or rejection and
        its run name that SLO, whatever the run did, and so does its close (platform/approval.py), and an SLO's
        drill-down lists them where the freeze is. Approved, a person's lifts the freeze it kept or nothing
        (_execute_override_freeze, _execute_tool_lift), and waiting, it closes once that freeze ends
        (_lift_requests_to_close). Its params stay the person's or the ask's: an SLO's removal closes a request
        whose params name it (expire_for_removed_slo), which none of these is about, and execute() takes one
        whose params name a freeze for the agent's own ask. A freeze that named no SLO, or a read of its row that
        fails: the freeze alone, and the ask goes ahead. Every other request names what its params name."""
        return await asks_about(action_type, params)

    async def _override_asks_about(self, action: AgentAction) -> AskedAbout | RefusedBeforePolicy:
        """A person's override reads the freeze on its service once, before policy, through the read its request
        keeps (ask_slo, guarded as a request's is: read_ask). A freeze on: that read, which its request keeps, or
        its row names when nobody is asked. None on, or a read that fails (logged where it failed): None, and it
        asks nobody and runs nothing, whatever the policy, so record-only, a refusal, an ask and a run at once
        give the same answer, with no notice and no row saying it would have. Its one row is the one its run would write lifting
        nothing, a lift's (_execute_override_freeze), naming no SLO: "checkout wasn't frozen" as a run that found
        none on writes it (lift_found_nothing), or "The action failed" as a run that raised writes it
        (_run_failed). The action says the same, failed, and so does the override API's answer. It runs before
        policy with the gate closed, so it writes nothing: it hands that row to the gate (RefusedBeforePolicy)."""
        asked = await read_ask(self.ask_slo, self.id, action.action_type, action.params)
        refused = nothing_to_lift(asked, str(action.params.get("service", "")))
        if refused is None:
            return asked
        if asked.read_failed:
            return RefusedBeforePolicy(
                status="failed", result=ACTION_FAILED_MESSAGE, description=action.description,
                output_data={"result": ACTION_FAILED_MESSAGE}, action_type="lift_deployment_freeze",
            )
        return replace(nothing_lifted(action, refused), action_type="lift_deployment_freeze")

    @gate_only
    async def _execute_close_freeze_request(self, action: AgentAction) -> AgentAction:
        """The rows are ``close_freeze_requests``': one per request closed, none if nothing was."""
        closed = await close_freeze_requests([str(action.params.get("service", ""))], str(action.params.get("closed_reason", "")))
        action.status = "executed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = f"Closed {len(closed)} freeze request(s)"
        return action

    @gate_only
    async def _execute_close_lift_request(self, action: AgentAction) -> AgentAction:
        """The rows are ``close_lift_requests``': one per request closed, none if nothing was."""
        closed = await close_lift_requests([str(action.params.get("approval_id", ""))], str(action.params.get("closed_reason", "")))
        action.status = "executed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = (
            "Closed 1 request to lift the freeze" if len(closed) == 1 else f"Closed {len(closed)} requests to lift freezes"
        )
        return action

    async def execute(self, action: AgentAction) -> AgentAction:
        """Carry out an action that policy or a person approved."""
        try:
            # enforce_deploy_freeze: a request saved before the tool raised enforce_deployment_freeze
            if action.action_type in ("enforce_deployment_freeze", "enforce_deploy_freeze"):
                return await self._refuse_freeze_after_removal(action) or await self._execute_freeze(action)
            elif action.action_type == "lift_deployment_freeze":
                return await self._execute_lift_freeze(action)
            elif action.action_type == "lift_deploy_freeze" and "freeze_id" in action.params:
                return await self._execute_asked_lift(action)
            elif action.action_type == "lift_deploy_freeze":  # a person's, through the tool
                return await self._execute_tool_lift(action)
            elif action.action_type == "close_freeze_request":
                return await self._execute_close_freeze_request(action)
            elif action.action_type == "close_lift_request":
                return await self._execute_close_lift_request(action)
            elif action.action_type == "budget_warning":
                return await self._execute_budget_warning(action)
            elif action.action_type == "recommend_budget_reallocation":
                return await self._execute_reallocation(action)
            elif action.action_type == "override_deployment_freeze":
                return await self._execute_override_freeze(action)
            elif action.action_type == "generate_budget_report":
                return await self._execute_budget_report(action)
            elif has_action_handler(action.action_type):
                return await super().execute(action)
            else:
                action.status = "executed"
                action.executed_at = datetime.now(timezone.utc)
                action.result = f"Action {action.action_type} auto-approved and executed"
                await audit_logger.log_action(
                    agent_id=self.id,
                    action_type=action.action_type,
                    description=action.description,
                    input_data=action.params,
                    status="executed",
                )
                return action
        except Exception:
            logger.exception("Error executing %s", action.action_type)
            return await self._run_failed(action)

    async def _run_failed(self, action: AgentAction) -> AgentAction:
        """A run that raised: failed, its result and its row "The action failed", what it raised in the log."""
        action.status = "failed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = ACTION_FAILED_MESSAGE
        await audit_logger.log_action(
            agent_id=self.id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"result": action.result},
            status="failed",
        )
        return action

    @gate_only
    async def _execute_freeze(self, action: AgentAction) -> AgentAction:
        """Enforce a deployment freeze on a service. Its notice says the line it lifts over by itself."""
        return await execute_freeze(self.id, action, lift=_percent(self._lift_line(str(action.params.get("service", "")))))

    @gate_only
    async def _execute_lift_freeze(self, action: AgentAction) -> AgentAction:
        """Lift a deployment freeze on a service: lifted, its row reads its notice's body. Only the freeze the
        agent decided to lift (its params' freeze_id, _lift), while it's the one on, in one step (_lift_only):
        one that ended, or was replaced by one that began since, isn't what it decided, so nothing is lifted, and
        the newer freeze stays on. Its row says so (LIFT_ASK_FREEZE_ENDED, as a request's run whose freeze ended
        says it), with the budget it was decided on, as one that found none on reads it, and naming the SLO its
        params name, as the lift's other rows do: the one the freeze that ended named, or for one that named none,
        the one with the least left when it was decided (_lift; lift_found_nothing). One decided before its lift
        named its freeze lifts whichever is on, as before."""
        freeze_id = action.params.get("freeze_id")
        if not (isinstance(freeze_id, str) and freeze_id):
            return await execute_lift_freeze(self.id, action, reads_notice=True)
        lifted = await self._lift_only(action, freeze_id)
        if lifted is None:
            svc = str(action.params.get("service", ""))
            return await lift_found_nothing(self.id, action, LIFT_ASK_FREEZE_ENDED.format(service=svc), reads_notice=True)
        return await execute_lift_freeze(self.id, action, reads_notice=True, already_lifted=lifted)

    @gate_only
    async def _execute_asked_lift(self, action: AgentAction) -> AgentAction:
        """A lift this agent asked a person about (``_lift``), approved: the freeze it asked about, if
        that's still the one on the service and its budget, read again now, is still over the line the
        agent itself lifts over: its lift threshold, or the service's own red line where that's higher.
        One lifted meanwhile, or replaced by a new freeze, isn't what was approved; and the figure the
        person approved on may not hold any more, as when the budget went red again in the cycle before
        the agent closed the ask. Either way nothing is lifted, and the result says why; the request, run
        and failed, doesn't stand for the freeze (``ask_stands``). A freeze that ended or was replaced reads
        as any lift whose freeze did (LIFT_ASK_FREEZE_ENDED, freeze_active false: lift_found_nothing); a
        budget back under the line leaves the freeze on, and its row says why alone (_lift_refused). It
        lifts that freeze only while it's the one on, in one step (_lift_only), so a freeze that began since
        is never lifted, however close the read and the lift come. A service with no budget that can set a
        zone now has nothing to say against the person's approval. Its rows name the SLO its ask named,
        given in its params by its request (ask_slo), lifted or not; one whose request kept none names the
        SLO the freeze named, read once it lifts (execute_lift_freeze)."""
        svc = str(action.params.get("service", ""))
        freeze = await storage.get_active_deploy_freeze(svc)
        if freeze is None or freeze.id != action.params.get("freeze_id"):
            return await lift_found_nothing(self.id, action, LIFT_ASK_FREEZE_ENDED.format(service=svc))
        line = self._lift_line(svc)
        slos = await storage.list_slos(service_name=svc)
        now = summarize(slos, await self._current_budgets(slos)).get(svc)
        if now is not None and now.min_budget_remaining <= line:
            return await self._lift_refused(action, LIFT_ASK_BUDGET_LOW.format(service=svc, line=_percent(line)))
        lifted = await self._lift_only(action, freeze.id)
        if lifted is None:  # it ended, or was replaced, since it was read just now
            return await lift_found_nothing(self.id, action, LIFT_ASK_FREEZE_ENDED.format(service=svc))
        if now is not None:  # the lift's notification gives the budget it lifted on, the span that covers and its zone's advice
            kept = {key: value for key, value in action.params.items() if key != "budget_span"}
            action.params = {
                **kept, "budget_remaining": now.min_budget_remaining,
                "zone": self._classify_zone(now.min_budget_remaining, service=svc), **_span({"budget_span": now.budget_span}),
            }
        if action.approved_by:
            action.description = LIFT_ASK_APPROVED.format(service=svc, approver=action.approved_by)
        return await execute_lift_freeze(self.id, action, names_its_freeze=True, already_lifted=lifted)

    @gate_only
    async def _lift_only(self, action: AgentAction, freeze_id: str) -> DeployFreeze | None:
        """Lift ``freeze_id``, the freeze a request was asked about or the agent's own lift decided to lift, only
        while it's the one on the action's service, in one step (storage.lift_deploy_freeze), so a freeze that
        began since is never lifted, however close the two come. None, nothing lifted, when it ended or was
        replaced."""
        return await storage.lift_deploy_freeze(
            str(action.params.get("service", "")), lifted_by=self.id, freeze_id=freeze_id,
        )

    async def _lift_refused(self, action: AgentAction, sentence: str) -> AgentAction:
        """The agent's own ask, approved, that lifts nothing because its budget is back under the line: the result
        and its row say why, and nothing of the freeze, which is still on. One whose freeze ended or was replaced
        says so as any lift does (lift_found_nothing)."""
        action.status = "failed"
        action.executed_at = datetime.now(timezone.utc)
        action.result = sentence
        await audit_logger.log_action(
            agent_id=self.id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"result": sentence},
            status="failed",
            outcome_detail=sentence,
        )
        return action

    @gate_only
    async def _execute_tool_lift(self, action: AgentAction) -> AgentAction:
        """A lift a person asked for through the tool (tools.py, lift_deploy_freeze), approved: it acts only on the
        freeze the request was asked about, which it kept (ask_slo) and the run is handed (AgentAction.ask_freeze_id,
        from ApprovalWorkflow._run), with no read of the request. Still on, it's lifted, and the action gate's
        handler records it as it records any run of the tool's (actions.py); ended, or replaced by one that began
        since, nothing is lifted, and the run's row says so as the agent's own lift refused says it
        (LIFT_ASK_FREEZE_ENDED, freeze_active false: lift_found_nothing), the newer freeze staying on, naming the
        SLO its ask named. A request that kept none, saved before requests kept theirs, runs the handler as before:
        it lifts whichever freeze is on, or says there was none."""
        kept = action.ask_freeze_id
        if kept is None:
            return await super().execute(action)
        lifted = await self._lift_only(action, kept)
        if lifted is None:
            svc = str(action.params.get("service", ""))
            return await lift_found_nothing(self.id, action, LIFT_ASK_FREEZE_ENDED.format(service=svc))
        return await run_action(action, handler=partial(lift_through_the_gate, already_lifted=lifted))

    @gate_only
    async def _execute_budget_warning(self, action: AgentAction) -> AgentAction:
        """Issue a budget warning notification."""
        return await execute_budget_warning(self.id, self.memory, action)

    @gate_only
    async def _execute_reallocation(self, action: AgentAction) -> AgentAction:
        """Record a budget reallocation recommendation."""
        return await execute_reallocation(self.id, action)

    @gate_only
    async def _execute_override_freeze(self, action: AgentAction) -> AgentAction:
        """Override an active deployment freeze (requires approval): a person's approval acts only on the freeze
        the request was asked about, which it kept (ask_slo) and the run is handed (AgentAction.ask_freeze_id, from
        ApprovalWorkflow._run), with no read of the request. Still on, it's lifted; ended, or replaced by one that
        began since, nothing is lifted, and the run's row says so as the agent's own lift refused says it
        (LIFT_ASK_FREEZE_ENDED, freeze_active false: lift_found_nothing), the newer freeze staying on.
        A request that kept none, saved before requests kept theirs, lifts whichever freeze is on, as before, and
        one run at once, which nothing asked, too: it read a freeze on before policy (_override_asks_about), and
        lifts the one on as it runs; with none on by then, nothing ("checkout wasn't frozen"). Its row is a
        lift's, and names the SLO its ask named, which its request kept and gave it in its params, whatever it
        lifted; one whose request kept none names the SLO the freeze it lifts named, read once it lifts
        (execute_lift_freeze)."""
        service = str(action.params.get("service", ""))
        kept = action.ask_freeze_id
        # Lift the freeze via the standard mechanism
        action.action_type = "lift_deployment_freeze"
        if kept is None:
            result = await execute_lift_freeze(self.id, action, names_its_freeze=True)
        elif (lifted := await self._lift_only(action, kept)) is None:
            result = await lift_found_nothing(self.id, action, LIFT_ASK_FREEZE_ENDED.format(service=service))
        else:
            result = await execute_lift_freeze(self.id, action, names_its_freeze=True, already_lifted=lifted)
        # Restore original action type for audit
        result.action_type = "override_deployment_freeze"
        if result.status == "executed":
            result.result = f"Deployment freeze overridden for {service}"
        return result

    @gate_only
    async def _execute_budget_report(self, action: AgentAction) -> AgentAction:
        """Generate and publish a budget report."""
        return await execute_budget_report(self.id, action)

    # ------------------------------------------------------------------
    # learn: track budget history, freeze patterns, depletion forecasts
    # ------------------------------------------------------------------

    async def learn(self, actions: list[AgentAction]) -> None:
        """Record actions and update budget consumption history for trending.

        Also records per-service burn rate snapshots so that the forecasting
        module can detect trends across cycles.
        """
        now_iso = datetime.now(timezone.utc).isoformat()

        for action in actions:
            await self.memory.append_to_list("actions", {
                "action_id": action.id,
                "action_type": action.action_type,
                "params": action.params,
                "status": action.status,
                "timestamp": now_iso,
            })

            # Learning and recovery for freezes that happened, not ones still
            # waiting for approval (the freeze history itself is deploy_freezes).
            if action.action_type == "enforce_deployment_freeze" and action.status == "executed":
                svc = str(action.params.get("service", ""))
                remaining = float(action.params.get("budget_remaining", 0))
                burn = burn_or_none(action.params.get("burn_rate"))
                # Track budget event for learning module
                await track_budget_event(self.memory, svc, "freeze_triggered", {
                    "budget_remaining": remaining,
                    "burn_rate": burn,
                })

                # Record recovery scenario for the frozen service
                recovery = compute_recovery_scenario(
                    current_remaining=remaining,
                    current_burn_rate=burn,
                    target_remaining=self._param("zone_orange_threshold", DEFAULT_LINES.orange) + 0.05,
                )
                await self.memory.set(f"recovery_scenario_{svc}", {
                    "computed_at": now_iso,
                    **recovery,
                })

            elif action.action_type == "lift_deployment_freeze" and action.status == "executed":
                svc = str(action.params.get("service", ""))
                remaining = float(action.params.get("budget_remaining", 0))
                burn = burn_or_none(action.params.get("burn_rate"))
                # Track budget event for learning module
                await track_budget_event(self.memory, svc, "freeze_lifted", {
                    "budget_remaining": remaining,
                    "burn_rate": burn,
                })

                # Clear recovery scenario when freeze is lifted
                await self.memory.set(f"recovery_scenario_{svc}", None)

            elif action.action_type == "budget_warning":
                svc = str(action.params.get("service", ""))
                remaining = float(action.params.get("budget_remaining", 0))
                burn = burn_or_none(action.params.get("burn_rate"))
                await track_budget_event(self.memory, svc, "zone_change", {
                    "budget_remaining": remaining,
                    "burn_rate": burn,
                    "to_zone": str(action.params.get("zone", "")),
                })

            elif action.action_type == "generate_budget_report":
                # Snapshot budget state for depletion forecasting
                assessments = action.params.get("assessments", [])
                if isinstance(assessments, list):
                    snapshot: list[dict[str, object]] = []
                    for a in assessments:
                        if isinstance(a, dict):
                            snapshot.append({
                                "service": a.get("service", ""),
                                "min_budget_remaining": a.get(
                                    "min_budget_remaining", 0
                                ),
                                "avg_burn_rate": a.get("avg_burn_rate", 0),
                                "zone": a.get("zone", ""),
                            })
                    await self.memory.append_to_list(
                        "budget_snapshots",
                        {
                            "timestamp": now_iso,
                            "services": snapshot,
                        },
                        max_items=50,
                    )

    # ------------------------------------------------------------------
    # event handlers: react to pub/sub events from other agents
    # ------------------------------------------------------------------

    async def _on_incident_created(self, event: AgentEvent) -> None:
        """Handle INCIDENT_CREATED events."""
        await self.memory.append_to_list("event_incidents", {
            "source": event.source_agent,
            "data": event.data,
            "timestamp": event.timestamp.isoformat(),
        }, max_items=50)

    async def _on_slo_proposed(self, event: AgentEvent) -> None:
        """Handle SLO_PROPOSED events from SLO Agent."""
        await self.memory.append_to_list("event_slo_proposals", {
            "source": event.source_agent,
            "data": event.data,
            "timestamp": event.timestamp.isoformat(),
        }, max_items=50)

    async def _on_deploy_detected(self, event: AgentEvent) -> None:
        """Handle DEPLOY_DETECTED events.

        A deploy already listed (same service, version and time) is not listed again: the event
        bus delivers at least once, and each listed deploy makes a correlation of its own.
        """
        try:
            deploy = {
                "service": event.data.get("service", ""),
                "version": event.data.get("version", ""),
                # The event's time, not now: the same event handled twice is the same deploy.
                "timestamp": event.data.get("timestamp") or event.timestamp.isoformat(),
            }
            listed = await self.memory.aget("deploy_events", [])
            if isinstance(listed, list) and any(
                isinstance(known, dict)
                and all(known.get(field) == deploy[field] for field in ("service", "version", "timestamp"))
                for known in listed
            ):
                logger.debug("Deploy of %s %s already listed", deploy["service"], deploy["version"])
                return
            await self.memory.append_to_list("deploy_events", deploy, max_items=100)
        except (KeyError, TypeError, ValueError) as exc:
            logger.exception("Failed to record deploy event: %s", exc)

    async def _on_slo_target_changed(self, event: AgentEvent) -> None:
        """Handle SLO_TARGET_CHANGED events — recalculate affected budgets."""
        try:
            data = event.data or {}
            slo_id = str(data.get("slo_id", ""))
            service = str(data.get("service", ""))
            previous_target = data.get("previous_target")
            new_target = data.get("new_target")
            logger.info(
                "Error Budget Agent: SLO target changed for %s (%s): %s -> %s",
                slo_id, service, previous_target, new_target,
            )
            await self.memory.append_to_list("slo_target_changes", {
                "slo_id": slo_id,
                "service": service,
                "previous_target": previous_target,
                "new_target": new_target,
                "reason": str(data.get("reason", "")),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }, max_items=100)
        except (KeyError, TypeError, ValueError) as exc:
            logger.exception("Failed to process SLO target change event: %s", exc)

    # ------------------------------------------------------------------
    # Reactive event handlers
    # ------------------------------------------------------------------

    async def _reactive_recalculate_budget(self, event: AgentEvent) -> None:
        """Immediate budget recalculation triggered by INCIDENT_CREATED event.

        A whole cycle (run_reactive_cycle): the budgets are the agent's, not the one
        service's, and what it decides is acted on as in any cycle.
        """
        service = str(event.data.get("service", event.data.get("service_name", "")))
        if not service:
            logger.warning("Reactive: INCIDENT_CREATED missing service — skipping")
            return

        logger.info("Reactive: recalculating budget for service=%s", service)
        await self.run_reactive_cycle()

    # ------------------------------------------------------------------
    # handle_message: respond to inter-agent queries
    # ------------------------------------------------------------------

    async def handle_message(self, message: AgentMessage) -> dict[str, object]:
        """Handle queries from other agents about budget status and deployment
        eligibility."""

        if message.query == "budget_status":
            return await self._handle_budget_status(message)

        if message.query == "can_deploy":
            return await self._handle_can_deploy(message)

        if message.query == "budget_report":
            return await self._handle_budget_report()

        return {"status": "error", "error": f"Unknown query: {message.query}"}

    async def _handle_budget_status(
        self, message: AgentMessage
    ) -> dict[str, object]:
        """Return budget status for a specific service or SLO."""
        service = str(message.params.get("service", ""))
        slo_id = str(message.params.get("slo_id", ""))

        if slo_id:
            budget = await storage.get_slo_budget(slo_id)
            if budget:
                slo = await storage.get_slo(slo_id)
                zone = (
                    self._classify_zone(budget.budget_remaining, service=slo.service_name if slo else None)
                    if budget.drives_zones else None
                )
                # Beside its budget left, the span that covers when it's less than the window (left out over the whole)
                span = coverage_span(budget.covered_from, slo.window_days, budget.computed_at) if slo and budget.has_data else None
                return {
                    "status": "ok",
                    "slo_id": slo_id,
                    "slo_name": slo.name if slo else slo_id,
                    "zone": zone,
                    "budget": {**budget.model_dump(), **measured_over_field(span)},
                }
            return {"status": "not_found", "error": f"No budget for SLO {slo_id}"}

        if service:
            slos = await storage.list_slos(service_name=service)
            # Batch-fetch all budgets in a single query instead of per-SLO N+1
            all_budgets = await storage.get_all_slo_budgets()
            budgets: list[dict[str, object]] = []
            for slo in slos:
                b = all_budgets.get(slo.id)
                if b:
                    # A budget that can't set a zone is shown as what it is, without one.
                    budgets.append({
                        "slo_id": slo.id,
                        "slo_name": slo.name,
                        "slo_type": slo.slo_type.value,
                        "target": slo.target,
                        "statement": slo.statement,
                        "budget_remaining": b.budget_remaining if b.has_data else None,
                        # The span that budget covers, when it's less than the window: with no data, no figure to cover
                        **measured_over_field(
                            coverage_span(b.covered_from, slo.window_days, b.computed_at) if b.has_data else None,
                        ),
                        "burn_rate": b.burn_rate,
                        "firing_alert": b.firing_alert,
                        "has_data": b.has_data,
                        "unmeasurable_reason": slo.unmeasurable_reason,
                        "low_traffic": b.low_traffic,
                        "warming_up": b.warming_up,
                        "zone": self._classify_zone(b.budget_remaining, service=service) if b.drives_zones else None,
                        "served_none_last_hour": b.served_none_last_hour,
                    })

            is_frozen = await storage.get_active_deploy_freeze(service) is not None
            setting_zones = [float(b["budget_remaining"]) for b in budgets if b["zone"] is not None]
            overall_zone = self._classify_zone(min(setting_zones), service=service) if setting_zones else None

            return {
                "status": "ok",
                "service": service,
                "overall_zone": overall_zone,
                "is_frozen": is_frozen,
                "budgets": budgets,
            }

        return {"status": "error", "error": "Provide 'service' or 'slo_id'"}

    async def _handle_can_deploy(
        self, message: AgentMessage
    ) -> dict[str, object]:
        """Determine whether a service is allowed to deploy.

        Uses the graduated policy module for zone-aware deployment rules. A freeze, then a red zone, come
        first; then a budget still warming up that holds its deploys (warming_up_holds): blocked, with no zone,
        its budget and why in a freeze's words, though the agent records no freeze and asks for none.
        """
        from agenttel_server.agents.error_budget.service_budgets import warming_up_holds

        service = str(message.params.get("service", ""))
        if not service:
            return {"status": "error", "error": "Missing 'service' parameter"}

        freeze = await storage.get_active_deploy_freeze(service)
        if freeze is not None:
            policy = get_deployment_policy("red")
            # A freeze can outlast the budget that asked for it: the figure is today's, or none.
            frozen = summarize(await storage.list_slos(service_name=service), await storage.get_all_slo_budgets()).get(service)
            return {
                "status": "ok",
                "service": service,
                "can_deploy": False,
                "reason": (
                    "Deployment freeze is active due to budget exhaustion" if freeze.started_by == self.id
                    else f"Deployment freeze started by {freeze.started_by}: {freeze.reason}"
                ),
                "zone": self._classify_zone(frozen.min_budget_remaining, service=service) if frozen is not None else None,
                "budget_remaining": frozen.min_budget_remaining if frozen is not None else None,
                **measured_over_field(frozen.budget_span if frozen is not None else None),
                "policy": policy,
            }

        slos = await storage.list_slos(service_name=service)
        if not slos:
            policy = get_deployment_policy("green")
            return {
                "status": "ok",
                "service": service,
                "can_deploy": True,
                "reason": "No SLOs defined — no budget constraints",
                "zone": None,
                "budget_remaining": None,
                "policy": policy,
            }

        # Batch-fetch all budgets in a single query instead of per-SLO N+1
        all_budgets = await storage.get_all_slo_budgets()
        # The budgets that can set a zone, as for the zone itself; the SLO with the least left sets it.
        sb = summarize(slos, all_budgets).get(service)
        zone = self._classify_zone(sb.min_budget_remaining, service=service) if sb is not None else None
        hold = warming_up_holds(slos, all_budgets).get(service) if zone != "red" else None
        if hold is not None:
            return {
                "status": "ok",
                "service": service,
                "can_deploy": False,
                # Its own sentence, which the tool's answer follows "because" with
                "reason": hold_reason(hold, datetime.now(timezone.utc)).removesuffix("."),
                "zone": None,
                "budget_remaining": hold.budget_remaining,
                **measured_over_field(hold.budget_span),
                "policy": get_deployment_policy("red"),
            }
        if sb is None:
            return {
                "status": "ok",
                "service": service,
                "can_deploy": True,
                "reason": NEEDS_OPERATION_REASON if all(slo.unmeasurable_reason for slo in slos) else NO_ZONE_REASON,
                "zone": None,
                "budget_remaining": None,
                "policy": get_deployment_policy("green"),
            }
        min_remaining = sb.min_budget_remaining

        zone = self._classify_zone(min_remaining, service=service)
        policy = get_deployment_policy(zone)
        can_deploy = bool(policy.get("can_deploy", True))

        # Enrich with forecast
        fc = forecast_exhaustion(
            sb.forecast_remaining, sb.forecast_burn_rate, sb.forecast_window_days,
            sustained=sb.forecast_firing, slo_name=sb.forecast_slo_name if sb.forecast_firing else None,
            runs_out=lambda _: sb.forecast_hours, served_none=sb.forecast_served_none,
        )
        forecast_summary = str(fc.get("summary", ""))

        # The budget left says the span it covers when that's less than its window: inside the brackets it
        # already sits in, after a comma, else after the figure
        measured = measured_over(sb.budget_span)
        if zone == "red":
            reason = (
                f"Budget critically low ({min_remaining * 100:.1f}% remaining{measured_over_inside(sb.budget_span)}) "
                f"-- deployment freeze pending. {forecast_summary}"
            )
        elif zone == "orange":
            reason = (
                f"Budget at {min_remaining * 100:.1f}%{measured} -- "
                f"bug fixes only, approval required. {forecast_summary}"
            )
        elif zone == "yellow":
            reason = (
                f"Budget at {min_remaining * 100:.1f}%{measured} -- "
                f"deploy with approval. {forecast_summary}"
            )
        elif fc.get("is_critical"):
            reason = f"Budget at {min_remaining * 100:.1f}%{measured}. {forecast_summary}"
        else:
            reason = (
                f"Budget healthy at {min_remaining * 100:.1f}%{measured} -- "
                f"deploy freely"
            )

        return {
            "status": "ok",
            "service": service,
            "can_deploy": can_deploy,
            "reason": reason,
            "zone": zone,
            "budget_remaining": min_remaining,
            **measured_over_field(sb.budget_span),
            "policy": policy,
            "forecast": fc,
        }

    async def _handle_budget_report(self) -> dict[str, object]:
        """Return a summary budget report across all services."""
        all_slos = await storage.list_slos()
        if not all_slos:
            return {"status": "ok", "services": [], "summary": "No SLOs defined"}

        # Batch-fetch all budgets in a single query instead of per-SLO N+1
        all_budgets = await storage.get_all_slo_budgets()
        by_service: dict[str, list[dict[str, object]]] = {}
        # How much of its window each budget covers, when it's less: the service's least budget left says its own
        spans: dict[str, str | None] = {}
        for slo in all_slos:
            b = all_budgets.get(slo.id)
            if b:
                spans[slo.id] = coverage_span(b.covered_from, slo.window_days, b.computed_at)
                entry = {
                    "slo_id": slo.id,
                    "slo_name": slo.name,
                    "budget_remaining": b.budget_remaining,
                    # Its own span, when it's less than its window: with no data, no figure to cover
                    **measured_over_field(spans[slo.id] if b.has_data else None),
                    "burn_rate": b.burn_rate,
                    "has_data": b.has_data,
                    "low_traffic": b.low_traffic,
                    "warming_up": b.warming_up,
                    "zone": self._classify_zone(b.budget_remaining, service=slo.service_name) if b.drives_zones else None,
                }
                by_service.setdefault(slo.service_name, []).append(entry)

        frozen = await self._frozen_services()
        services: list[dict[str, object]] = []
        for svc_name, entries in by_service.items():
            # Only budgets that can set a zone; a service with none reads as having none.
            remaining_vals = [float(e["budget_remaining"]) for e in entries if e["zone"] is not None]
            least = min((e for e in entries if e["zone"] is not None), key=lambda e: float(e["budget_remaining"]), default=None)
            is_frozen = svc_name in frozen
            services.append({
                "service": svc_name,
                "slo_count": len(entries),
                "min_budget_remaining": min(remaining_vals) if remaining_vals else None,
                **measured_over_field(spans.get(str(least["slo_id"])) if least is not None else None),
                "avg_budget_remaining": sum(remaining_vals) / len(remaining_vals) if remaining_vals else None,
                "zone": self._classify_zone(min(remaining_vals), service=svc_name) if remaining_vals else None,
                "is_frozen": is_frozen,
                "slos": entries,
            })

        return {
            "status": "ok",
            "services": services,
            "summary": (
                f"{len(services)} services with {len(all_slos)} SLOs tracked"
            ),
        }
