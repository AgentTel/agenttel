"""Error Budget Agent tool definitions for the agent capability system.

Exposes 3 tools:
  - get_budget_status: Budget status with zone classification
  - check_deploy_safety: Whether a service can safely deploy
  - get_budget_report: Cross-service budget summary report

Each tool has Pydantic I/O models with to_synthesis() for cross-agent synthesis.
"""
from __future__ import annotations

from datetime import datetime, timezone

from pydantic import BaseModel, Field

import agenttel_server.agents.error_budget.actions  # noqa: F401, E402 — registers this agent's action handlers
from agenttel_server.models.capabilities import (
    AgentTool,
    MeasuredOver,
    SynthesisContribution,
    ToolCallContext,
    ToolFailedError,
    ToolIntent,
    ToolSideEffect,
)
from agenttel_server.models.signals import Signal
from agenttel_server.platform.slo.status import burn_severity
from agenttel_server.platform.slo.windows import burn_words, measured_over

# ---------------------------------------------------------------------------
# Tool 1: get_budget_status
# ---------------------------------------------------------------------------

class ErrorBudgetStatusInput(BaseModel):
    service: str = Field(default="")
    slo_id: str = Field(default="")


class ErrorBudgetEntry(MeasuredOver):
    slo_id: str = ""
    slo_name: str = ""
    slo_type: str = ""
    target: float = 0.0
    statement: str = ""
    budget_remaining: float | None = 0.0  # None without data: no budget, never a full one
    burn_rate: float | None = None  # None without requests in the last hour
    firing_alert: dict[str, object] | None = None
    has_data: bool = True
    unmeasurable_reason: str | None = None
    low_traffic: bool = False
    warming_up: bool = False
    zone: str | None = ""  # None: this budget can't set a zone
    served_none_last_hour: bool = False  # no burn rate: it served none while its calls went on


class ErrorBudgetStatusOutput(BaseModel):
    status: str = "ok"
    service: str = ""
    slo_id: str = ""
    slo_name: str = ""
    zone: str | None = ""
    overall_zone: str | None = ""  # None: none of its budgets can set a zone
    is_frozen: bool = False
    budget: dict[str, object] | None = None
    budgets: list[ErrorBudgetEntry] = Field(default_factory=list)
    error: str = ""

    def to_synthesis(self) -> SynthesisContribution:
        now = datetime.now(timezone.utc)
        evidence = []
        worst_burn = 0.0
        rated: set[str] = set()
        zone_labels = {"red": "critical", "orange": "at risk", "yellow": "needs attention", "green": "healthy"}
        for b in self.budgets:
            if b.unmeasurable_reason:
                evidence.append(f"Error budget for {b.slo_name}: not measured, it covers a whole service and needs an operation")
                continue
            if not b.has_data or b.budget_remaining is None:
                evidence.append(f"Error budget for {b.slo_name}: no requests in its window, or too few to measure, so no budget")
                continue
            zone_label = zone_labels.get(b.zone, b.zone) or "not setting a zone"
            evidence.append(
                f"Error budget for {b.slo_name}: {zone_label}, "
                f"{b.budget_remaining:.0%} remaining{measured_over(b.measured_over)}, "
                + (
                    f"consuming budget {burn_words(b.burn_rate)} faster than sustainable"
                    if b.burn_rate is not None else burn_words(None, served_none=b.served_none_last_hour)
                )
            )
            worst_burn = max(worst_burn, b.burn_rate or 0.0)
            rated.add(burn_severity(b.firing_alert, b.burn_rate))
        severity = (
            "critical" if self.overall_zone == "red" or "critical" in rated
            else "high" if self.overall_zone == "orange" or "high" in rated
            else "medium" if self.overall_zone == "yellow" or "medium" in rated
            else "info"
        )
        overall_label = zone_labels.get(self.overall_zone, self.overall_zone) or "no zone yet"
        freeze_text = ", deployment freeze is active" if self.is_frozen else ""
        signals = []
        for b in self.budgets:
            if b.budget_remaining is None:
                continue
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="budget_remaining",
                direction="down" if b.budget_remaining < 0.5 else "stable",
                value=b.budget_remaining,
                threshold=0.5,
                source_tool="get_budget_status",
                service=self.service,
                timestamp=now,
            ))
            if b.burn_rate is None:
                continue  # no rate to signal: no requests in the last hour
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="burn_rate",
                direction="up" if b.burn_rate > 1 else "stable",
                value=b.burn_rate,
                threshold=1.0,
                source_tool="get_budget_status",
                service=self.service,
                timestamp=now,
            ))
        if self.overall_zone:
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="budget_zone",
                direction="up" if self.overall_zone in ("red", "orange") else "stable",
                source_tool="get_budget_status",
                service=self.service,
                timestamp=now,
            ))
        if self.is_frozen:
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="deploy_frozen",
                direction="up",
                value=1.0,
                source_tool="get_budget_status",
                service=self.service,
                timestamp=now,
            ))
        return SynthesisContribution(
            agent_id="error-budget-agent",
            evidence=evidence,
            summary=(
                f"Error budget for {self.service}: {overall_label}{freeze_text}, "
                f"worst burn rate {worst_burn:.1f}x"
                if self.budgets
                else f"No error budget data for {self.service}"
            ),
            root_cause=(
                f"Error budget is {overall_label} on {self.service}"
                if self.overall_zone in ("red", "orange") else None
            ),
            confidence=0.85 if self.budgets else 0.3,
            severity=severity,
            service=self.service,
            raw_data=self.model_dump(),
            signals=signals,
        )


