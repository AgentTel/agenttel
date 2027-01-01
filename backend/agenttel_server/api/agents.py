"""Agent management endpoints."""

from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from ulid import ULID

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.api.insights_schemas import (
    ErrorBudgetAgentInsights as ErrorBudgetInsightsSchema,
)
from agenttel_server.api.insights_schemas import (
    SloAgentInsights as SloInsightsSchema,
)
from agenttel_server.api.insights_schemas import TargetRecommendationEntry
from agenttel_server.api.schemas import AgentDetailEnvelope, AgentListEnvelope, AgentStatusEnvelope
from agenttel_server.api.slos import proposal_data
from agenttel_server.auth.dependencies import require_operator, require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.benchmarks import get_all_benchmarks
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import (
    AGENT_POLICIES,
    UNKNOWN_POLICY_MESSAGE,
    AgentConfig,
    AgentConfigUpdate,
    AgentExecutionStats,
)
from agenttel_server.models.service import TEST_OPERATION
from agenttel_server.models.slo import (
    AnalyzeServiceRequest,
    SloBudget,
    SloType,
    slo_statement_short,
)
from agenttel_server.platform.context import dry_run
from agenttel_server.platform.policy import saved_agent_config
from agenttel_server.platform.slo.status import at_risk_line
from agenttel_server.platform.slo.windows import coverage_span, measured_over, measured_over_field

logger = logging.getLogger(__name__)


def _budget_span(budget: SloBudget | None, window_days: int) -> dict[str, str]:
    """``budget_span``, how much of its SLO's window ``budget`` covers ("1.1 of 30 days"), for a report's budgets
    as the SLO agent observes them: only when that's less than the window and the budget has data."""
    span = coverage_span(budget.covered_from, window_days, budget.computed_at) if budget and budget.has_data else None
    return {"budget_span": span} if span else {}


async def _load_saved_settings() -> None:
    """Every route here works from the settings the tenant saved. On a failed read it keeps
    the last ones, as the scheduler does (an edit reads them itself, and fails)."""
    try:
        await agent_registry.load_saved_settings()
    except Exception:
        logger.warning("Could not read agent settings; using the last loaded", exc_info=True)


async def _read_shared_breakers() -> None:
    """An agent paused by its breaker reads error here too when another process runs its cycles."""
    await agent_registry.read_shared_breakers()


router = APIRouter(dependencies=[Depends(_load_saved_settings), Depends(_read_shared_breakers)])
_operator = [Depends(require_operator)]


@router.get(
    "",
    response_model=AgentListEnvelope,
    summary="List all agents",
    description="Return all registered AI agents with their current status, "
    "configuration, and recent actions.",
)
async def list_agents() -> dict:
    agents = agent_registry.list_all()
    agent_dicts = [a.model_dump() for a in agents]
    return {"data": agent_dicts, "error": None}


@router.get(
    "/events",
    response_model=dict,
    summary="Get coordinator event log",
    description="Return the coordinator's recent events and subscription map.",
)
async def get_agent_events() -> dict:
    from agenttel_server.agents.coordinator import coordinator
    events = coordinator.recent_events()
    event_list = [{
        "event_type": e.event_type.value,
        "source_agent": e.source_agent,
        "data": e.data,
        "timestamp": e.timestamp.isoformat(),
    } for e in events]
    sub_map = coordinator.subscriptions
    return {"data": {"events": event_list, "subscriptions": sub_map}, "error": None}


@router.get(
    "/insights",
    response_model=dict,
    summary="Aggregated cross-agent insights for a service",
    description="Query all agents for findings relevant to a specific service. "
    "Returns a combined list of insights sorted by severity.",
)
async def get_aggregated_insights(
    service: str | None = None,
) -> dict:
    """Aggregated cross-agent insights for a service.

    Queries each registered agent's memory for service-relevant findings
    and returns a combined, severity-sorted list.
    """
    all_insights: list[dict] = []
    agents = agent_registry.list_all()

    severity_order = {"critical": 0, "high": 1, "warning": 2, "medium": 3, "info": 4, "low": 5}

    for agent_info in agents:
        agent = agent_registry.get(agent_info.id)
        if agent is None or not hasattr(agent, "memory"):
            continue

        agent_id = agent_info.id

        # Agents that describe themselves come first.
        own = agent.service_findings(service)
        if inspect.isawaitable(own):
            own = await own
        if own is not None:
            all_insights.extend(own)
            continue

        # SLO agent: budget warnings
        if agent_id == "slo-agent":
            alerts = agent.memory.get("active_alerts", []) or []
            for alert in (alerts if isinstance(alerts, list) else []):
                if not isinstance(alert, dict):
                    continue
                alert_svc = alert.get("service_name", alert.get("service", ""))
                if service and alert_svc != service:
                    continue
                all_insights.append({
                    "agent": agent_id,
                    "type": "slo_alert",
                    "severity": alert.get("severity", "warning"),
                    "service": alert_svc,
                    "summary": alert.get("message", alert.get("description", "")),
                    "data": alert,
                })

        # Error budget agent: zone warnings, from orange (where its SLO turns at risk) down
        elif agent_id == "error-budget-agent":
            if service:
                from agenttel_server.agents.error_budget.service_budgets import (
                    load_service_budgets,
                    zone_of,
                )

                sb = (await load_service_budgets()).get(service)
                zone = zone_of(agent, sb.min_budget_remaining, service) if sb is not None else None
                if sb is not None and zone in ("orange", "red"):
                    remaining = sb.min_budget_remaining
                    # With the span that budget covers when it's less than its SLO's window, in words and in data
                    all_insights.append({
                        "agent": agent_id,
                        "type": "budget_warning",
                        "severity": "critical" if zone == "red" else "high",
                        "service": service,
                        "summary": f"Error budget at {remaining:.0%}{measured_over(sb.budget_span)} for {service}",
                        "data": {
                            "budget_remaining": remaining, **measured_over_field(sb.budget_span), "burn_rate": sb.max_burn_rate,
                        },
                    })

    # Sort by severity
    all_insights.sort(key=lambda i: severity_order.get(i.get("severity", "info"), 5))

    # Frontend expects data to be AggregatedInsight[] (an array)
    return {
        "data": all_insights,
        "error": None,
    }


