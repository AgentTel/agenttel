"""SLO Agent tool definitions for the agent capability system.

Exposes 4 tools:
  - get_budget_status: Current SLO budget status for a service
  - list_slo_proposals: Pending SLO proposals
  - get_burn_rate_history: Burn rate trend over time
  - get_slo_compliance: Cross-service SLO compliance report

Each tool has Pydantic I/O models with to_synthesis() for cross-agent synthesis.
Handlers are thin wrappers around existing handle_message logic.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

import agenttel_server.agents.slo.actions  # noqa: F401, E402 — registers this agent's action handlers
from agenttel_server.models.capabilities import (
    AgentTool,
    MeasuredOver,
    SynthesisContribution,
    ToolCallContext,
    ToolFailedError,
    ToolIntent,
    ToolSideEffect,
)
from agenttel_server.models.service import capped_name
from agenttel_server.models.signals import Signal
from agenttel_server.models.slo import (
    DEFAULT_LATENCY_OBJECTIVE,
    SloType,
    slo_objective,
    slo_statement,
    slo_subject,
)
from agenttel_server.platform.slo.definition import (
    check_definition,
    check_editable,
    with_definition,
)
from agenttel_server.platform.slo.status import burn_severity
from agenttel_server.platform.slo.windows import (
    burn_or_none,
    burn_words,
    coverage_span,
    measured_over,
    measured_over_inside,
)

# ---------------------------------------------------------------------------
# Tool 1: get_budget_status
# ---------------------------------------------------------------------------

class SLOBudgetStatusInput(BaseModel):
    service: str = Field(default="", description="Service name to get budgets for")
    slo_id: str = Field(default="", description="Specific SLO ID to get budget for")


class SLOBudgetItem(MeasuredOver):
    slo_id: str = ""
    slo_name: str = ""
    slo_type: str = ""
    target: float = 0.0
    budget_remaining: float = 0.0
    burn_rate: float | None = None  # None without requests in the last hour
    budget_minutes_remaining: float = 0.0
    has_data: bool = True  # False: no requests in the SLO window, or too few to measure
    unmeasurable_reason: str | None = None
    statement: str = ""
    firing_alert: dict[str, object] | None = None  # the most severe firing burn row
    low_traffic: bool = False
    warming_up: bool = False
    served_none_last_hour: bool = False  # no burn rate: it served none while its calls went on


class SLOBudgetStatusOutput(BaseModel):
    status: str = "ok"
    service: str = ""
    budget: dict[str, object] | None = None
    budgets: list[SLOBudgetItem] = Field(default_factory=list)

    def to_synthesis(self) -> SynthesisContribution:
        now = datetime.now(timezone.utc)
        evidence = []
        signals = []
        worst_burn = 0.0
        for b in self.budgets:
            if b.unmeasurable_reason:
                evidence.append(f"SLO: {b.slo_name} -- not measured: it covers a whole service and needs an operation")
                continue
            if not b.has_data:
                evidence.append(f"SLO: {b.slo_name} -- no data (no requests in its window, or too few to measure)")
                continue
            evidence.append(
                f"SLO: {b.slo_name} -- {b.budget_remaining:.0%} remaining{measured_over(b.measured_over)}, "
                + (f"burn {burn_words(b.burn_rate)}" if b.burn_rate is not None else burn_words(None, served_none=b.served_none_last_hour))
            )
            if b.burn_rate is not None:
                worst_burn = max(worst_burn, b.burn_rate)
                signals.append(Signal(
                    agent_id="slo-agent",
                    metric_name="burn_rate",
                    direction="up" if b.burn_rate > 1 else "stable",
                    value=b.burn_rate,
                    threshold=1.0,
                    source_tool="get_budget_status",
                    service=self.service,
                    timestamp=now,
                ))
            signals.append(Signal(
                agent_id="slo-agent",
                metric_name="error_budget",
                direction="down" if b.budget_remaining < 0.5 else "stable",
                value=b.budget_remaining,
                threshold=0.5,
                source_tool="get_budget_status",
                service=self.service,
                timestamp=now,
            ))

        rated = {burn_severity(b.firing_alert, b.burn_rate) for b in self.budgets}
        severity = next((level for level in ("critical", "high", "medium") if level in rated), "info")
        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=evidence,
            summary=(
                f"{len(self.budgets)} SLO(s) for {self.service}, worst burn {worst_burn:.1f}x"
                if self.budgets else f"No SLOs for {self.service}"
            ),
            root_cause=(
                f"SLO budget burn rate {worst_burn:.1f}x on {self.service}"
                if rated & {"critical", "high"} else None
            ),
            confidence=0.85 if self.budgets else 0.3,
            severity=severity,
            service=self.service,
            raw_data=self.model_dump(),
            signals=signals,
        )


# ---------------------------------------------------------------------------
# Tool 2: list_slo_proposals
# ---------------------------------------------------------------------------

class SLOProposalQueryInput(BaseModel):
    status: str = Field(default="pending", description="Filter by status: pending, approved, rejected, snoozed")


class SLOProposalItem(BaseModel):
    id: str = ""
    agent_id: str = ""
    service_name: str = ""
    operation_name: str = ""
    slo_type: str = ""
    proposed_target: float = 0.0
    reasoning: str = ""
    observed_baseline: float = 0.0
    headroom_pct: float = 0.0
    created_at: str = ""
    status: str = ""
    provisional: bool = True
    data_hours: float = 0.0
    risk: str = "risky"
    met_pct: float | None = None


class SLOProposalQueryOutput(BaseModel):
    status: str = "ok"
    proposals: list[SLOProposalItem] = Field(default_factory=list)
    count: int = 0

    def to_synthesis(self) -> SynthesisContribution:
        evidence = [
            f"SLO: proposal {p.id} -- {p.slo_type} SLO for {p.service_name}/{p.operation_name}, "
            f"target={p.proposed_target:.4f}, risk={p.risk}, status={p.status}"
            for p in self.proposals
        ]
        pending = [p for p in self.proposals if p.status == "pending"]
        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=evidence,
            summary=(
                f"{self.count} SLO proposal(s), {len(pending)} pending approval"
                if self.count > 0 else "No SLO proposals"
            ),
            confidence=0.8 if self.count > 0 else 0.3,
            severity="medium" if pending else "info",
            raw_data=self.model_dump(),
            signals=[Signal(
                agent_id="slo-agent",
                metric_name="slo_compliance",
                direction="stable",
                value=float(self.count),
                source_tool="list_slo_proposals",
            )] if self.count > 0 else [],
        )


# ---------------------------------------------------------------------------
# Tool 3: get_burn_rate_history
# ---------------------------------------------------------------------------

class BurnRateHistoryInput(BaseModel):
    service: str = Field(default="", description="Service name to filter burn history")
    slo_id: str = Field(default="", description="Specific SLO ID to get burn history for")


BURN_HISTORY_HOURS = 24


class BurnRateHistoryEntry(BaseModel):
    burn_rate: float = 0.0
    budget_remaining: float | None = None  # not part of the hourly series
    timestamp: str = ""


class BurnRateHistoryOutput(BaseModel):
    status: str = "ok"
    slo_id: str = ""
    service: str = ""
    history: list[BurnRateHistoryEntry] = Field(default_factory=list)
    data_points: int = 0

    def to_synthesis(self) -> SynthesisContribution:
        if not self.history:
            return SynthesisContribution(
                agent_id="slo-agent",
                evidence=[],
                summary=f"No burn rate history for {self.service or self.slo_id}",
                confidence=0.3,
                severity="info",
                raw_data=self.model_dump(),
            )
        latest = self.history[-1]
        trend_rising = (
            len(self.history) >= 2
            and self.history[-1].burn_rate > self.history[0].burn_rate
        )
        # No traffic floor in a history point, so a burn alone is never over medium: one slow
        # request in a quiet hour can burn at any rate. get_budget_status has the firing rows.
        severity = "medium" if latest.burn_rate > 1 else "info"
        direction = "up" if trend_rising and latest.burn_rate > 1 else "stable"
        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=[
                f"SLO: burn rate trend for {self.slo_id or self.service} -- "
                f"latest={latest.burn_rate:.1f}x, {self.data_points} points, "
                f"{'rising' if trend_rising else 'stable/declining'}"
            ],
            summary=(
                f"Burn rate {'rising' if trend_rising else 'stable'} "
                f"at {latest.burn_rate:.1f}x ({self.data_points} points)"
            ),
            root_cause=(
                f"Rising burn rate on {self.service}: {latest.burn_rate:.1f}x"
                if trend_rising and latest.burn_rate > 1 else None
            ),
            confidence=0.7 if self.data_points >= 5 else 0.4,
            severity=severity,
            service=self.service,
            raw_data=self.model_dump(),
            signals=[Signal(
                agent_id="slo-agent",
                metric_name="burn_rate",
                direction=direction,
                value=latest.burn_rate,
                threshold=1.0,
                source_tool="get_burn_rate_history",
                service=self.service,
            )],
        )


# ---------------------------------------------------------------------------
# Tool 4: get_slo_compliance
# ---------------------------------------------------------------------------

class SLOComplianceInput(BaseModel):
    service: str = Field(default="", description="Filter by service. Empty = all services.")


class SLOComplianceServiceBreakdown(BaseModel):
    service: str = ""
    slo_count: int = 0
    meeting_count: int = 0
    compliance_pct: float = 0.0
    worst_burn_rate: float | None = None  # None when none of its SLOs had requests in the last hour
    avg_budget_remaining: float = 0.0
    trend: str = "stable"


class SLOComplianceRisk(MeasuredOver):
    slo_id: str = ""
    slo_name: str = ""
    service: str = ""
    operation: str = ""
    burn_rate: float = 0.0
    budget_remaining: float = 0.0


class SLOComplianceOutput(BaseModel):
    status: str = "ok"
    total_slos: int = 0
    slos_meeting_target: int = 0
    compliance_pct: float = 0.0
    service_breakdown: list[SLOComplianceServiceBreakdown] = Field(default_factory=list)
    top_risks: list[SLOComplianceRisk] = Field(default_factory=list)
    coverage_gaps: list[dict[str, object]] = Field(default_factory=list)
    generated_at: str = ""

    def to_synthesis(self) -> SynthesisContribution:
        evidence = [
            f"SLO: {self.compliance_pct:.1f}% compliance "
            f"({self.slos_meeting_target}/{self.total_slos} meeting target)"
        ]
        for svc in self.service_breakdown:
            evidence.append(
                f"SLO: {svc.service} -- {svc.compliance_pct:.1f}% compliant, trend={svc.trend}"
            )
        severity = (
            "info" if not self.total_slos  # nothing measured is not 0 % compliance
            else "critical" if self.compliance_pct < 50
            else "high" if self.compliance_pct < 75
            else "medium" if self.compliance_pct < 90
            else "info"
        )
        signals = [Signal(
            agent_id="slo-agent",
            metric_name="slo_compliance",
            direction="down" if self.compliance_pct < 90 else "stable",
            value=self.compliance_pct,
            threshold=90.0,
            source_tool="get_slo_compliance",
        )] if self.total_slos > 0 else []
        for risk in self.top_risks[:3]:
            signals.append(Signal(
                agent_id="slo-agent",
                metric_name="burn_rate",
                direction="up",
                value=risk.burn_rate,
                threshold=1.0,
                source_tool="get_slo_compliance",
                service=risk.service,
            ))
        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=evidence,
            summary=(
                f"SLO compliance: {self.compliance_pct:.1f}% across {self.total_slos} SLO(s), "
                f"{len(self.top_risks)} at risk, {len(self.coverage_gaps)} coverage gap(s)"
            ),
            root_cause=(
                f"Low SLO compliance: {self.compliance_pct:.1f}%"
                if self.compliance_pct < 75 else None
            ),
            confidence=0.85 if self.total_slos > 0 else 0.3,
            severity=severity,
            raw_data=self.model_dump(),
            signals=signals,
        )


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

async def _tool_get_budget_status(
    params: SLOBudgetStatusInput, context: ToolCallContext,
) -> SLOBudgetStatusOutput:
    """Thin wrapper: delegates to existing handle_message('budget_status')."""
    from agenttel_server.agents.coordinator import AgentMessage, coordinator

    response = await coordinator.send(AgentMessage(
        from_agent=context.caller_agent_id,
        to_agent="slo-agent",
        query="budget_status",
        params={"service": params.service, "slo_id": params.slo_id},
    ))
    data = response.data if response else {}
    budgets_raw = data.get("budgets", [])
    budgets = [
        SLOBudgetItem(**b) if isinstance(b, dict) else b
        for b in budgets_raw
        if isinstance(b, dict)
    ]
    return SLOBudgetStatusOutput(
        status=str(data.get("status", "ok")),
        service=params.service,
        budget=data.get("budget"),
        budgets=budgets,
    )


async def _tool_list_slo_proposals(
    params: SLOProposalQueryInput, context: ToolCallContext,
) -> SLOProposalQueryOutput:
    """List SLO proposals from storage."""
    from agenttel_server.data.storage import storage

    proposals = await storage.list_slo_proposals(params.status)
    items = [
        SLOProposalItem(
            id=p.id,
            agent_id=p.agent_id,
            service_name=p.service_name,
            operation_name=p.operation_name,
            slo_type=p.slo_type,
            proposed_target=p.proposed_target,
            reasoning=p.reasoning,
            observed_baseline=round(p.observed_baseline, 6),
            headroom_pct=p.headroom_pct,
            created_at=p.created_at.isoformat() if hasattr(p.created_at, "isoformat") else str(p.created_at),
            status=p.status,
            provisional=p.provisional,
            data_hours=p.data_hours,
            risk=p.risk.value,
            met_pct=p.met_pct,
        )
        for p in proposals
    ]
    return SLOProposalQueryOutput(
        proposals=items,
        count=len(items),
    )


async def _tool_get_burn_rate_history(
    params: BurnRateHistoryInput, context: ToolCallContext,
) -> BurnRateHistoryOutput:
    """Hourly burn rate over the last day, from the telemetry store: for one
    SLO, or for every SLO of a service (merged, oldest first)."""
    from datetime import timedelta

    from agenttel_server.data.storage import storage as _storage
    from agenttel_server.platform.slo.reads import burn_series
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    if params.slo_id:
        slo = await _storage.get_slo(params.slo_id)
        slos = [slo] if slo else []
    elif params.service:
        slos = await _storage.list_slos(service_name=params.service)
    else:
        return BurnRateHistoryOutput()
    if not slos:
        return BurnRateHistoryOutput(slo_id=params.slo_id, service=params.service)

    now = datetime.now(timezone.utc)
    try:
        series = await burn_series(
            context.tenant_id, slos, now - timedelta(hours=BURN_HISTORY_HOURS), now, timedelta(hours=1), now=now,
        )
    except TelemetryStoreUnavailableError:
        return BurnRateHistoryOutput(status="unavailable", slo_id=params.slo_id or slos[0].id, service=params.service)
    history = sorted(
        (BurnRateHistoryEntry(**point) for points in series.values() for point in points),
        key=lambda h: h.timestamp,
    )
    return BurnRateHistoryOutput(
        slo_id=params.slo_id or slos[0].id,
        service=params.service,
        history=history[-50:],
        data_points=len(history),
    )


async def _tool_get_slo_compliance(
    params: SLOComplianceInput, context: ToolCallContext,
) -> SLOComplianceOutput:
    """Compute SLO compliance across services."""
    from datetime import datetime, timezone

    from agenttel_server.data.storage import storage as _storage

    slos = await _storage.list_slos(
        service_name=params.service if params.service else None,
    )
    if not slos:
        return SLOComplianceOutput(generated_at=datetime.now(timezone.utc).isoformat())

    all_budgets = await _storage.get_all_slo_budgets()

    by_service: dict[str, list[dict[str, object]]] = {}
    top_risks: list[SLOComplianceRisk] = []
    total = 0
    meeting = 0

    for slo in slos:
        b = all_budgets.get(slo.id)
        if not b or not b.has_data or b.warming_up:
            continue  # not measured yet, too few requests to measure, or too new to breach: neither meeting nor missing
        total += 1
        # Budget left over its window, not burning it too fast in the last hour (a quiet hour has no burn).
        is_meeting = b.budget_remaining > 0 and (b.burn_rate is None or b.burn_rate <= 1.0)
        if is_meeting:
            meeting += 1
        else:
            top_risks.append(SLOComplianceRisk(
                slo_id=slo.id,
                slo_name=slo.name,
                service=slo.service_name,
                operation=slo.operation_name or "",
                burn_rate=b.burn_rate or 0.0,
                budget_remaining=b.budget_remaining,
                # The span that budget covers, when it's less than its window
                measured_over=coverage_span(b.covered_from, slo.window_days, b.computed_at),
            ))
        by_service.setdefault(slo.service_name, []).append({
            "slo_id": slo.id,
            "slo_name": slo.name,
            "burn_rate": b.burn_rate,
            "budget_remaining": b.budget_remaining,
            "meeting": is_meeting,
        })

    breakdown: list[SLOComplianceServiceBreakdown] = []
    for svc_name, entries in by_service.items():
        svc_total = len(entries)
        svc_meeting = sum(1 for e in entries if e["meeting"])
        burn_rates = [float(e["burn_rate"]) for e in entries if e["burn_rate"] is not None]
        budget_vals = [float(e["budget_remaining"]) for e in entries]
        breakdown.append(SLOComplianceServiceBreakdown(
            service=svc_name,
            slo_count=svc_total,
            meeting_count=svc_meeting,
            compliance_pct=round(svc_meeting / svc_total * 100, 1) if svc_total else 0,
            worst_burn_rate=max(burn_rates) if burn_rates else None,
            avg_budget_remaining=sum(budget_vals) / len(budget_vals) if budget_vals else 0,
        ))

    top_risks.sort(key=lambda r: r.burn_rate, reverse=True)
    compliance_pct = round(meeting / total * 100, 1) if total else 0

    return SLOComplianceOutput(
        total_slos=total,
        slos_meeting_target=meeting,
        compliance_pct=compliance_pct,
        service_breakdown=breakdown,
        top_risks=top_risks[:10],
        generated_at=datetime.now(timezone.utc).isoformat(),
    )


# ---------------------------------------------------------------------------
# Tool registration
# ---------------------------------------------------------------------------

def create_tools() -> list[AgentTool]:
    """Return the AgentTool definitions for SLO Agent.

    Read tools serve investigate/status/deploy_check/briefing.
    Write tools (create_slo, adjust_slo_target) ONLY serve remediate.
    """
    _READ_DIAG_INTENTS = {
        ToolIntent.INVESTIGATE,
        ToolIntent.STATUS,
        ToolIntent.DEPLOY_CHECK,
        ToolIntent.BRIEFING,
    }
    return [
        AgentTool(
            name="get_budget_status",
            description="Get current SLO budget status including burn rate and remaining budget for a service or specific SLO.",
            input_schema=SLOBudgetStatusInput,
            output_schema=SLOBudgetStatusOutput,
            handler=_tool_get_budget_status,
            when_to_use="When you need to check error budget health, burn rate, or remaining budget for SLOs.",
            tags=["slo", "budget", "burn_rate"],
            timeout_seconds=15.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents=_READ_DIAG_INTENTS,
            domain_tags=["slo", "budget", "burn-rate"],
        ),
        AgentTool(
            name="list_slo_proposals",
            description="List SLO proposals that agents have generated, filterable by approval status.",
            input_schema=SLOProposalQueryInput,
            output_schema=SLOProposalQueryOutput,
            handler=_tool_list_slo_proposals,
            when_to_use="When you need to check pending SLO proposals or review proposed targets.",
            tags=["slo", "proposals"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents={ToolIntent.INVESTIGATE, ToolIntent.STATUS, ToolIntent.BRIEFING},
            domain_tags=["slo", "proposals"],
        ),
        AgentTool(
            name="get_burn_rate_history",
            description="Get historical burn rate data points for trend analysis of SLO budget consumption.",
            input_schema=BurnRateHistoryInput,
            output_schema=BurnRateHistoryOutput,
            handler=_tool_get_burn_rate_history,
            when_to_use="When you need burn rate trend data to understand if budget consumption is accelerating.",
            tags=["slo", "burn_rate", "history", "trend"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents={ToolIntent.INVESTIGATE},
            domain_tags=["slo", "burn-rate", "trend"],
        ),
        AgentTool(
            name="get_slo_compliance",
            description="Get cross-service SLO compliance report with per-service breakdown, top risks, and coverage gaps.",
            input_schema=SLOComplianceInput,
            output_schema=SLOComplianceOutput,
            handler=_tool_get_slo_compliance,
            when_to_use="When you need an overview of SLO health across all services or a compliance summary.",
            tags=["slo", "compliance", "report"],
            timeout_seconds=20.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents=_READ_DIAG_INTENTS,
            domain_tags=["slo", "compliance"],
        ),
        AgentTool(
            name="forecast_slo_breach",
            description="Predict when SLOs will breach based on current burn rate. Shows hours remaining per SLO.",
            input_schema=ForecastBreachInput,
            output_schema=ForecastBreachOutput,
            handler=_tool_forecast_slo_breach,
            when_to_use="When you need to predict when an SLO will breach or how much time is left on the error budget.",
            tags=["slo", "forecast", "breach", "burn_rate", "prediction"],
            timeout_seconds=15.0,
            side_effects=ToolSideEffect.READ,
            applicable_intents={ToolIntent.INVESTIGATE, ToolIntent.DEPLOY_CHECK},
            domain_tags=["slo", "breach", "forecast", "burn-rate"],
        ),
        # --- ACTION TOOLS (remediate-only, require approval) ---
        AgentTool(
            name="create_slo",
            description=(
                "Create a new SLO for a service with specified target and type. target is a fraction for "
                "availability (0.999) and milliseconds for latency (300); a latency SLO also takes an "
                "objective, the share of requests to be under it (0.99). Requires approval."
            ),
            input_schema=CreateSloInput,
            output_schema=SloActionOutput,
            handler=_tool_create_slo,
            when_to_use="When a service needs a new SLO that doesn't exist yet.",
            tags=["slo", "create", "action"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.WRITE,
            applicable_intents={ToolIntent.REMEDIATE},
            domain_tags=["slo", "configuration", "create"],
            requires_approval_by_default=True,
            hypothetical_questions=[
                "create slo on {service}",
                "add an availability SLO for {service}",
                "define a latency SLO for {service}",
                "set up an error budget for {service}",
            ],
            param_defaults={
                "slo_type": "availability",
                "target": 0.999,
                "operation": "",
                # Made from the call's own inputs. The handler uses the
                # same name when slo_name is empty.
                "slo_name": "{service}-{slo_type}",
            },
            preview_template=(
                "**Create SLO** on `{service}` {operation}\n"
                "  • Type: {slo_type}\n"
                "  • Target: {statement}\n"
                "  • Name: {slo_name}"
            ),
        ),
        AgentTool(
            name="adjust_slo_target",
            description=(
                "Adjust an existing SLO target up or down with justification. new_target is a fraction for "
                "availability (0.999) and milliseconds for latency (300). Requires approval."
            ),
            input_schema=AdjustSloInput,
            output_schema=SloActionOutput,
            handler=_tool_adjust_slo_target,
            when_to_use="When an SLO target is too aggressive or too lax and needs adjustment.",
            tags=["slo", "adjust", "action", "target"],
            timeout_seconds=10.0,
            side_effects=ToolSideEffect.WRITE,
            applicable_intents={ToolIntent.REMEDIATE},
            domain_tags=["slo", "configuration", "adjust"],
            requires_approval_by_default=True,
            hypothetical_questions=[
                "adjust slo target for {service}",
                "change the availability SLO for {service} to 99.5%",
                "lower the SLO target on {service}",
            ],
            param_defaults={
                # The service's availability SLO unless the call names
                # another. The handler checks that the SLO exists first.
                "slo_id": "{service}-availability",
            },
            preview_template=(
                "**Adjust SLO target** on `{service}`\n"
                "  • SLO: {slo_id}\n"
                "  • New target: {statement}"
            ),
        ),
    ]


# ─────────────────────────────────────────────────────────────────
# ACTION TOOLS: create_slo, adjust_slo_target
# ─────────────────────────────────────────────────────────────────

# The service and operation an SLO reads, cut as ingest cuts the names it stores, so it reads the data ingest keeps.
_Name = Annotated[str, AfterValidator(capped_name)]


class CreateSloInput(BaseModel):
    service: _Name = Field(default="", description="Service to create SLO for.")
    slo_name: str = Field(default="", description="Name for the new SLO.")
    slo_type: str = Field(default="availability", description="SLO type: availability or latency.")
    target: float = Field(default=0.999, description="Target value (e.g. 0.999 for 99.9%).")
    operation: _Name = Field(default="", description="Operation the SLO covers. A latency SLO needs one.")
    objective: float | None = Field(
        default=None, description="Latency SLOs: the share of requests to be under the target, 0.9 to 0.999. 0.99 if left out.",
    )


class AdjustSloInput(BaseModel):
    service: str = Field(default="", description="Service the SLO belongs to.")
    slo_id: str = Field(default="", description="SLO ID to adjust.")
    new_target: float = Field(default=0.0, description="New target value: a fraction for availability, ms for latency.")
    objective: float | None = Field(
        default=None, description="Latency SLOs: the share of requests to be under the target, 0.9 to 0.999. Left out, it stays.",
    )


class SloActionOutput(BaseModel):
    action_id: str = ""
    action_type: str = ""
    executed: bool = False
    recorded_only: bool = False  # the agent's policy is record-only: nothing ran, nobody asked
    message: str = ""
    proposal: dict = Field(default_factory=dict)
    service: str = ""
    status: str = "ok"

    def to_synthesis(self) -> SynthesisContribution:
        datetime.now(timezone.utc)
        state = "executed" if self.executed else "recorded only" if self.recorded_only else "proposed"
        evidence = [f"SLO action {state}: {self.message}"]
        if not self.executed and self.proposal:
            evidence.append(f"  Risk: {self.proposal.get('risk_level', 'medium')} | Needs approval")
        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=evidence,
            summary=self.message,
            confidence=0.9 if self.executed else 0.7,
            severity="info" if self.executed else "medium",
            service=self.service,
            raw_data=self.model_dump(),
            signals=[],
        )


async def _tool_create_slo(params: CreateSloInput, context: ToolCallContext) -> SloActionOutput:
    from agenttel_server.data.storage import storage as _storage
    from agenttel_server.platform.actions import action_message, execute_or_propose

    # Up front, rather than asking a person to approve what can't run (agents/slo/actions.py).
    subject = slo_subject(params.service, params.operation, params.slo_type)
    if any(removed.subject == subject for removed in await _storage.list_removed_slos()):
        raise ToolFailedError(f"This SLO on {params.service} was removed. To add it back, use the SLOs page.")
    name = params.slo_name or f"{params.service}-{params.slo_type}"
    statement = str(params.target)
    # Nobody should be asked to approve what the action would refuse.
    try:
        check_definition(SloType(params.slo_type), params.target, params.objective, new=True, operation_name=params.operation)
        kind = SloType(params.slo_type)
        statement = slo_statement(kind, params.target, slo_objective(kind, params.target, params.objective or DEFAULT_LATENCY_OBJECTIVE))
    except ValueError as refused:
        raise ToolFailedError(str(refused)) from refused
    where = f"{params.service} {params.operation}" if params.operation else params.service
    result = await execute_or_propose(
        action_type="create_slo", agent_id="slo-agent",
        params={
            "slo_name": name, "slo_type": params.slo_type, "target": params.target, "service": params.service,
            "operation_name": params.operation or None, "objective": params.objective,
        },
        description=f"Create SLO: {name} ({statement}) on {where}",
        risk_level="medium", context=context, service=params.service,
    )
    return SloActionOutput(
        action_id=result.get("action_id", ""), action_type="create_slo",
        executed=result.get("executed", False), recorded_only=result.get("recorded_only", False),
        message=action_message(result, f"Approval required to create SLO {name}"),
        proposal=result.get("proposal", {}), service=params.service,
    )


async def _tool_adjust_slo_target(params: AdjustSloInput, context: ToolCallContext) -> SloActionOutput:
    from agenttel_server.data.storage import storage
    from agenttel_server.platform.actions import action_message, execute_or_propose
    # As in create_slo. An unknown SLO goes on to the action, which says so.
    current = await storage.get_slo(params.slo_id)
    statement = str(params.new_target)
    if current is not None:
        try:
            check_editable(current)
            check_definition(current.slo_type, params.new_target, params.objective)
            statement = with_definition(current, params.new_target, params.objective).statement
        except ValueError as refused:
            raise ToolFailedError(str(refused)) from refused
    result = await execute_or_propose(
        action_type="adjust_slo_target", agent_id="slo-agent",
        params={"slo_id": params.slo_id, "new_target": params.new_target, "objective": params.objective, "service": params.service},
        description=f"Adjust SLO to {statement} on {params.service}",
        risk_level="high", context=context, service=params.service,
    )
    return SloActionOutput(
        action_id=result.get("action_id", ""), action_type="adjust_slo_target",
        executed=result.get("executed", False), recorded_only=result.get("recorded_only", False),
        message=action_message(result, "Approval required to adjust SLO target"),
        proposal=result.get("proposal", {}), service=params.service,
    )


# ─────────────────────────────────────────────────────────────────
# Tool 5: forecast_slo_breach
# ─────────────────────────────────────────────────────────────────

class ForecastBreachInput(BaseModel):
    service: str = Field(default="", description="Service name to forecast. Empty = all services.")


class ForecastBreachItem(MeasuredOver):
    slo_name: str = ""
    slo_type: str = ""
    target: float = 0.0
    burn_rate: float | None = None  # None without requests in the last hour
    budget_remaining_pct: float | None = 0.0  # None without data
    hours_to_breach: float | None = None
    risk_level: str = "safe"  # safe, warning, critical, breached, no_data


class ForecastBreachOutput(BaseModel):
    service: str = ""
    forecasts: list[ForecastBreachItem] = Field(default_factory=list)
    most_urgent: str = ""
    status: str = "ok"

    def to_synthesis(self) -> SynthesisContribution:
        now = datetime.now(timezone.utc)
        evidence: list[str] = []
        signals: list[Signal] = []

        critical_count = 0
        soonest_breach = None

        for f in self.forecasts:
            if f.hours_to_breach is not None and f.burn_rate is not None and f.burn_rate > 1.0:
                time_str = f"{f.hours_to_breach:.1f}h" if f.hours_to_breach > 1 else f"{f.hours_to_breach * 60:.0f}min"
                evidence.append(
                    f"SLO forecast: {f.slo_name} will breach in {time_str} "
                    f"(burn rate {f.burn_rate:.1f}x, {f.budget_remaining_pct:.1f}% budget left{measured_over_inside(f.measured_over)})"
                )
                if f.risk_level in ("critical", "breached"):
                    critical_count += 1
                if soonest_breach is None or (f.hours_to_breach < soonest_breach):
                    soonest_breach = f.hours_to_breach

                signals.append(Signal(
                    agent_id="slo-agent",
                    metric_name="burn_rate",
                    direction="up",
                    value=f.burn_rate,
                    threshold=1.0,
                    source_tool="forecast_slo_breach",
                    service=self.service,
                    timestamp=now,
                ))

        if not evidence:
            evidence.append(f"SLO forecast: all SLOs for {self.service or 'system'} are within budget")

        severity = (
            "critical" if critical_count > 0 or (soonest_breach and soonest_breach < 2)
            else "high" if soonest_breach and soonest_breach < 12
            else "medium" if soonest_breach and soonest_breach < 48
            else "info"
        )

        summary = self.most_urgent or f"{len(self.forecasts)} SLO(s) forecasted for {self.service or 'system'}"

        return SynthesisContribution(
            agent_id="slo-agent",
            evidence=evidence,
            summary=summary,
            root_cause=None,
            confidence=0.75,
            severity=severity,
            service=self.service,
            raw_data=self.model_dump(),
            signals=signals,
        )


async def _tool_forecast_slo_breach(
    params: ForecastBreachInput,
    context: ToolCallContext,
) -> ForecastBreachOutput:
    """Predict SLO breach times from current burn rates."""
    from agenttel_server.agents.coordinator import AgentMessage, coordinator

    response = await coordinator.send(AgentMessage(
        from_agent=context.caller_agent_id,
        to_agent="slo-agent",
        query="budget_status",
        params={"service": params.service},
    ))
    data = response.data if response else {}

    forecasts: list[ForecastBreachItem] = []
    most_urgent = ""
    soonest = float("inf")

    for slo in data.get("slos", data.get("budgets", [])):
        burn = burn_or_none(slo.get("burn_rate"))
        held = slo.get("budget_remaining", slo.get("budget_remaining_pct", 100))
        remaining = float(held) if held is not None else 0.0
        name = slo.get("name", slo.get("slo_name", ""))
        slo_type = slo.get("type", slo.get("slo_type", ""))
        target = float(slo.get("target", 0))

        # Normalize remaining to percentage
        remaining_pct = remaining if remaining > 1 else remaining * 100

        # The budget's own figure: only a burn row firing runs it out, on the SLO's own window.
        hours = None
        risk = "safe"

        if slo.get("has_data") is False or held is None:
            remaining_pct = None
            risk = "no_data"
        elif slo.get("exhaustion_hours") is not None and remaining_pct > 0:
            # The forecast's rule: under 2 days at a firing row's rate is critical.
            hours = float(slo["exhaustion_hours"])
            risk = "critical" if hours < 48 else "warning"

            if hours < soonest:
                soonest = hours
                time_str = f"{hours:.1f}h" if hours > 1 else f"{hours * 60:.0f}min"
                most_urgent = f"{name} will breach in {time_str}" + (f" at {burn_words(burn)} burn rate" if burn is not None else "")
        elif remaining_pct <= 0 and not slo.get("low_traffic"):
            risk = "breached"
            most_urgent = most_urgent or f"{name} has already breached"

        forecasts.append(ForecastBreachItem(
            slo_name=name,
            slo_type=slo_type,
            target=target,
            burn_rate=burn,
            budget_remaining_pct=remaining_pct,
            # The span that budget covers, with a figure to cover
            measured_over=slo.get("measured_over") if remaining_pct is not None else None,
            hours_to_breach=hours,
            risk_level=risk,
        ))

    return ForecastBreachOutput(
        service=params.service,
        forecasts=forecasts,
        most_urgent=most_urgent,
    )