# ---------------------------------------------------------------------------
# Tool 2: check_deploy_safety
# ---------------------------------------------------------------------------

class DeploySafetyInput(BaseModel):
    service: str = Field(..., min_length=1)


class DeploySafetyOutput(MeasuredOver):
    status: str = "ok"
    service: str = ""
    can_deploy: bool = True
    reason: str = ""
    # None, with budget_remaining None: no budget can set a zone yet. None with a budget_remaining and
    # can_deploy False: a budget still warming up holds deploys (service_budgets.warming_up_holds), and that
    # budget is its own, whatever zone an older SLO sets.
    zone: str | None = ""
    budget_remaining: float | None = 1.0
    policy: dict[str, object] = Field(default_factory=dict)
    forecast: dict[str, object] = Field(default_factory=dict)

    def to_synthesis(self) -> SynthesisContribution:
        if self.can_deploy and self.budget_remaining is None:
            evidence_text = f"Nothing stops a deploy of {self.service}, but: {self.reason}."
            summary_text = f"No budget to judge a deploy of {self.service} by yet."
        elif self.can_deploy:
            evidence_text = (
                f"Deploy is safe for {self.service}. "
                f"Error budget is healthy with {self.budget_remaining:.0%} remaining{measured_over(self.measured_over)}."
            )
            summary_text = f"Deploy is safe for {self.service}."
        elif self.zone is None and self.budget_remaining is not None:
            # A budget still warming up holds deploys: its reason is a sentence with the figure and the span
            # in it ("Its budget is down to 0% left (...), burning at 158× over the last hour"), said once
            evidence_text = f"Deploy is blocked for {self.service} because {self.reason[:1].lower()}{self.reason[1:]}."
            summary_text = f"Deploy is blocked for {self.service}: {self.reason}"
        else:
            # One answer gives the span once, after its first budget figure: the reason's, when it gives one
            said = bool(self.measured_over) and f"measured over {self.measured_over}" in self.reason
            left = (
                "" if self.budget_remaining is None
                else f" Error budget has {self.budget_remaining:.0%} remaining"
                f"{'' if said else measured_over(self.measured_over)}."
            )
            evidence_text = f"Deploy is blocked for {self.service} because {self.reason}.{left}"
            summary_text = f"Deploy is blocked for {self.service}: {self.reason}"

        signals = [Signal(
            agent_id="error-budget-agent",
            metric_name="budget_remaining",
            direction="down" if self.budget_remaining is not None and self.budget_remaining < 0.5 else "stable",
            value=self.budget_remaining if self.budget_remaining is not None else 0.0,
            threshold=0.5,
            source_tool="check_deploy_safety",
            service=self.service,
        )]
        if self.zone:
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="budget_zone",
                direction="up" if self.zone in ("red", "orange") else "stable",
                source_tool="check_deploy_safety",
                service=self.service,
            ))
        if not self.can_deploy:
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="deploy_frozen",
                direction="up",
                value=1.0,
                source_tool="check_deploy_safety",
                service=self.service,
            ))
        return SynthesisContribution(
            agent_id="error-budget-agent",
            evidence=[evidence_text],
            summary=summary_text,
            root_cause=(
                f"Deploy blocked: {self.reason}" if not self.can_deploy else None
            ),
            confidence=0.9,
            severity="critical" if not self.can_deploy else "info",
            service=self.service,
            raw_data=self.model_dump(),
            signals=signals,
        )