# ---------------------------------------------------------------------------
# Capability Discovery (MUST be defined before /{agent_id} to avoid path conflict)
# ---------------------------------------------------------------------------

@router.get(
    "/capabilities",
    summary="List all agent capabilities",
    description="Return capabilities (tools) registered by all agents, grouped by agent.",
)
async def list_all_capabilities() -> dict:
    """List capabilities (tools) registered by all agents, and the tenant's own external servers."""
    from agenttel_server.platform.context import get_tenant_id

    result = []
    for agent_id, tools in capability_registry.tools_by_agent(get_tenant_id(), external=True).items():
        result.append({
            "agent_id": agent_id,
            "agent_name": agent_id.replace("-", " ").title(),
            "tools": [
                {"name": t.name, "description": t.description, "tags": t.tags}
                for t in tools
            ],
        })
    return {"data": result, "error": None}


@router.get(
    "/{agent_id}",
    response_model=AgentDetailEnvelope,
    summary="Get agent details",
    description="Return detailed information for a single agent including its "
    "configuration and recent action history.",
)
async def get_agent(agent_id: str) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
    return {"data": agent.info.model_dump(), "error": None}



SPARKLINE_HOURS = 24


async def _burn_sparklines(slos: list) -> dict[str, list[dict]]:
    """Each SLO's hourly burn rate and rolling budget over the last day, from
    the telemetry store. Empty when the store can't answer (no line, not zero)."""
    from agenttel_server.platform.context import get_tenant_id
    from agenttel_server.platform.slo.reads import budget_series
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    if not slos:
        return {}
    try:
        series = await budget_series(get_tenant_id(), slos, datetime.now(timezone.utc), SPARKLINE_HOURS)
    except TelemetryStoreUnavailableError:
        return {}
    return {slo_id: points for slo_id, points in series.items() if points}

@router.get(
    "/{agent_id}/insights",
    response_model=dict,
    summary="Get agent-specific insights",
    description="Return rich, agent-specific data for the agent detail view. "
    "For the SLO agent: coverage map, proposals, budget health, benchmarks.",
)
async def get_agent_insights(agent_id: str) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    # Agents that describe themselves come first.
    own = await agent.insights()
    if own is not None:
        return {"data": own, "error": None}

    if agent_id == "slo-agent":
        return {"data": await _slo_agent_insights(agent), "error": None}
    elif agent_id == "error-budget-agent":
        return {"data": await _error_budget_agent_insights(agent), "error": None}

    # Generic fallback for other agents
    return {
        "data": {
            "agent": agent.info.model_dump(),
            "summary": {},
        },
        "error": None,
    }


def _coverage_slo(slo_id: str, statement_short: str, budget: SloBudget | None) -> dict:
    """An operation's SLO on the coverage rows. Not measured, or too few requests in its window to
    measure, is "No data": no budget, never a full one."""
    has_data = bool(budget and budget.has_data)
    return {
        "slo_id": slo_id,
        "statement_short": statement_short,
        "has_data": has_data,
        "budget_remaining": budget.budget_remaining if budget and has_data else None,
        "burn_rate": budget.burn_rate if budget and has_data else None,
    }


def _kept_recommendations(entries: list) -> list[dict]:
    """The SLO agent's suggestions as it keeps them, with the notice's title and body for the SLO page's note. An
    entry that isn't a record, or has a field of the wrong type, is left out, so one odd entry fails nothing else."""
    kept = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            TargetRecommendationEntry.model_validate(entry)
        except ValidationError:
            logger.warning("Left out an SLO agent recommendation that doesn't read as one: %s", entry.get("slo_id"))
            continue
        kept.append(entry)
    return kept


