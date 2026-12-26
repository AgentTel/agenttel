"""Aggregated Feed endpoint for Layer 1.

GET /api/feed returns pre-aggregated feed data so the frontend avoids 8+
parallel queries on every feed load.  Data is categorized into:
  - needsDecision: active critical/high incidents + pending approvals
  - worthReviewing: pending SLO proposals + optimization findings
  - handledForYou: recent auto-executed agent actions (last 24h)
  - snapshot: average service health score and grade, service health summary
  - coverageGaps: services/operations without SLO coverage

A card's link is a path in the UI. An incident's is /incidents/<id>, which only an
installed extension serves: a UI follows a link only to a page it has.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Query

from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.response_models import FeedResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.health import health_scorer
from agenttel_server.data.storage import storage
from agenttel_server.models.service import TEST_OPERATION
from agenttel_server.platform.approval import list_requests

logger = logging.getLogger(__name__)

router = APIRouter()


def _is_within_hours(iso_ts: str | datetime, hours: int = 24) -> bool:
    """Check whether a timestamp falls within the last *hours* hours."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    if isinstance(iso_ts, str):
        try:
            dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return False
    else:
        dt = iso_ts
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= cutoff


def _serialize_dt(val: str | datetime | None) -> str | None:
    """Ensure datetimes become ISO strings."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    return val


@router.get(
    "",
    summary="Aggregated feed data",
    description="Returns pre-aggregated feed data for the Layer 1 home experience. "
    "Combines incidents, approvals, proposals, audit actions, health scores, "
    "services, and SLOs into categorized card data.",
    response_model=FeedResponse,
)
async def get_feed(
    hours: int = Query(24, ge=1, le=168, description="Look-back window in hours"),
) -> dict:
    # ------------------------------------------------------------------
    # Fetch all data sources in parallel-safe order
    # ------------------------------------------------------------------
    active_incidents = await storage.list_incidents(status="active")
    mitigated_incidents = await storage.list_incidents(status="mitigated")
    pending_approvals = await list_requests("pending")
    pending_proposals = await storage.list_slo_proposals("pending")
    audit_entries = await audit_logger.list_actions(limit=100)
    services = await storage.list_services()
    all_slos = await storage.list_slos()
    agents = agent_registry.list_all()

    # Health scores (best-effort)
    health_scores: dict = {}
    try:
        health_scores = await health_scorer.compute_all_scores()
    except Exception:
        logger.debug("Failed to compute health scores for feed", exc_info=True)

    # ------------------------------------------------------------------
    # 1. NEEDS YOUR DECISION
    # ------------------------------------------------------------------
    needs_decision: list[dict] = []

    for inc in active_incidents:
        sev = inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity)
        if sev in ("critical", "high"):
            ctx = {}
            if hasattr(inc, "context") and inc.context:
                ctx = inc.context.model_dump() if hasattr(inc.context, "model_dump") else dict(inc.context)
            needs_decision.append({
                "id": f"incident-{inc.id}",
                "type": "incident_active",
                "severity": sev,
                "agent": inc.detected_by,
                "headline": inc.title,
                "service_name": inc.service_name,
                "operation_name": getattr(inc, "operation_name", None),
                "detected_at": _serialize_dt(inc.detected_at),
                "context": ctx,
                "link": f"/incidents/{inc.id}",
            })

    for apr in pending_approvals:
        needs_decision.append({
            "id": f"approval-{apr.id}",
            "type": "pending_approval",
            "severity": apr.risk_level if hasattr(apr, "risk_level") else "medium",
            "agent": apr.agent_id,
            "headline": apr.description if hasattr(apr, "description") else str(apr),
            "reasoning": apr.reasoning if hasattr(apr, "reasoning") else "",
            "created_at": _serialize_dt(apr.created_at),
            "link": "/approvals",
        })

    # ------------------------------------------------------------------
    # 2. WORTH REVIEWING
    # ------------------------------------------------------------------
    worth_reviewing: list[dict] = []

    for prop in pending_proposals:
        worth_reviewing.append({
            "id": f"proposal-{prop.id}",
            "type": "slo_proposal",
            "severity": "info",
            "agent": prop.agent_id if hasattr(prop, "agent_id") else "slo-agent",
            "headline": f"SLO proposal for {prop.service_name} {prop.operation_name}",
            "service_name": prop.service_name,
            "operation_name": prop.operation_name,
            "slo_type": prop.slo_type.value if hasattr(prop.slo_type, "value") else str(prop.slo_type),
            "proposed_target": prop.proposed_target,
            "reasoning": prop.reasoning,
            "created_at": _serialize_dt(prop.created_at),
            "link": "/slos",
        })

    # Medium/low severity incidents
    for inc in active_incidents:
        sev = inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity)
        if sev in ("medium", "low"):
            worth_reviewing.append({
                "id": f"incident-{inc.id}",
                "type": "incident_active",
                "severity": sev,
                "agent": inc.detected_by,
                "headline": inc.title,
                "service_name": inc.service_name,
                "detected_at": _serialize_dt(inc.detected_at),
                "link": "/incidents",
            })

    # Recently mitigated incidents (worth reviewing)
    for inc in mitigated_incidents:
        if _is_within_hours(_serialize_dt(inc.detected_at) or "", hours):
            worth_reviewing.append({
                "id": f"incident-mitigated-{inc.id}",
                "type": "incident_mitigated",
                "severity": "info",
                "agent": inc.detected_by,
                "headline": f"Resolved: {inc.title}",
                "service_name": inc.service_name,
                "detected_at": _serialize_dt(inc.detected_at),
                "resolved_at": _serialize_dt(inc.resolved_at),
                "link": f"/incidents/{inc.id}",
            })

    # ------------------------------------------------------------------
    # 3. HANDLED FOR YOU
    # ------------------------------------------------------------------
    handled_for_you: list[dict] = []

    for entry in audit_entries:
        ts = _serialize_dt(entry.timestamp)
        if entry.status == "executed" and _is_within_hours(ts or "", hours):
            handled_for_you.append({
                "id": f"audit-{entry.id}",
                "type": "agent_action",
                "agent": entry.agent_id,
                "action_type": entry.action_type,
                "headline": entry.description,
                "timestamp": ts,
                "status": entry.status,
            })

    # ------------------------------------------------------------------
    # 4. HEALTH SNAPSHOT
    # ------------------------------------------------------------------
    total_services = len(services)
    healthy_count = 0
    degraded_count = 0
    critical_count = 0
    avg_score = 0.0

    if health_scores:
        scores_list = list(health_scores.values())
        avg_score = sum(
            hs.overall_score if hasattr(hs, "overall_score") else 0
            for hs in scores_list
        ) / len(scores_list) if scores_list else 0.0
        for hs in scores_list:
            status = hs.status if hasattr(hs, "status") else "healthy"
            if status == "healthy":
                healthy_count += 1
            elif status == "critical":
                critical_count += 1
            else:
                degraded_count += 1

    # Grade from score
    if avg_score >= 95:
        grade = "A"
    elif avg_score >= 85:
        grade = "B"
    elif avg_score >= 70:
        grade = "C"
    elif avg_score >= 50:
        grade = "D"
    else:
        grade = "F"

    snapshot = {
        "avg_health_score": round(avg_score, 1),
        "grade": grade,
        "total_services": total_services,
        "healthy": healthy_count,
        "degraded": degraded_count,
        "critical": critical_count,
        "active_incidents": len(active_incidents),
        "active_slos": len(all_slos),
        "pending_approvals": len(pending_approvals),
        "agents_running": len([a for a in agents if a.status.value == "running" if hasattr(a.status, "value")]),
        "agents_total": len(agents),
    }

    # ------------------------------------------------------------------
    # 5. COVERAGE GAPS
    # ------------------------------------------------------------------
    coverage_gaps: list[dict] = []

    # Build set of covered service+operation pairs
    covered_pairs: set[tuple[str, str]] = set()
    for slo in all_slos:
        covered_pairs.add((slo.service_name, slo.operation_name or "*"))

    for svc in services:
        svc_covered = any(pair[0] == svc.name for pair in covered_pairs)
        # Without the Connect page's test span: nothing to cover
        ops = [op for op in getattr(svc, "operations", []) if getattr(op, "name", str(op)) != TEST_OPERATION]
        uncovered_ops = []
        for op in ops:
            op_name = op.name if hasattr(op, "name") else str(op)
            if (svc.name, op_name) not in covered_pairs and (svc.name, "*") not in covered_pairs:
                uncovered_ops.append(op_name)

        if not svc_covered or uncovered_ops:
            coverage_gaps.append({
                "service_name": svc.name,
                "tier": svc.tier if hasattr(svc, "tier") else "standard",
                "has_any_slo": svc_covered,
                "uncovered_operations": uncovered_ops,
                "total_operations": len(ops),
                "link": "/slos" if svc_covered else "/data-sources",
            })

    return {
        "data": {
            "needsDecision": needs_decision,
            "worthReviewing": worth_reviewing,
            "handledForYou": handled_for_you,
            "snapshot": snapshot,
            "coverageGaps": coverage_gaps,
        },
        "error": None,
    }