# ---------------------------------------------------------------------------
# Tool 3: get_budget_report
# ---------------------------------------------------------------------------

class BudgetReportInput(BaseModel):
    pass


class BudgetReportServiceEntry(MeasuredOver):
    service: str = ""
    slo_count: int = 0
    # None: none of its budgets can set a zone.
    min_budget_remaining: float | None = 0.0
    avg_budget_remaining: float | None = 0.0
    zone: str | None = ""
    is_frozen: bool = False
    slos: list[dict[str, object]] = Field(default_factory=list)


class BudgetReportOutput(BaseModel):
    status: str = "ok"
    services: list[BudgetReportServiceEntry] = Field(default_factory=list)
    summary: str = ""

    def to_synthesis(self) -> SynthesisContribution:
        evidence = []
        worst_zone = "green"
        zone_priority = {"red": 4, "orange": 3, "yellow": 2, "green": 1}
        for svc in self.services:
            evidence.append(
                f"ErrorBudget: {svc.service} -- zone={svc.zone}, "
                f"min_budget={'none setting a zone' if svc.min_budget_remaining is None else f'{svc.min_budget_remaining:.0%}'}, "
                + (f"measured_over={svc.measured_over}, " if svc.measured_over else "")
                + f"frozen={svc.is_frozen}"
            )
            if svc.zone and zone_priority.get(svc.zone, 0) > zone_priority.get(worst_zone, 0):
                worst_zone = svc.zone
        severity = (
            "critical" if worst_zone == "red"
            else "high" if worst_zone == "orange"
            else "medium" if worst_zone == "yellow"
            else "info"
        )
        signals = []
        for svc in self.services:
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="budget_zone",
                direction="up" if svc.zone in ("red", "orange") else "stable",
                source_tool="get_budget_report",
                service=svc.service,
            ))
            signals.append(Signal(
                agent_id="error-budget-agent",
                metric_name="budget_remaining",
                direction="down" if svc.min_budget_remaining is not None and svc.min_budget_remaining < 0.5 else "stable",
                value=svc.min_budget_remaining,
                threshold=0.5,
                source_tool="get_budget_report",
                service=svc.service,
            ))
        return SynthesisContribution(
            agent_id="error-budget-agent",
            evidence=evidence,
            summary=(
                f"Budget report: {len(self.services)} service(s), worst zone={worst_zone}"
                if self.services else "No budget data"
            ),
            confidence=0.8 if self.services else 0.3,
            severity=severity,
            raw_data=self.model_dump(),
            signals=signals,
        )


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