async def _slo_agent_insights(agent: object) -> dict:
    """Assemble SLO agent insights: coverage, proposals, budgets, benchmarks."""
    # 1) Coverage map
    coverage_rows = await storage.get_slo_coverage_map()

    # Fetch ALL budgets in a single query — used for both coverage enrichment
    # and the active-SLO budget list below.
    all_budgets = await storage.get_all_slo_budgets()

    # Group coverage by service, enriching with budget data from the dict
    services_map: dict[str, dict] = {}
    for row in coverage_rows:
        svc = row["service_name"]
        if svc not in services_map:
            services_map[svc] = {
                "service_name": svc,
                "tier": row["tier"],
                "operations": [],
            }
        if row["operation_name"] == TEST_OPERATION:  # the Connect page's test span: nothing to cover
            continue

        avail_slo = None
        if row["avail_slo_id"]:
            avail_slo = _coverage_slo(
                row["avail_slo_id"], slo_statement_short(SloType.AVAILABILITY, row["avail_target"], row["avail_target"]),
                all_budgets.get(row["avail_slo_id"]),
            )

        lat_slo = None
        if row["lat_slo_id"]:
            lat_slo = _coverage_slo(
                row["lat_slo_id"], slo_statement_short(SloType.LATENCY, row["lat_target"], row["lat_objective"]),
                all_budgets.get(row["lat_slo_id"]),
            )

        services_map[svc]["operations"].append({
            "name": row["operation_name"],
            "metrics": {
                "latency_p50_ms": row["latency_p50_ms"],
                "latency_p99_ms": row["latency_p99_ms"],
                "error_rate": row["error_rate"],
                "throughput_rpm": row["throughput_rpm"],
            },
            "slos": {
                "availability": avail_slo,
                "latency": lat_slo,
            },
        })

    # Compute coverage percentages
    coverage_list = []
    total_ops = 0
    covered_ops = 0
    for svc_data in services_map.values():
        ops = svc_data["operations"]
        svc_total = len(ops)
        svc_covered = sum(
            1 for op in ops if op["slos"]["availability"] or op["slos"]["latency"]
        )
        svc_data["coverage_pct"] = round(
            (svc_covered / svc_total * 100) if svc_total else 0, 1
        )
        coverage_list.append(svc_data)
        total_ops += svc_total
        covered_ops += svc_covered

    # 2) Pending proposals
    proposals = await storage.list_slo_proposals("pending")
    proposal_dicts = [proposal_data(p) for p in proposals]
    # Convert datetime objects to strings for JSON serialization
    for p in proposal_dicts:
        for key in ("created_at", "observed_share_from"):
            if hasattr(p.get(key), "isoformat"):
                p[key] = p[key].isoformat()
        if hasattr(p.get("slo_type"), "value"):
            p["slo_type"] = p["slo_type"].value

    # 3) Active SLO budgets — reuse the same all_budgets dict (no extra queries)
    all_slos = await storage.list_slos()
    budget_list = []
    budgets_at_risk = 0
    for slo in all_slos:
        budget = all_budgets.get(slo.id)
        entry = {
            "slo_id": slo.id,
            "slo_name": slo.name,
            "service_name": slo.service_name,
            "operation_name": slo.operation_name or "",
            "slo_type": slo.slo_type.value,
            "target": slo.target,
            "objective": slo.objective,
            "threshold_ms": slo.threshold_ms,
            "statement": slo.statement,
            "statement_short": slo.statement_short,
            # No saved budget yet, or too few requests in the window to measure: "No data", not a full budget.
            "budget_remaining": budget.budget_remaining if budget and budget.has_data else None,
            "burn_rate": budget.burn_rate if budget else None,
            "budget_minutes_remaining": budget.budget_minutes_remaining if budget else 0.0,
            "has_data": bool(budget and budget.has_data),
            "covered_from": (
                budget.covered_from.isoformat() if budget and budget.has_data and budget.covered_from else None
            ),
            "warming_up": bool(budget and budget.has_data and budget.warming_up),
        }
        budget_list.append(entry)
        if budget and budget.has_data and budget.budget_remaining <= at_risk_line(budget):
            budgets_at_risk += 1

    # 4) Summary
    total_services = len(services_map)
    summary = {
        "total_services": total_services,
        "total_operations": total_ops,
        "covered_operations": covered_ops,
        "uncovered_operations": total_ops - covered_ops,
        "coverage_pct": round(
            (covered_ops / total_ops * 100) if total_ops else 0, 1
        ),
        "active_slos": len(all_slos),
        "pending_proposals": len(proposals),
        "budgets_at_risk": budgets_at_risk,
    }

    # 5) Memory-backed insights (alerts, sparklines, recommendations, etc.)
    alerts: list = []
    recommendations: list = []
    incident_correlations: list = []
    latest_report = None
    report_history: list = []

    if hasattr(agent, "memory"):
        alerts = agent.memory.get("active_alerts", []) or []
        recommendations = _kept_recommendations(agent.memory.get("recommendations", []) or [])
        incident_correlations = agent.memory.get("incident_correlations", []) or []
        latest_report = agent.memory.get("latest_report")
        report_history = agent.memory.get("report_history", []) or []

    # Burn sparklines: the last 24 hours in 15-minute buckets, per SLO
    burn_sparklines = await _burn_sparklines(all_slos)

    result = {
        "agent": agent.info.model_dump(),
        "summary": summary,
        "coverage": coverage_list,
        "proposals": proposal_dicts,
        "budgets": budget_list,
        "benchmarks": get_all_benchmarks(),
        "alerts": alerts,
        "burn_sparklines": burn_sparklines,
        "recommendations": recommendations,
        "incident_correlations": incident_correlations,
        "latest_report": latest_report,
        "report_history": report_history,
    }
    return SloInsightsSchema(**result).model_dump()










