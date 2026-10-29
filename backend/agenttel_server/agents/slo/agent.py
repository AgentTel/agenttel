"""SLO Agent — proposes, creates, and tracks SLOs automatically."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ulid import ULID

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.llm_helpers import parse_and_validate, strip_code_fences
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.parallel import gather_operation_metrics
from agenttel_server.agents.schemas import SloDecideResponse, SloReasonResponse
from agenttel_server.agents.slo.baselines import (
    analyze_baseline_shifts,
    compute_percentile_baselines,
    detect_growth_trend,
    detect_maintenance_patterns,
    detect_seasonal_patterns,
    exclude_incident_windows,
)
from agenttel_server.agents.slo.benchmarks import (
    compare_target_to_industry,
    heuristic_availability_target,
    heuristic_latency_target,
    latency_target_ms,
    nines_label,
)
from agenttel_server.agents.slo.correlation import correlate_incidents_with_budgets
from agenttel_server.agents.slo.formatting import format_ms, format_pct, format_slo_target
from agenttel_server.agents.slo.handlers import (
    execute_burn_rate_alert,
    execute_incident_budget_impact,
    execute_risk_warning,
    execute_slo_proposal,
    execute_slo_report,
    execute_target_recommendation,
)
from agenttel_server.agents.slo.learning import (
    summarize_slo_learning,
    track_proposal_outcome,
    track_slo_breach,
)
from agenttel_server.agents.slo.prompts import (
    SLO_ANALYSIS_SYSTEM,
    SLO_BUDGET_ANALYSIS_PROMPT,
    SLO_DECISION_PROMPT,
)
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.agents.slo.sample import cap_provisional, has_history, ready_for_proposal
from agenttel_server.core.approval import approval_workflow
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.policy import PolicyDecision, policy_engine
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import get_provider_for_scope, log_llm_fallback
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.actions import has_action_handler
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.service_summary import record_service_statuses
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import baseline_histories
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

logger = logging.getLogger(__name__)


def _target_for_baseline(slo_type: str, baseline: float) -> float:
    """The target a baseline supports with proposal headroom: availability
    allows 3x the baseline error rate (kept within 90 % to 99.999 %), latency
    1.35x the baseline p99."""
    if slo_type == "availability":
        return round(min(max(1.0 - baseline * 3, 0.9), 0.99999), 4)
    return latency_target_ms(baseline * 1.35)


def _optional_float(value: object) -> float | None:
    """Parse an optional numeric field; None when absent or not a number."""
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


class SloAgent(BaseAgent):
    """Analyzes traffic to propose data-driven SLOs and tracks error budgets."""

    display_order = 10
    audits_own_actions = True  # act() and every execute path log (#198)

    def __init__(self, runtime=None) -> None:
        super().__init__(
            agent_id="slo-agent",
            name="SLO Agent",
            description="Proposes data-driven SLOs based on observed traffic and tracks error budgets",
            runtime=runtime,
        )
        self.memory = AgentMemory("slo-agent")
        coordinator.register_handler(self.id, self.handle_message)
        coordinator.subscribe(self.id, EventType.BUDGET_ZONE_CHANGED, self._on_budget_zone_changed)
        self._cycle_count = 0
        # Each tenant's hourly SLI readings from the last observe, for reason().
        self._histories_by_tenant: dict[str, dict[OperationKey, list[dict]]] = {}

    def stop(self) -> None:
        """Stop the agent and clean up event subscriptions."""
        coordinator.unsubscribe(self.id, EventType.BUDGET_ZONE_CHANGED)
        super().stop()

    def register_capabilities(self) -> list:
        from agenttel_server.agents.slo.tools import create_tools
        return create_tools()

    def _param(self, key: str, default: float) -> float:
        """Read a tuning parameter from AgentConfig.params, falling back to *default*."""
        return float(self.config.params.get(key, default))

    # ------------------------------------------------------------------
    # observe: gather telemetry + compute budgets for existing SLOs
    # ------------------------------------------------------------------

    async def observe(self) -> dict[str, object]:
        """Query telemetry for operation baselines and existing SLO budget status.

            operations ──▶ services[] (+ percentile baselines from 14 days of hourly SLI)
            SLOs ──▶ measure_slos ──▶ budgets[] (+ burn_alerts), saved for the API
                 ──▶ each service's status from the saved budgets (status_since on a change)
            telemetry store down ──▶ budgets left as last saved, no alerts this run
        """
        services = await query_engine.list_services()
        if not services:
            return {}

        observations: dict[str, object] = {"services": [], "budgets": []}
        tenant_id = get_tenant_id()
        now = datetime.now(timezone.utc)

        # Parallel metric fetch across all services/operations
        all_metrics = await gather_operation_metrics(
            services=services,
            get_operations=query_engine.get_operations,
            get_metrics=query_engine.get_operation_metrics,
        )

        # Hourly readings per operation, for baselines, trends and seasonality.
        try:
            histories = await baseline_histories(
                tenant_id, [OperationKey(e["service"], e["operation"] or None) for e in all_metrics], now,
            )
        except TelemetryStoreUnavailableError:
            logger.warning("Telemetry store unavailable: SLO baselines skipped this run")
            histories = {}
        self._histories_by_tenant[tenant_id] = histories

        for entry in all_metrics:
            svc_name = entry["service"]
            op_name = entry["operation"]
            obs_entry: dict[str, object] = {
                "service": svc_name,
                "operation": op_name,
                "tier": entry["service_tier"],
                **{k: v for k, v in entry.items()
                   if k not in ("service", "service_tier", "operation")},
            }
            history = histories.get(OperationKey(svc_name, op_name or None), [])
            if len(history) >= 10:
                percentiles = compute_percentile_baselines(history)
                if percentiles:
                    obs_entry["percentile_baselines"] = percentiles
            observations["services"].append(obs_entry)  # type: ignore[union-attr]

        # Budgets and burn alerts for existing SLOs, from the SLI series.
        existing_slos = await storage.list_slos()
        try:
            statuses = await measure_slos(tenant_id, existing_slos, now)
        except TelemetryStoreUnavailableError:
            logger.warning("Telemetry store unavailable: SLO budgets left as last saved")
            statuses = {}

        for slo in existing_slos:
            status = statuses.get(slo.id)
            if status is None:
                continue
            budget = status.budget
            await storage.save_slo_budget(budget)
            if not budget.has_data:
                continue  # nothing served in the window: nothing to decide on
            observations["budgets"].append({  # type: ignore[union-attr]
                "slo_id": slo.id,
                "slo_name": slo.name,
                "service": slo.service_name,
                "operation": slo.operation_name,
                "slo_type": slo.slo_type.value,
                "target": slo.target,
                "budget_remaining": budget.budget_remaining,
                "burn_rate": budget.burn_rate,
                "budget_minutes_remaining": budget.budget_minutes_remaining,
                "burn_alerts": status.alerts,
                "warming_up": budget.warming_up,
                **({"covered_from": status.covered_from.isoformat()} if status.covered_from else {}),
            })

        # Every service's status from the budgets just saved; its status_since moves only
        # when the status changes. The API reads these, never writes them.
        try:
            await record_service_statuses(now)
        except Exception:
            logger.warning("Service statuses not recorded this run", exc_info=True)

        # Capability 3: Collect active incidents for correlation
        active_incidents = await storage.list_incidents(status="active")
        observations["active_incidents"] = [
            {
                "id": inc.id,
                "title": inc.title,
                "severity": inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity),
                "service_name": inc.service_name,
                "operation_name": inc.operation_name,
                "detected_at": inc.detected_at.isoformat(),
            }
            for inc in active_incidents
        ]

        return observations

    # ------------------------------------------------------------------
    # reason: LLM-powered analysis of uncovered operations
    # ------------------------------------------------------------------

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        """Use LLM to analyze operations and propose SLO targets."""
        services_data = observations.get("services", [])
        budgets = observations.get("budgets", [])
        active_incidents = observations.get("active_incidents", [])

        if not isinstance(services_data, list) or not services_data:
            return {
                "proposals": [],
                "budgets": budgets if isinstance(budgets, list) else [],
                "baseline_shifts": [],
                "incident_correlations": [],
            }

        existing_slos = await storage.list_slos()
        covered = {(s.service_name, s.operation_name) for s in existing_slos}

        # Also exclude operations that already have pending proposals
        pending_proposals = await storage.list_slo_proposals("pending")
        proposed = {(p.service_name, p.operation_name) for p in pending_proposals}
        # And SLOs a person turned down: "Never" for good, "Not now" until the snooze ends (#57).
        now = datetime.now(timezone.utc)
        declined = {
            (p.service_name, p.operation_name, p.slo_type.value)
            for p in await storage.list_slo_proposals("rejected")
        } | {
            (p.service_name, p.operation_name, p.slo_type.value)
            for p in await storage.list_slo_proposals("snoozed")
            if p.snoozed_until is None or p.snoozed_until > now
        }

        uncovered = [
            # The LLM sees the flag; cap_provisional enforces it either way.
            {**entry, "provisional": not has_history(entry)}
            for entry in services_data
            if (entry["service"], entry["operation"]) not in covered
            and (entry["service"], entry["operation"]) not in proposed
            and float(entry.get("throughput_rpm", 0)) >= 1
            and ready_for_proposal(entry)  # enough spans, or a baseline (sample.py)
            # Only where requests come in: not INTERNAL work or calls out (#187)
            and entry.get("span_kind", "") not in NON_ENTRY_SPAN_KINDS
        ]
        provisional = {(e["service"], e["operation"]) for e in uncovered if e["provisional"]}

        proposals: list[dict[str, object]] = []
        if uncovered:
            try:
                llm = get_provider_for_scope("background")
                llm_data: dict[str, object] = {
                    "operations": uncovered,
                    "existing_slos": [
                        {
                            "service": s.service_name,
                            "operation": s.operation_name,
                            "type": s.slo_type.value,
                            "target": s.target,
                        }
                        for s in existing_slos
                    ],
                }
                learning_ctx = summarize_slo_learning(self.memory)
                if learning_ctx:
                    llm_data["learning_context"] = learning_ctx
                response = await llm.analyze(
                    system_prompt=SLO_ANALYSIS_SYSTEM,
                    data=llm_data,
                    question=SLO_BUDGET_ANALYSIS_PROMPT,
                )
                # LLM may return bare list or dict with proposals key
                content = response.content
                validated = parse_and_validate(content, SloReasonResponse)
                if validated:
                    proposals = [p.model_dump() for p in validated.proposals]
                else:
                    # Try bare list: strip fences, wrap in dict, re-validate
                    wrapped = '{"proposals": ' + strip_code_fences(content) + '}'
                    validated = parse_and_validate(wrapped, SloReasonResponse)
                    if validated:
                        proposals = [p.model_dump() for p in validated.proposals]
                    else:
                        proposals = self._heuristic_proposals(uncovered)
            except Exception as e:
                log_llm_fallback(logger, "LLM analysis failed, falling back to heuristics", e)
                proposals = self._heuristic_proposals(uncovered)
            proposals = cap_provisional(proposals, provisional)
            proposals = [
                p for p in proposals
                if (p.get("service"), p.get("operation"), p.get("type")) not in declined
            ]

        # Capability 2: Analyze baseline shifts (last 7 days against the 7 before)
        histories = self._histories_by_tenant.get(get_tenant_id(), {})
        baseline_shifts = analyze_baseline_shifts(
            {(key.service_name, key.operation_name): h for key, h in histories.items()},
        )

        # Capability 3: Correlate incidents with budgets
        incident_correlations = correlate_incidents_with_budgets(
            active_incidents if isinstance(active_incidents, list) else [],
            budgets if isinstance(budgets, list) else [],
        )

        # Enhanced: Detect growth trends and seasonal patterns per service
        growth_trends: list[dict[str, object]] = []
        seasonal_patterns: list[dict[str, object]] = []
        for entry in services_data:
            history = histories.get(OperationKey(entry["service"], entry["operation"] or None), [])
            if len(history) >= 10:
                # Exclude incident windows for cleaner analysis
                clean_history = exclude_incident_windows(
                    history,
                    active_incidents if isinstance(active_incidents, list) else [],
                )
                trend = detect_growth_trend(clean_history)
                if trend.get("is_growing"):
                    growth_trends.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **trend,
                    })

                seasonal = detect_seasonal_patterns(clean_history)
                if seasonal.get("has_daily_pattern") or seasonal.get("has_weekly_pattern"):
                    seasonal_patterns.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **seasonal,
                    })

        # T12: Detect maintenance patterns and suggest correction windows
        suggested_correction_windows: list[dict[str, object]] = []
        for entry in services_data:
            history = histories.get(OperationKey(entry["service"], entry["operation"] or None), [])
            if len(history) >= 20:
                clean_history = exclude_incident_windows(
                    history,
                    active_incidents if isinstance(active_incidents, list) else [],
                )
                maint_patterns = detect_maintenance_patterns(clean_history)
                for mp in maint_patterns:
                    suggested_correction_windows.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **mp,
                    })

        return {
            "proposals": proposals,
            "budgets": budgets if isinstance(budgets, list) else [],
            "baseline_shifts": baseline_shifts,
            "incident_correlations": incident_correlations,
            "growth_trends": growth_trends,
            "seasonal_patterns": seasonal_patterns,
            "suggested_correction_windows": suggested_correction_windows,
        }

    def _heuristic_proposals(
        self, operations: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        """Fallback heuristic when LLM is unavailable.

        Uses dynamic headroom based on variance and adds industry comparison
        context instead of fixed 3x headroom.
        """
        proposals: list[dict[str, object]] = []
        for entry in operations:
            error_rate = float(entry.get("error_rate", 0))
            p99 = float(entry.get("latency_p99_ms", 0))
            baseline_error_rate = _optional_float(entry.get("baseline_error_rate"))
            baseline_p99 = _optional_float(entry.get("baseline_latency_p99_ms"))
            tier = str(entry.get("tier", "standard"))

            # Compute variance from percentile baselines if available
            percentiles = entry.get("percentile_baselines", {})
            error_stddev = 0.0
            latency_stddev = 0.0
            if isinstance(percentiles, dict):
                er_stats = percentiles.get("error_rate", {})
                if isinstance(er_stats, dict):
                    error_stddev = float(er_stats.get("stddev", 0))
                lat_stats = percentiles.get("latency_p99_ms", {})
                if isinstance(lat_stats, dict):
                    latency_stddev = float(lat_stats.get("stddev", 0))

            normal_error_rate = (
                baseline_error_rate if baseline_error_rate is not None else error_rate
            )
            if normal_error_rate < 0.1:
                avail_target, normal_avail = heuristic_availability_target(
                    error_rate, baseline_error_rate, error_stddev, tier
                )
                headroom_pct = round(
                    abs(avail_target - normal_avail) / avail_target * 100, 1
                ) if avail_target > 0 else 0.0

                # Industry comparison
                comparison = compare_target_to_industry(avail_target, "availability", tier)
                label = nines_label(avail_target)
                degraded_note = (
                    f" Current error rate {format_pct(error_rate)} is above normal; the "
                    f"target is based on normal behaviour, not the current incident."
                    if error_rate > normal_error_rate * 1.5 and error_rate - normal_error_rate > 0.001
                    else ""
                )

                proposals.append({
                    "service": entry["service"],
                    "operation": entry["operation"],
                    "type": "availability",
                    "target": avail_target,
                    "baseline": normal_avail,
                    "headroom_pct": headroom_pct,
                    "reasoning": (
                        f"Availability SLO based on normal error rate "
                        f"{format_pct(normal_error_rate)} with dynamic {headroom_pct}% headroom "
                        f"(variance-adjusted, capped at the {tier} tier maximum). "
                        f"{label}.{degraded_note} "
                        f"{comparison['recommendation']}"
                    ),
                    "industry_comparison": comparison["recommendation"],
                    "confidence": 0.7,
                })

            if p99 > 0:
                latency_target, normal_p99 = heuristic_latency_target(
                    p99, baseline_p99, latency_stddev, tier
                )
                headroom_pct = round((latency_target / normal_p99 - 1.0) * 100, 1)

                # Industry comparison
                comparison = compare_target_to_industry(latency_target, "latency", tier)

                proposals.append({
                    "service": entry["service"],
                    "operation": entry["operation"],
                    "type": "latency",
                    "target": latency_target,
                    "baseline": normal_p99,
                    "headroom_pct": headroom_pct,
                    "reasoning": (
                        f"Latency SLO based on normal P99 {format_ms(normal_p99)} with dynamic "
                        f"{headroom_pct}% headroom (variance-adjusted). "
                        f"{comparison['recommendation']}"
                    ),
                    "industry_comparison": comparison["recommendation"],
                    "confidence": 0.7,
                })

        return proposals

    # ------------------------------------------------------------------
    # decide: LLM evaluates proposals + burn rate alerting
    # ------------------------------------------------------------------

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        """Use LLM to evaluate proposals and check budget alerts.

        Dispatches to sub-methods for each action category.
        """
        proposals = analysis.get("proposals", [])
        budgets = analysis.get("budgets", [])

        if not isinstance(proposals, list):
            proposals = []
        if not isinstance(budgets, list):
            budgets = []

        # --- LLM decision on proposals and budget alerts ---
        # (Target adjustments and incident correlations below don't depend on
        # either, so an SLO with no budget this run can still get them.)
        submit_indexes: set[int] = set(range(len(proposals)))

        if proposals or budgets:
            try:
                llm = get_provider_for_scope("background")
                response = await llm.analyze(
                    system_prompt=SLO_ANALYSIS_SYSTEM,
                    data={"proposals": proposals, "budgets": budgets},
                    question=SLO_DECISION_PROMPT,
                )
                validated = parse_and_validate(response.content, SloDecideResponse)
                if validated:
                    submit_indexes = set(validated.submit_proposals)
            except Exception as e:
                log_llm_fallback(logger, "LLM decision failed, submitting all proposals", e)

        actions: list[AgentAction] = []
        actions.extend(self._decide_proposals(proposals, submit_indexes))
        actions.extend(await self._decide_burn_rate_alerts(budgets))
        actions.extend(
            await self._decide_target_adjustments(
                analysis.get("baseline_shifts", []),
            )
        )
        actions.extend(
            self._decide_incident_correlations(
                analysis.get("incident_correlations", []),
            )
        )
        actions.extend(await self._decide_compliance_report(budgets))
        return actions

    # -- decide sub-methods ------------------------------------------------

    def _decide_proposals(
        self,
        proposals: list[object],
        submit_indexes: set[int],
    ) -> list[AgentAction]:
        """Create actions for LLM-approved SLO proposals."""
        actions: list[AgentAction] = []
        for idx in sorted(submit_indexes):
            if idx >= len(proposals):
                continue
            p = proposals[idx]
            try:
                slo_type = SloType(p.get("type", "availability"))
            except ValueError:
                slo_type = SloType.AVAILABILITY
            target_display = format_slo_target(slo_type.value, float(p.get("target", 0)))
            if slo_type != SloType.AVAILABILITY:
                target_display += " P99"
            baseline = _optional_float(p.get("baseline"))
            baseline_display = (
                format_slo_target(slo_type.value, baseline) if baseline is not None else "N/A"
            )

            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="propose_slo",
                description=(
                    f"Propose {slo_type.value} SLO for {p.get('operation', '')} on {p.get('service', '')}: "
                    f"target {target_display} "
                    f"(baseline: {baseline_display}, "
                    f"headroom: {p.get('headroom_pct', 'N/A')}%)"
                ),
                params={
                    "service": p.get("service", ""),
                    "operation": p.get("operation", ""),
                    "slo_type": p.get("type", "availability"),
                    "target": p.get("target", 0),
                    "baseline": p.get("baseline", 0),
                    "headroom_pct": p.get("headroom_pct", 0),
                    "reasoning": p.get("reasoning", ""),
                    "confidence": p.get("confidence", 0.5),
                },
            )
            actions.append(action)
        return actions

    async def _decide_burn_rate_alerts(
        self,
        budgets: list[object],
    ) -> list[AgentAction]:
        """Burn rate alert actions from the multiwindow alerts observe() measured.

        An alert fires when both its long and short window burn at or above
        the threshold (Google SRE workbook, ch. 5); the most severe one per
        SLO is raised, at most once per long window.
        """
        actions: list[AgentAction] = []
        for budget in budgets:
            slo_id = str(budget.get("slo_id", ""))
            triggered = budget.get("burn_alerts") or []
            if not slo_id or not triggered:
                continue
            burn_rate = float(budget.get("burn_rate", 0))

            alert = triggered[0]  # Highest severity
            dedup_key = f"alert_fired_{slo_id}_{alert['severity']}"
            last_fired = self.memory.get(dedup_key)
            if last_fired:
                try:
                    last_time = datetime.fromisoformat(str(last_fired))
                    if (datetime.now(timezone.utc) - last_time).total_seconds() < alert["long_window_hours"] * 3600:
                        continue
                except (ValueError, TypeError):
                    pass

            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="burn_rate_alert",
                description=(
                    f"ALERT [{alert['severity'].upper()}]: SLO "
                    f"{budget.get('slo_name', slo_id)} burning budget at "
                    f"{alert['long_burn_rate']:.1f}x over {alert['long_window_hours']:g}h "
                    f"and {alert['short_burn_rate']:.1f}x over {alert['short_window_minutes']:g}m "
                    f"(threshold {alert['threshold']}x). "
                    f"Budget remaining: "
                    f"{float(budget.get('budget_remaining', 0)) * 100:.1f}%."
                ),
                params={
                    "slo_id": slo_id,
                    "slo_name": budget.get("slo_name", slo_id),
                    "service": budget.get("service", ""),
                    "operation": budget.get("operation", ""),
                    "burn_rate": burn_rate,
                    "budget_remaining": budget.get("budget_remaining", 0),
                    "severity": alert["severity"],
                    "alert_window": {
                        "long_window_hours": alert["long_window_hours"],
                        "short_window_minutes": alert["short_window_minutes"],
                        "long_avg_burn_rate": round(float(alert["long_burn_rate"]), 4),
                        "short_avg_burn_rate": round(float(alert["short_burn_rate"]), 4),
                    },
                    "projected_exhaustion_hours": alert.get("projected_exhaustion_hours"),
                    "warming_up": bool(budget.get("warming_up", False)),
                },
            )
            actions.append(action)
            await self.memory.set(dedup_key, datetime.now(timezone.utc).isoformat())
        return actions

    async def _decide_target_adjustments(
        self,
        baseline_shifts: object,
    ) -> list[AgentAction]:
        """Handle adaptive target recommendations based on baseline shifts."""
        actions: list[AgentAction] = []
        if not isinstance(baseline_shifts, list):
            return actions

        existing_slos = await storage.list_slos()
        slo_lookup: dict[tuple[str, str, str], SloDefinition] = {}
        for s in existing_slos:
            slo_lookup[
                (s.service_name, s.operation_name or "", s.slo_type.value)
            ] = s

        # One recommendation per (SLO, metric, direction) per baseline window:
        # the comparison is 7 days against the 7 before, so the same shift is
        # seen on every run for days and would otherwise be re-sent each cycle.
        repeat = timedelta(hours=self._param("recommendation_repeat_hours", 7 * 24))
        now = datetime.now(timezone.utc)

        for shift in baseline_shifts:
            slo_type = (
                "availability"
                if shift["metric"] == "error_rate"
                else "latency"
            )
            existing = slo_lookup.get(
                (shift["service"], shift["operation"], slo_type)
            )
            if not existing:
                continue

            dedup_key = f"recommended_{existing.id}_{shift['metric']}_{shift['direction']}"
            last_made = self.memory.get(dedup_key)
            if last_made:
                try:
                    if now - datetime.fromisoformat(str(last_made)) < repeat:
                        continue
                except (ValueError, TypeError):
                    pass

            # The target the new baseline supports, with the same headroom as a
            # proposal: 3x the error rate, or 1.35x the p99.
            suggested = _target_for_baseline(slo_type, float(shift["current_avg"]))
            stricter = (
                suggested > existing.target if slo_type == "availability" else suggested < existing.target
            )
            if shift["direction"] == "tighten":
                if not stricter:
                    continue  # the target is already at least this strict
                new_target = suggested

                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="recommend_target_adjustment",
                    description=(
                        f"Recommend tightening {slo_type} SLO for "
                        f"{shift['operation']} on {shift['service']}: "
                        f"baseline improved {abs(shift['change_pct'])}%. "
                        f"Old target {format_slo_target(slo_type, existing.target)}, "
                        f"suggested {format_slo_target(slo_type, new_target)}"
                    ),
                    params={
                        "slo_id": existing.id,
                        "service": shift["service"],
                        "operation": shift["operation"],
                        "slo_type": slo_type,
                        "old_target": existing.target,
                        "new_target": new_target,
                        "direction": "tighten",
                        "metric": shift["metric"],
                        "previous_avg": shift["previous_avg"],
                        "current_avg": shift["current_avg"],
                        "change_pct": shift["change_pct"],
                        "reasoning": shift["reasoning"],
                    },
                )
                actions.append(action)
            else:
                if stricter or suggested == existing.target:
                    continue  # worse, but the target still fits the new baseline
                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="slo_risk_warning",
                    description=(
                        f"WARNING: {slo_type} baseline for "
                        f"{shift['operation']} on {shift['service']} "
                        f"degraded {shift['change_pct']}%. "
                        f"Target {format_slo_target(slo_type, existing.target)} no longer fits; "
                        f"{format_slo_target(slo_type, suggested)} would."
                    ),
                    params={
                        "slo_id": existing.id,
                        "service": shift["service"],
                        "operation": shift["operation"],
                        "slo_type": slo_type,
                        "current_target": existing.target,
                        "suggested_target": suggested,
                        "metric": shift["metric"],
                        "previous_avg": shift["previous_avg"],
                        "current_avg": shift["current_avg"],
                        "change_pct": shift["change_pct"],
                        "reasoning": shift["reasoning"],
                    },
                )
                actions.append(action)
            await self.memory.set(dedup_key, now.isoformat())
        return actions

    def _decide_incident_correlations(
        self,
        incident_correlations: object,
    ) -> list[AgentAction]:
        """Create actions for incident-budget impact correlations."""
        actions: list[AgentAction] = []
        if not isinstance(incident_correlations, list):
            return actions

        for corr in incident_correlations:
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="incident_budget_impact",
                description=(
                    f"Incident '{corr.get('incident_title', '')}' "
                    f"({corr.get('incident_severity', '')}) is impacting "
                    f"SLO {corr.get('slo_name', '')} on {corr.get('service', '')}. "
                    f"Burn rate: {corr.get('burn_rate_during_incident', 0):.1f}x, "
                    f"Budget remaining: "
                    f"{float(corr.get('budget_remaining', 0)) * 100:.1f}%."
                ),
                params={
                    "incident_id": corr.get("incident_id", ""),
                    "incident_title": corr.get("incident_title", ""),
                    "incident_severity": corr.get("incident_severity", ""),
                    "slo_id": corr.get("slo_id", ""),
                    "slo_name": corr.get("slo_name", ""),
                    "service": corr.get("service", ""),
                    "operation": corr.get("operation", ""),
                    "burn_rate_during_incident": corr.get(
                        "burn_rate_during_incident", 0
                    ),
                    "budget_remaining": corr.get("budget_remaining", 0),
                    "estimated_budget_consumed_pct": corr.get(
                        "estimated_budget_consumed_pct", 0
                    ),
                },
            )
            actions.append(action)
        return actions

    async def _decide_compliance_report(
        self,
        budgets: list[object],
    ) -> list[AgentAction]:
        """Generate periodic SLO compliance report actions."""
        actions: list[AgentAction] = []
        self._cycle_count += 1
        if self._cycle_count >= int(self._param("report_interval_cycles", 10)) and budgets:
            self._cycle_count = 0
            report = await generate_compliance_report(self.memory, budgets)
            if report:
                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="generate_slo_report",
                    description=(
                        f"SLO Compliance Report: "
                        f"{report['slos_meeting_target']}/{report['total_slos']} "
                        f"SLOs meeting target ({report['compliance_pct']}%)"
                    ),
                    params={"report": report},
                )
                actions.append(action)
        return actions

    # ------------------------------------------------------------------
    # act: route through PolicyEngine + ApprovalWorkflow
    # ------------------------------------------------------------------

    async def act(self, action: AgentAction) -> AgentAction:
        """Execute action through policy engine and approval workflow."""
        decision = policy_engine.evaluate(action, self.config.policy)

        if decision == PolicyDecision.DENY:
            action.status = "denied"
            action.result = "Action denied by policy"
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                status="denied",
            )
            return action

        if decision == PolicyDecision.REQUIRE_APPROVAL:
            request = await approval_workflow.create_request(
                agent_id=self.id,
                action_id=action.id,
                action_type=action.action_type,
                description=action.description,
                reasoning=str(action.params.get("reasoning", action.description)),
                params=action.params,
            )
            action.status = "pending_approval"
            action.result = (
                f"Approval request {request.id} created, awaiting human review"
            )
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                status="pending_approval",
            )
            return action

        # AUTO_APPROVE
        return await self.execute(action)

    async def execute(self, action: AgentAction) -> AgentAction:
        """Carry out an action that policy or a person approved."""
        try:
            if action.action_type == "propose_slo":
                action = await execute_slo_proposal(self.id, self.memory, action)
                if action.status == "executed":
                    await coordinator.publish_event(AgentEvent(
                        event_type=EventType.SLO_PROPOSED,
                        source_agent=self.id,
                        data={
                            "service": action.params.get("service", ""),
                            "operation": action.params.get("operation", ""),
                            "slo_type": action.params.get("slo_type", ""),
                            "target": action.params.get("target", 0),
                        },
                    ))
                return action
            elif action.action_type == "burn_rate_alert":
                return await execute_burn_rate_alert(self.id, self.memory, action)
            elif action.action_type == "recommend_target_adjustment":
                return await execute_target_recommendation(self.id, self.memory, action)
            elif action.action_type == "slo_risk_warning":
                return await execute_risk_warning(self.id, self.memory, action)
            elif action.action_type == "incident_budget_impact":
                return await execute_incident_budget_impact(self.id, self.memory, action)
            elif action.action_type == "generate_slo_report":
                return await execute_slo_report(self.id, self.memory, action)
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
        except Exception as e:
            logger.exception("Handler execution failed for action %s: %s", action.id, e)
            action.status = "failed"
            action.executed_at = datetime.now(timezone.utc)
            action.result = f"Execution failed: {e}"
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                status="failed",
            )
            return action

    # ------------------------------------------------------------------
    # learn + handle_message
    # ------------------------------------------------------------------

    async def learn(self, actions: list[AgentAction]) -> None:
        """Record actions and track outcomes for future learning."""
        for action in actions:
            await self.memory.append_to_list("actions", {
                "action_id": action.id,
                "action_type": action.action_type,
                "params": action.params,
                "status": action.status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            # Track proposal outcomes for learning
            if action.action_type == "propose_slo" and action.status == "executed":
                track_proposal_outcome(
                    self.memory,
                    proposal={
                        "type": action.params.get("slo_type", ""),
                        "tier": action.params.get("tier", "standard"),
                        "service": action.params.get("service", ""),
                        "operation": action.params.get("operation", ""),
                        "target": action.params.get("target", 0),
                        "headroom_pct": action.params.get("headroom_pct", 0),
                    },
                    outcome="approved",
                )
            elif action.action_type == "propose_slo" and action.status == "denied":
                track_proposal_outcome(
                    self.memory,
                    proposal={
                        "type": action.params.get("slo_type", ""),
                        "tier": action.params.get("tier", "standard"),
                        "service": action.params.get("service", ""),
                        "operation": action.params.get("operation", ""),
                        "target": action.params.get("target", 0),
                        "headroom_pct": action.params.get("headroom_pct", 0),
                    },
                    outcome="rejected",
                )

            # Track SLO breaches for learning
            # A budget under 24 h of history isn't a breach to learn from (#199)
            if action.action_type == "burn_rate_alert" and not action.params.get("warming_up"):
                budget_remaining = float(action.params.get("budget_remaining", 1.0))
                if budget_remaining <= 0:
                    track_slo_breach(
                        self.memory,
                        slo_id=str(action.params.get("slo_id", "")),
                        breach_details={
                            "service": action.params.get("service", ""),
                            "operation": action.params.get("operation", ""),
                            "burn_rate": action.params.get("burn_rate", 0),
                            "budget_remaining": budget_remaining,
                            "slo_created_at": action.params.get("slo_created_at", ""),
                        },
                    )

        # Persist learning data
        await self.memory.save()

    async def _on_budget_zone_changed(self, event: AgentEvent) -> None:
        """Handle BUDGET_ZONE_CHANGED events from Error Budget Agent."""
        await self.memory.append_to_list("event_budget_zones", {
            "source": event.source_agent,
            "data": event.data,
            "timestamp": event.timestamp.isoformat(),
        }, max_items=50)

    async def handle_message(self, message: AgentMessage) -> dict[str, object]:
        """Handle queries from other agents (e.g. asking for the current budget)."""
        if message.query == "budget_status":
            service = str(message.params.get("service", ""))
            slo_id = str(message.params.get("slo_id", ""))

            if slo_id:
                budget = await storage.get_slo_budget(slo_id)
                if budget:
                    return {"status": "ok", "budget": budget.model_dump()}

            if service:
                slos = await storage.list_slos(service_name=service)
                budgets: list[dict[str, object]] = []
                for slo in slos:
                    b = await storage.get_slo_budget(slo.id)
                    if b:
                        budgets.append({
                            "slo_id": slo.id,
                            "slo_name": slo.name,
                            "slo_type": slo.slo_type.value,
                            "target": slo.target,
                            "budget_remaining": b.budget_remaining,
                            "burn_rate": b.burn_rate,
                            "budget_minutes_remaining": b.budget_minutes_remaining,
                            "has_data": b.has_data,
                        })
                return {"status": "ok", "service": service, "budgets": budgets}

        return {"status": "not_found", "error": f"Unknown query: {message.query}"}