async def _tool_get_budget_status(
    params: ErrorBudgetStatusInput, context: ToolCallContext,
) -> ErrorBudgetStatusOutput:
    """Thin wrapper: delegates to existing handle_message('budget_status')."""
    from agenttel_server.agents.coordinator import AgentMessage, coordinator

    response = await coordinator.send(AgentMessage(
        from_agent=context.caller_agent_id,
        to_agent="error-budget-agent",
        query="budget_status",
        params={"service": params.service, "slo_id": params.slo_id},
    ))
    data = response.data if response else {}
    budgets_raw = data.get("budgets", [])
    budgets = [
        ErrorBudgetEntry(**b) if isinstance(b, dict) else b
        for b in budgets_raw
        if isinstance(b, dict)
    ]
    return ErrorBudgetStatusOutput(
        status=str(data.get("status", "ok")),
        service=params.service,
        slo_id=params.slo_id,
        slo_name=str(data.get("slo_name", "")),
        zone=str(data.get("zone", "")),
        overall_zone=str(data.get("overall_zone", "")),
        is_frozen=bool(data.get("is_frozen", False)),
        budget=data.get("budget"),
        budgets=budgets,
        error=str(data.get("error", "")),
    )


async def _tool_check_deploy_safety(
    params: DeploySafetyInput, context: ToolCallContext,
) -> DeploySafetyOutput:
    """Thin wrapper: delegates to existing handle_message('can_deploy')."""
    from agenttel_server.agents.coordinator import AgentMessage, coordinator

    response = await coordinator.send(AgentMessage(
        from_agent=context.caller_agent_id,
        to_agent="error-budget-agent",
        query="can_deploy",
        params={"service": params.service},
    ))
    data = response.data if response else {}
    return DeploySafetyOutput(
        status=str(data.get("status", "ok")),
        service=params.service,
        can_deploy=bool(data.get("can_deploy", True)),
        reason=str(data.get("reason", "")),
        zone=data.get("zone"),
        budget_remaining=data.get("budget_remaining"),
        measured_over=data.get("measured_over"),
        policy=data.get("policy", {}),
        forecast=data.get("forecast", {}),
    )