async def _error_budget_agent_insights(agent: object) -> dict:
    """Error Budget Agent insights: service zones, freezes, budget health,
    burn rate trends, freeze history, deploy/incident correlations, and zone transitions."""
    actions: list = []
    budget_snapshots: list = []
    burn_rate_trends: dict[str, list] = {}
    freeze_history: dict[str, list] = {}
    deploy_correlations: list = []
    incident_correlations: list = []
    zone_transitions: list = []

    if hasattr(agent, "memory"):
        actions = agent.memory.get("actions", []) or []
        budget_snapshots = agent.memory.get("budget_snapshots", []) or []

    # Per-service budgets from the measured SLO budgets. Budgets in this
    # response are percentages (0-100), as the Error Budget pages read them
    # (the SLO API's are fractions). Services whose SLOs saw no requests are
    # left out: they have no budget, not a full one. Services still warming up
    # (under 24 h of history) have no zone yet: they're listed apart. One whose
    # budget still warming up holds its deploys (a critical burn alert firing,
    # or spent) is listed in warming_up_holds too, where that hold is its answer.
    from agenttel_server.agents.error_budget.policy import deploy_headline
    from agenttel_server.agents.error_budget.service_budgets import (
        active_freezes,
        service_burn_history,
        summarize,
        warming_up_holds,
        warming_up_services,
        zone_of,
    )
    from agenttel_server.platform.context import get_tenant_id
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    all_slos = await storage.list_slos()
    all_budgets = await storage.get_all_slo_budgets()
    by_service = summarize(all_slos, all_budgets)
    warming = sorted(warming_up_services(all_slos, all_budgets))

    def zone_fn(budget_remaining: float, service: str) -> str:
        # The agent's own classifier, so a service's threshold overrides apply here too
        return zone_of(agent, budget_remaining, service)

    def _pct(fraction: float | None) -> float | None:
        return None if fraction is None else round(fraction * 100, 2)

    zone_counts = {"green": 0, "yellow": 0, "orange": 0, "red": 0}
    freezes = await active_freezes()
    lifts_by_itself = {str(f["service"]): bool(f["lifts_by_itself"]) for f in freezes}
    service_budgets: dict[str, dict] = {}
    for svc, sb in by_service.items():
        zone = zone_fn(sb.min_budget_remaining, svc)
        zone_counts[zone] = zone_counts.get(zone, 0) + 1
        service_budgets[svc] = {
            "service": svc,
            "slo_count": sb.slo_count,
            "min_budget_remaining": _pct(sb.min_budget_remaining),
            "avg_budget_remaining": _pct(sb.avg_budget_remaining),
            "max_burn_rate": sb.max_burn_rate,
            "zone": zone,
            "is_frozen": svc in lifts_by_itself,
            "headline": deploy_headline(svc, zone, frozen=svc in lifts_by_itself),
            "freeze_lifts_by_itself": lifts_by_itself.get(svc),
            "covered_from": sb.covered_from.isoformat() if sb.covered_from else None,
        }

    at_risk = zone_counts.get("orange", 0) + zone_counts.get("red", 0)

    # Where a budget still warming up holds a service's deploys and that is its answer: not over a freeze
    # on a service with a row, nor over its own red zone, which keep theirs. A frozen service with no row
    # has no answer of its own here, so the hold gives it. A row the hold answers for keeps its zone, and
    # takes the hold's headline. Zones, counts and trends don't change.
    holds: list[dict[str, object]] = []
    for svc, hold in sorted(warming_up_holds(all_slos, all_budgets).items()):
        row = service_budgets.get(svc)
        if row is not None and (row["is_frozen"] or row["zone"] == "red"):
            continue
        headline = deploy_headline(svc, "red")
        if row is not None:
            row["headline"] = headline
        holds.append({
            "service": svc, "slo_id": hold.slo_id, "headline": headline,
            "min_budget_remaining": _pct(hold.budget_remaining),
            "alert_cleared_at": hold.alert_cleared_at.isoformat() if hold.alert_cleared_at else None,
            "requests_to_recover": hold.requests_to_recover, "hours_to_recover": hold.hours_to_recover,
        })

    # Burn rate trends: each service's 5-minute burn and the hour's budget, last day
    measured = [slo for slo in all_slos if slo.service_name in by_service]
    try:
        history = await service_burn_history(get_tenant_id(), measured, datetime.now(timezone.utc))
    except TelemetryStoreUnavailableError:
        history = {}
    for svc, points in history.items():
        # The last 30 five-minute points, as the trend sparklines show
        burn_rate_trends[svc] = [{**p, "budget_remaining": _pct(p["budget_remaining"])} for p in points[-30:]]  # type: ignore[arg-type]

        # Zone transitions along the trend
        prev_zone = None
        for p in points:
            if p["budget_remaining"] is None:
                continue
            cur_zone = zone_fn(float(p["budget_remaining"]), svc)  # type: ignore[arg-type]
            if prev_zone is not None and cur_zone != prev_zone:
                zone_transitions.append({
                    "service": svc,
                    "from_zone": prev_zone,
                    "to_zone": cur_zone,
                    "burn_rate": p["burn_rate"],
                    "budget_remaining": _pct(p["budget_remaining"]),  # type: ignore[arg-type]
                    "timestamp": p["timestamp"],
                })
            prev_zone = cur_zone

    # Freeze history: every freeze active in the last 30 days, the agent's and
    # people's (deploy_freezes), as freeze and lift events.
    for freeze in await storage.list_deploy_freezes_since(datetime.now(timezone.utc) - timedelta(days=30)):
        by_agent = freeze.started_by == "error-budget-agent"
        events = freeze_history.setdefault(freeze.service_name, [])
        events.append({
            "action": "freeze", "event": "freeze_enforced" if by_agent else "manual_freeze",
            "service": freeze.service_name, "reason": freeze.reason, "by": freeze.started_by,
            "timestamp": freeze.started_at.isoformat(),
        })
        if freeze.lifted_at is not None:
            events.append({
                "action": "lift", "event": "freeze_lifted", "service": freeze.service_name,
                "by": freeze.lifted_by, "timestamp": freeze.lifted_at.isoformat(),
            })

    if hasattr(agent, "memory"):
        # Deploy correlations -- prefer correlation results over raw deploy events
        # The agent's reason() method computes correlate_burn_with_deploys() results
        # which have is_likely_cause, correlation_confidence, burn_rate_before/after fields.
        raw_corr_results = agent.memory.get("deploy_correlation_results", [])
        if isinstance(raw_corr_results, list) and raw_corr_results:
            deploy_correlations = raw_corr_results[-20:]
        else:
            # Fallback to raw deploy_events with defaults added
            raw_deploy = agent.memory.get("deploy_events", [])
            if isinstance(raw_deploy, list):
                deploy_correlations = []
                for evt in raw_deploy[-20:]:
                    if not isinstance(evt, dict):
                        continue
                    enriched = dict(evt)
                    if "is_likely_cause" not in enriched:
                        enriched["is_likely_cause"] = False
                    if "correlation_confidence" not in enriched:
                        enriched["correlation_confidence"] = 0
                    deploy_correlations.append(enriched)
            else:
                deploy_correlations = []

        # Incident correlations
        raw_incidents = agent.memory.get("event_incidents", [])
        incident_correlations = raw_incidents[-10:] if isinstance(raw_incidents, list) else []

    audit_entries = await audit_logger.list_actions(agent_id="error-budget-agent", limit=200)

    result = {
        "agent": agent.info.model_dump(),
        "summary": {
            "total_services": len(service_budgets),
            "zone_counts": zone_counts,
            "frozen_services": len(freezes),
            "services_at_risk": at_risk,
            "total_actions": len(audit_entries),
        },
        "service_budgets": list(service_budgets.values()),
        "warming_up_services": warming,
        "warming_up_holds": holds,
        # Every active freeze, with has_budget False for a service with no row above (its only
        # SLO was removed, or it has no measured budget): the row can't offer its Lift freeze.
        "active_freezes": [{**f, "has_budget": f["service"] in service_budgets} for f in freezes],
        "recent_actions": actions[-20:] if isinstance(actions, list) else [],
        "budget_snapshots": budget_snapshots[-10:] if isinstance(budget_snapshots, list) else [],
        "burn_rate_trends": burn_rate_trends,
        "freeze_history": freeze_history,
        "deploy_correlations": deploy_correlations,
        "incident_correlations": incident_correlations,
        "zone_transitions": zone_transitions,
    }
    return ErrorBudgetInsightsSchema(**result).model_dump()


async def _settings_to_edit(agent: BaseAgent) -> AgentConfig:
    """What an edit builds on: the saved row, never this process's copy, which can be older
    than the row (another replica's edit) or empty (a restart). An edit of one field built on
    such a copy replaced all the others, the policy included."""
    return await saved_agent_config(agent.id) or agent.config


async def _save_settings(agent_id: str, config: AgentConfig, user: UserResponse, change: str) -> None:
    """Save the caller's tenant's settings for an agent and audit who changed what."""
    await agent_registry.save_config(agent_id, config, updated_by=user.username)
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type="update_agent_settings",
        description=f"{change} by {user.username}",
        input_data=config.model_dump(),
        person=user.username,
    )


async def _set_enabled(agent_id: str, enabled: bool, user: UserResponse) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
    config = (await _settings_to_edit(agent)).model_copy(update={"enabled": enabled})
    await _save_settings(agent_id, config, user, "Started" if enabled else "Stopped")
    return {"data": {"status": "running" if agent.runs_for_tenant else "stopped"}, "error": None}


@router.post(
    "/{agent_id}/start",
    response_model=AgentStatusEnvelope,
    summary="Start an agent",
    description="Start an agent's autonomous loop for the caller's tenant. The setting is "
    "saved, so it survives restarts. Operator or admin.",
)
async def start_agent(agent_id: str, user: UserResponse = Depends(require_operator)) -> dict:
    return await _set_enabled(agent_id, True, user)


@router.post(
    "/{agent_id}/stop",
    response_model=AgentStatusEnvelope,
    summary="Stop an agent",
    description="Stop an agent's autonomous loop for the caller's tenant until it is started "
    "again, across restarts. Operator or admin.",
)
async def stop_agent(agent_id: str, user: UserResponse = Depends(require_operator)) -> dict:
    return await _set_enabled(agent_id, False, user)