async def _tool_get_budget_report(
    params: BudgetReportInput, context: ToolCallContext,
) -> BudgetReportOutput:
    """Thin wrapper: delegates to existing handle_message('budget_report')."""
    from agenttel_server.agents.coordinator import AgentMessage, coordinator

    response = await coordinator.send(AgentMessage(
        from_agent=context.caller_agent_id,
        to_agent="error-budget-agent",
        query="budget_report",
        params={},
    ))
    data = response.data if response else {}
    services_raw = data.get("services", [])
    services = [
        BudgetReportServiceEntry(**s) if isinstance(s, dict) else s
        for s in services_raw
        if isinstance(s, dict)
    ]
    return BudgetReportOutput(
        status=str(data.get("status", "ok")),
        services=services,
        summary=str(data.get("summary", "")),
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------

def create_tools() -> list[AgentTool]:
    """Return the AgentTool definitions for Error Budget Agent.

    Read tools serve investigate/status/deploy_check/briefing.
    Write tools (enforce_deploy_freeze, lift_deploy_freeze) ONLY
    serve remediate. enforce_deploy_freeze raises the action the
    agent's loop does, enforce_deployment_freeze, so it follows the
    agent's policy; lift_deploy_freeze always asks.
    """
    _DIAG = {ToolIntent.INVESTIGATE, ToolIntent.STATUS, ToolIntent.DEPLOY_CHECK,
             ToolIntent.BRIEFING}
    return [
        AgentTool(
            name="get_budget_status",
            description="Get error budget status including zone classification, freeze state, and per-SLO budget details.",
            input_schema=ErrorBudgetStatusInput,
            output_schema=ErrorBudgetStatusOutput,
            handler=_tool_get_budget_status,
            when_to_use="When you need to check error budget health or deployment zone for a service.",
            tags=["error_budget", "zone", "freeze", "budget"],
            timeout_seconds=15.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents=_DIAG,
            domain_tags=["error-budget", "zone", "budget"],
        ),
        AgentTool(
            name="check_deploy_safety",
            description="Check whether a service can safely deploy based on error budget zone and freeze policies.",
            input_schema=DeploySafetyInput,
            output_schema=DeploySafetyOutput,
            handler=_tool_check_deploy_safety,
            when_to_use="When you need to know if a deployment is safe based on error budget status.",
            tags=["error_budget", "deploy", "safety"],
            timeout_seconds=15.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents={ToolIntent.DEPLOY_CHECK, ToolIntent.INVESTIGATE},
            domain_tags=["deploy", "safety", "error-budget"],
        ),
        AgentTool(
            name="get_budget_report",
            description="Get a cross-service error budget report with zone breakdown and freeze status per service.",
            input_schema=BudgetReportInput,
            output_schema=BudgetReportOutput,
            handler=_tool_get_budget_report,
            when_to_use="When you need an overview of error budget status across all services.",
            tags=["error_budget", "report", "overview"],
            timeout_seconds=20.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents={ToolIntent.STATUS, ToolIntent.BRIEFING, ToolIntent.INVESTIGATE},
            domain_tags=["error-budget", "report", "cross-service"],
        ),
        # --- ACTION TOOLS (remediate-only, write) ---
        AgentTool(
            name="enforce_deploy_freeze",
            description="Enforce a deployment freeze on a service to protect error budget. Follows the agent's policy: asks first unless it auto-approves.",
            input_schema=DeployFreezeInput,
            output_schema=FreezeActionOutput,
            handler=_tool_enforce_deploy_freeze,
            when_to_use="When error budget is critical and deployments must be stopped to prevent SLO breach.",
            tags=["error_budget", "freeze", "action", "safety"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.WRITE,
            applicable_intents={ToolIntent.REMEDIATE},
            domain_tags=["deploy", "freeze", "safety"],
            requires_approval_by_default=True,
            hypothetical_questions=[
                "freeze deploys on {service}",
                "enforce deploy freeze for {service}",
                "stop deployments on {service}",
                "pause releases on {service}",
            ],
            param_defaults={
                "reason": "Error budget threshold reached",
            },
            preview_template=(
                "**Enforce deploy freeze** on `{service}`\n"
                "  • Reason: {reason}"
            ),
        ),
        AgentTool(
            name="lift_deploy_freeze",
            description="Lift a deployment freeze when error budget recovers. Requires approval.",
            input_schema=DeployFreezeInput,
            output_schema=FreezeActionOutput,
            handler=_tool_lift_deploy_freeze,
            when_to_use="When error budget has recovered and deployments can safely resume.",
            tags=["error_budget", "unfreeze", "action"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.WRITE,
            applicable_intents={ToolIntent.REMEDIATE},
            domain_tags=["deploy", "unfreeze", "lift"],
            requires_approval_by_default=True,
            hypothetical_questions=[
                "lift deploy freeze on {service}",
                "unfreeze deploys on {service}",
                "resume deployments on {service}",
                "lift the freeze on {service}",
            ],
            param_defaults={
                "reason": "Error budget recovered",
            },
            preview_template=(
                "**Lift deploy freeze** on `{service}`\n"
                "  • Reason: {reason}"
            ),
        ),
    ]


# ─────────────────────────────────────────────────────────────────
# ACTION TOOLS: enforce_deploy_freeze, lift_deploy_freeze
# ─────────────────────────────────────────────────────────────────

class DeployFreezeInput(BaseModel):
    service: str = Field(default="", max_length=255, description="Service to freeze/unfreeze.")
    reason: str = Field(default="", max_length=2000, description="Reason for the action.")


class FreezeActionOutput(BaseModel):
    action_id: str = ""
    action_type: str = ""
    executed: bool = False
    recorded_only: bool = False  # the agent's policy is record-only: nothing ran, nobody asked
    message: str = ""
    proposal: dict = Field(default_factory=dict)
    service: str = ""
    status: str = "ok"

    def to_synthesis(self) -> SynthesisContribution:
        now = datetime.now(timezone.utc)
        state = "executed" if self.executed else "recorded only" if self.recorded_only else "proposed"
        evidence = [f"Deploy freeze {state}: {self.message}"]
        return SynthesisContribution(
            agent_id="error-budget-agent",
            evidence=evidence,
            summary=self.message,
            confidence=0.9 if self.executed else 0.7,
            severity="high" if "enforce" in self.action_type else "info",
            service=self.service,
            raw_data=self.model_dump(),
            # A freeze only recorded (record-only) changed nothing to signal.
            signals=[] if self.recorded_only else [Signal(
                agent_id="error-budget-agent",
                metric_name="deploy_frozen",
                direction="up" if "enforce" in self.action_type else "down",
                value=1.0,
                source_tool=self.action_type,
                service=self.service,
                timestamp=now,
            )],
        )


def persons_note(params: DeployFreezeInput, context: ToolCallContext) -> dict[str, str]:
    """The reason a person gave the freeze or lift tool, in their own words, kept in its params as ``note``, the key a
    freeze or lift by hand keeps theirs under (api/error_budget.py), so its rows' input has it: an SLO's drill-down
    shows it after a person's row's label. Nothing when they gave none, or only spaces, where the tool's own reason
    ("Budget critical", "Budget recovered") stands in, which isn't theirs; nor when the agent calls the tool."""
    return {"note": params.reason} if context.person and params.reason.strip() else {}


async def _tool_enforce_deploy_freeze(params: DeployFreezeInput, context: ToolCallContext) -> FreezeActionOutput:
    from agenttel_server.platform.actions import action_message, execute_or_propose
    # The tool keeps its name (MCP clients and saved plans call it); the action is the loop's.
    result = await execute_or_propose(
        action_type="enforce_deployment_freeze", agent_id="error-budget-agent",
        params={
            "service": params.service, "reason": params.reason or "Budget critical",
            "requested_by": context.person or context.caller_agent_id or "freeze tool",
            **persons_note(params, context),
        },
        description=f"Enforce deploy freeze on {params.service}: {params.reason or 'Budget critical'}",
        risk_level="high", context=context, reversible=True, service=params.service,
    )
    return FreezeActionOutput(
        action_id=result.get("action_id", ""), action_type="enforce_deployment_freeze",
        executed=result.get("executed", False), recorded_only=result.get("recorded_only", False),
        message=action_message(result, f"Approval required to freeze {params.service}"),
        proposal=result.get("proposal", {}), service=params.service,
    )


async def _tool_lift_deploy_freeze(params: DeployFreezeInput, context: ToolCallContext) -> FreezeActionOutput:
    """A person's lift through the tool reads the freeze on the service once, before policy, the read its request
    keeps (asks_about, guarded as a request's is: read_ask), so every policy gives the same answer. With none on,
    or a read that fails, it asks nobody and runs nothing: its one row is the one its run would write lifting
    nothing, naming no SLO, and the tool answers an error with its words, "checkout wasn't frozen" or "The action
    failed" (nothing_to_lift). With one on, its request keeps that read's freeze and SLO, and so does its row
    when it's only recorded."""
    from agenttel_server.agents.error_budget.service_budgets import asks_about, nothing_to_lift
    from agenttel_server.platform.actions import action_message, execute_or_propose, refuse_action
    from agenttel_server.platform.approval import read_ask

    gate_params = {
        "service": params.service, "reason": params.reason or "Budget recovered", **persons_note(params, context),
    }
    description = f"Lift deploy freeze on {params.service}: {params.reason or 'Budget recovered'}"
    asked = await read_ask(asks_about, "error-budget-agent", "lift_deploy_freeze", gate_params)
    refused = nothing_to_lift(asked, params.service)
    if refused is not None:
        await refuse_action(
            "lift_deploy_freeze", "error-budget-agent", gate_params, description, context, refused,
            service=params.service,
        )
        raise ToolFailedError(refused)
    result = await execute_or_propose(
        action_type="lift_deploy_freeze", agent_id="error-budget-agent", params=gate_params, description=description,
        risk_level="medium", context=context, reversible=True, service=params.service, asked=asked,
    )
    return FreezeActionOutput(
        action_id=result.get("action_id", ""), action_type="lift_deploy_freeze",
        executed=result.get("executed", False), recorded_only=result.get("recorded_only", False),
        message=action_message(result, f"Approval required to lift freeze on {params.service}"),
        proposal=result.get("proposal", {}), service=params.service,
    )