@router.patch(
    "/{agent_id}/config",
    response_model=AgentStatusEnvelope,
    summary="Update agent configuration",
    description="Update an agent's configuration for the caller's tenant: loop interval, "
    "policy (``require-approval``, ``auto-approve``, ``record-only``: keeps running but only "
    "records what it would do; ``disabled`` stops it running), enabled flag and custom "
    "parameters. Any other policy is a 422. "
    "Only the fields sent change; params merge key by key into the existing ones. ``tenant_id`` "
    "in params is a 422. Saved, so it survives restarts. Admin only: this is how much an agent may "
    "do alone. An operator starts and stops an agent with the routes for that.",
)
async def update_config(
    agent_id: str, update: AgentConfigUpdate, user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")
    # Only the fields sent change; params merge key by key, so a screen that
    # edits one setting doesn't reset the others.
    changes = update.model_dump(exclude_unset=True, exclude_none=True)
    changed_fields = sorted(changes)
    saved = await _settings_to_edit(agent)
    params = {**saved.params, **changes.pop("params", {})}
    config = saved.model_copy(update={**changes, "params": params})

    # Validate loop_interval_seconds range
    if config.loop_interval_seconds < 10 or config.loop_interval_seconds > 3600:
        raise HTTPException(
            status_code=422,
            detail="loop_interval_seconds must be between 10 and 3600",
        )
    if config.policy not in AGENT_POLICIES:
        raise HTTPException(status_code=422, detail=UNKNOWN_POLICY_MESSAGE)
    await _save_settings(agent_id, config, user, f"Settings changed ({', '.join(changed_fields)})")
    return {"data": {"updated": True}, "error": None}


@router.post(
    "/{agent_id}/generate-report",
    response_model=dict,
    summary="Generate SLO compliance report",
    description="Immediately generate an SLO compliance report for the SLO agent. "
    "Returns the full report with per-service breakdown, top risks, and coverage gaps. "
    "Operator or admin: it becomes the tenant's latest report.",
    dependencies=_operator,
)
async def generate_report(
    agent_id: str,
    service: str | None = Query(None, description="Only this service's SLOs and coverage gaps"),
) -> dict:
    """Generate the caller's compliance report, optionally for one service.

    A report for one service is returned but not stored: the stored report is
    the tenant-wide one, which the next report compares its trends against.
    """
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    if agent_id != "slo-agent" or not hasattr(agent, "memory"):
        raise HTTPException(
            status_code=400,
            detail=f"Agent {agent_id} does not support report generation",
        )

    # Gather budget data from storage
    all_slos = await storage.list_slos(service_name=service) if service else await storage.list_slos()
    all_budgets = await storage.get_all_slo_budgets()

    budgets_data = []
    for slo in all_slos:
        budget = all_budgets.get(slo.id)
        budgets_data.append({
            "slo_id": slo.id,
            "slo_name": slo.name,
            "service": slo.service_name,
            "operation": slo.operation_name or "",
            "slo_type": slo.slo_type.value,
            "target": slo.target,
            "statement_short": slo.statement_short,
            # No data isn't a full budget: the report counts it neither way. Nor does it count
            # a budget still warming up as failing.
            "budget_remaining": budget.budget_remaining if budget and budget.has_data else None,
            "burn_rate": budget.burn_rate if budget else None,
            "warming_up": bool(budget and budget.has_data and budget.warming_up),
            # How much of its window that budget covers, when it's less: with no data, no figure to cover
            **_budget_span(budget, slo.window_days),
        })

    # Call the standalone report generator
    report = await generate_compliance_report(agent.memory, budgets_data, service=service)

    if report is None:
        raise HTTPException(
            status_code=404,
            detail=f"No SLOs for {service} yet" if service else "No SLOs yet: accept a proposal first",
        )

    if service is None:
        await agent.memory.set("latest_report", report)
        await agent.memory.append_to_list("report_history", report, max_items=10)

    return {"data": report, "error": None}


@router.get(
    "/{agent_id}/logs",
    response_model=dict,
    summary="Get agent log entries",
    description="Return buffered log entries for an agent with optional filtering.",
)
async def get_agent_logs(
    agent_id: str,
    since: str | None = Query(None, description="ISO timestamp to filter from"),
    limit: int = Query(100, ge=1, le=500, description="Max entries to return"),
    level: str = Query("all", description="Log level filter: all, info, warn, error"),
) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    entries = agent.get_logs(since=since, limit=limit)
    if level != "all":
        entries = [e for e in entries if e.level == level]

    total_buffered = agent.log_count()
    return {
        "data": {
            "entries": [e.model_dump() for e in entries],
            "has_more": total_buffered > limit,
            "total_buffered": total_buffered,
        },
        "error": None,
    }


@router.get(
    "/{agent_id}/execution-stats",
    response_model=dict,
    summary="Get agent execution-success / liveness stats",
    description=(
        "Return per-action-type execution-success breakdown (did act() return "
        "without raising) for an agent. This is a LIVENESS signal — a sudden "
        "drop indicates broken agent code, not a regression in decision "
        "quality. Outcome-based decision quality is a separate concern."
    ),
)
async def get_agent_execution_stats(agent_id: str) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    actions = agent.recent_actions_for_tenant()
    total = len(actions)
    successful = sum(1 for a in actions if a.status in ("executed", "approved"))
    overall = round(successful / total * 100, 1) if total > 0 else None

    by_action_type: dict[str, dict[str, object]] = {}
    for a in actions:
        if a.action_type not in by_action_type:
            by_action_type[a.action_type] = {"action_type": a.action_type, "total": 0, "successful": 0}
        by_action_type[a.action_type]["total"] += 1
        if a.status in ("executed", "approved"):
            by_action_type[a.action_type]["successful"] += 1

    for _k, v in by_action_type.items():
        v["success_rate"] = round(v["successful"] / v["total"] * 100, 1) if v["total"] > 0 else 0.0

    stats = AgentExecutionStats(
        agent_id=agent_id,
        overall=overall,
        by_action_type={k: v for k, v in by_action_type.items()},
        total_actions=total,
        successful_actions=successful,
        sample_size_sufficient=total >= 10,
    )
    return {"data": stats.model_dump(), "error": None}


@router.get(
    "/{agent_id}/reasoning/{action_id}",
    response_model=dict,
    summary="Get reasoning trace for an action",
    description="Return the full LLM reasoning trace for a specific action.",
)
async def get_agent_reasoning(agent_id: str, action_id: str) -> dict:
    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    # Check agent memory for reasoning traces
    trace = None
    if hasattr(agent, "memory"):
        traces = agent.memory.get("reasoning_traces", {})
        if isinstance(traces, dict):
            trace = traces.get(action_id)

    if trace is None:
        # No made-up trace: say there is none.
        raise HTTPException(
            status_code=404, detail=f"No reasoning recorded for action {action_id}"
        )

    return {"data": trace if isinstance(trace, dict) else trace, "error": None}


@router.post(
    "/{agent_id}/dry-run",
    response_model=dict,
    summary="Execute a dry-run cycle",
    description="What the agent would decide now, without acting on it: no action, no event, "
    "no audit row, and nothing its next real run would see (no stamp, count or firing alert). "
    "It still measures and saves the latest budgets and health scores, as a run does, and the "
    "screens hear of any anomaly it observes.",
    dependencies=_operator,
)
async def dry_run_agent(agent_id: str) -> dict:
    import time as _time

    agent = agent_registry.get(agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail=f"Agent {agent_id} not found")

    start = _time.monotonic()

    with dry_run():
        observations = await agent.observe()
        obs_count = len(observations) if isinstance(observations, dict) else 0

        proposed_actions = []
        if observations:
            analysis = await agent.reason(observations)
            actions = await agent.decide(analysis)
            for action in actions:
                proposed_actions.append({
                    "action_type": action.action_type,
                    "description": action.description,
                    "would_succeed": True,
                    "estimated_impact": "Dry-run evaluation",
                    "affected_resources": [],
                    "prerequisites_met": True,
                    "missing_prerequisites": [],
                    "params": action.params,
                })

    duration_ms = (_time.monotonic() - start) * 1000

    return {
        "data": {
            "agent_id": agent_id,
            "cycle_duration_ms": round(duration_ms, 1),
            "observations_count": obs_count,
            "proposed_actions": proposed_actions,
        },
        "error": None,
    }


# ── SLO Agent Insights & Analyze Service ──


@router.get(
    "/slo-agent/trends",
    summary="Get SLO Agent trends and recommendations",
    description="Return target adjustments, seasonal patterns, growth trends, and baseline shifts. "
    "(It was served at /slo-agent/insights, which /{agent_id}/insights always answered first, so "
    "the Insights tab got the wrong data.)",
)
async def get_slo_agent_insights(
    category: str | None = None,
    service_name: str | None = None,
) -> dict:
    from agenttel_server.agents.slo.baselines import (
        analyze_baseline_shifts,
        detect_growth_trend,
        detect_seasonal_patterns,
        exclude_incident_windows,
    )
    from agenttel_server.models.slo import (
        BaselineShiftInsight,
        GrowthTrendInsight,
        SeasonalPatternInsight,
        SloInsightsResponse,
        TargetAdjustmentInsight,
    )
    from agenttel_server.models.telemetry_store import OperationKey
    from agenttel_server.platform.context import get_tenant_id
    from agenttel_server.platform.slo.reads import baseline_histories
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    # Target adjustments: the agent's open recommendations (tighten, or loosen
    # when the target no longer fits), newest per SLO and direction.
    target_adjustments: list[TargetAdjustmentInsight] = []
    from agenttel_server.agents.memory import memory_for

    memory = await memory_for("slo-agent")
    seen: set[tuple[str, str]] = set()
    for rec in reversed(memory.get("recommendations", []) or []):
        if not isinstance(rec, dict) or rec.get("new_target") is None:
            continue
        key = (str(rec.get("slo_id", "")), str(rec.get("direction", "")))
        if key in seen or (service_name and rec.get("service") != service_name):
            continue
        seen.add(key)
        change = abs(float(rec.get("change_pct", 0) or 0))
        target_adjustments.append(TargetAdjustmentInsight(
            slo_id=key[0],
            service=str(rec.get("service", "")),
            operation=str(rec.get("operation", "")),
            slo_type=str(rec.get("slo_type", "")),
            current_target=float(rec.get("old_target", rec.get("current_target", 0)) or 0),
            recommended_target=float(rec["new_target"]),
            direction=key[1],
            reasoning=str(rec.get("reasoning", "")),
            # A bigger, week-long shift is a surer signal; capped below certainty.
            confidence=round(min(0.95, 0.5 + change / 100), 2),
            evidence={"change_pct": rec.get("change_pct", 0), "created_at": rec.get("created_at", "")},
        ))

    # Insights from 14 days of hourly SLI readings per operation
    seasonal_patterns: list[SeasonalPatternInsight] = []
    growth_trends: list[GrowthTrendInsight] = []
    baseline_shifts: list[BaselineShiftInsight] = []

    from agenttel_server.data.query import query_engine
    try:
        services = await query_engine.list_services()
    except Exception:
        services = []
    keys: list[OperationKey] = []
    for svc in services:
        if service_name and svc.name != service_name:
            continue
        try:
            ops = await query_engine.get_operations(svc.name)
        except Exception:
            ops = []
        keys.extend(OperationKey(svc.name, (op.name if hasattr(op, "name") else str(op)) or None) for op in ops)
    try:
        histories = await baseline_histories(get_tenant_id(), keys, datetime.now(timezone.utc)) if keys else {}
    except TelemetryStoreUnavailableError:
        histories = {}

    raw_shifts = analyze_baseline_shifts({(k.service_name, k.operation_name): h for k, h in histories.items()})
    for shift in raw_shifts:
        baseline_shifts.append(BaselineShiftInsight(
            service=shift.get("service", ""),
            operation=shift.get("operation", ""),
            metric=shift.get("metric", ""),
            previous_avg=float(shift.get("previous_avg", 0)),
            current_avg=float(shift.get("current_avg", 0)),
            change_pct=float(shift.get("change_pct", 0)),
            direction=shift.get("direction", ""),
            reasoning=shift.get("reasoning", ""),
            detected_at=datetime.now(timezone.utc),
        ))

    for key, history in histories.items():
        if len(history) < 10:
            continue
        op_name = key.operation_name or ""
        clean = exclude_incident_windows(history, [])
        trend = detect_growth_trend(clean)
        if trend.get("is_growing"):
            growth_trends.append(GrowthTrendInsight(
                service=key.service_name,
                operation=op_name,
                is_growing=True,
                growth_rate_pct_monthly=round(float(trend["growth_rate_pct_per_week"]) * 30 / 7, 2),
                current_throughput_rpm=float(trend["current"]),
                projected_throughput_rpm_30d=float(trend["projected_30d"]),
                impact_description=str(trend["details"]),
                confidence=0.5,
            ))

        seasonal = detect_seasonal_patterns(clean)
        if seasonal.get("has_daily_pattern") or seasonal.get("has_weekly_pattern"):
            seasonal_patterns.append(SeasonalPatternInsight(
                service=key.service_name,
                operation=op_name,
                has_daily_pattern=bool(seasonal.get("has_daily_pattern")),
                has_weekly_pattern=bool(seasonal.get("has_weekly_pattern")),
                daily_peak_hours_utc=seasonal["peak_hours"] or None,
                impact_description=str(seasonal["details"]),
                suggested_action="",
                reasoning=str(seasonal["details"]),
            ))

    response = SloInsightsResponse(
        target_adjustments=target_adjustments,
        seasonal_patterns=seasonal_patterns,
        growth_trends=growth_trends,
        baseline_shifts=baseline_shifts,
    )

    # Filter by category if specified
    if category:
        data = response.model_dump()
        if category in data:
            return {"data": {category: data[category]}, "error": None}
        return {"data": {}, "error": None}

    return {"data": response.model_dump(), "error": None}


@router.post(
    "/slo-agent/analyze-service",
    status_code=202,
    summary="Analyze a service for SLO opportunities",
    description="Queue an async analysis cycle scoped to a specific service.",
    dependencies=_operator,
)
async def analyze_service(body: AnalyzeServiceRequest) -> dict:
    from agenttel_server.data.query import query_engine

    # Verify service exists
    try:
        services = await query_engine.list_services()
        service_names = [s.name for s in services]
    except Exception:
        service_names = []

    if body.service_name not in service_names:
        raise HTTPException(status_code=404, detail=f"Service '{body.service_name}' not found")

    task_id = str(ULID())

    # Queue analysis as background task

    async def _run_analysis() -> None:
        agent = agent_registry.get("slo-agent")
        if agent is None:
            return
        try:
            await agent.run_cycle()
        except Exception as e:
            logger.warning("Analyze-service background task failed: %s", e)

    asyncio.create_task(_run_analysis())

    return {
        "data": {
            "task_id": task_id,
            "status": "queued",
            "message": f"Analysis queued for service '{body.service_name}'",
            "estimated_duration_seconds": 30,
        },
        "error": None,
    }






















# =========================================================================
# ERROR BUDGET AGENT — Enhanced endpoints
# =========================================================================


@router.get(
    "/error-budget-agent/freeze-status",
    summary="Error Budget freeze status",
)
async def error_budget_freeze_status() -> dict:
    from agenttel_server.agents.error_budget.service_budgets import active_freezes

    return {"data": {"active_freezes": await active_freezes()}, "error": None}


@router.post(
    "/error-budget-agent/services/{service}/freeze",
    summary="Freeze deployments for service",
)
async def freeze_service(service: str, user: UserResponse = Depends(require_operator)) -> dict:
    from agenttel_server.api.error_budget import manual_freeze

    return await manual_freeze(service, user.username)


@router.post(
    "/error-budget-agent/services/{service}/unfreeze",
    summary="Unfreeze deployments for service",
)
async def unfreeze_service(service: str, user: UserResponse = Depends(require_operator)) -> dict:
    from agenttel_server.api.error_budget import manual_unfreeze

    return await manual_unfreeze(service, user.username)


















@router.get(
    "/{agent_id}/capabilities",
    summary="List capabilities for a specific agent",
    description="Return capabilities (tools) registered by a specific agent.",
)
async def get_agent_capabilities(agent_id: str) -> dict:
    """List capabilities (tools) registered by a specific agent."""
    from agenttel_server.platform.context import get_tenant_id

    tools = capability_registry.get_tools(agent_id=agent_id, tenant_id=get_tenant_id())
    if not tools:
        raise HTTPException(status_code=404, detail=f"No capabilities found for agent '{agent_id}'")
    return {
        "data": {
            "agent_id": agent_id,
            "tools": [
                {
                    "name": t.name,
                    "description": t.description,
                    "tags": t.tags,
                }
                for t in tools
            ],
        },
        "error": None,
    }
