"""SLO Agent compliance report generation — extracted from SloAgent."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.data.storage import storage
from agenttel_server.platform.slo.windows import burn_or_none, measured_over_field

logger = logging.getLogger(__name__)


def meets_target(budget: dict) -> bool:
    """Whether an SLO is meeting its target: budget left over its window, and not burning it
    faster than allowed in the last hour (a quiet hour has no burn to hold against it)."""
    burn = burn_or_none(budget.get("burn_rate"))
    return float(budget.get("budget_remaining", 0)) > 0 and (burn is None or burn <= 1.0)


async def generate_compliance_report(
    memory: AgentMemory,
    budgets: list[dict],
    service: str | None = None,
) -> dict | None:
    """Generate an SLO compliance report from current budget data.

    ``budgets`` are the SLOs to report on. With ``service``, coverage gaps are
    limited to that service too, and the report says which service it covers.
    """
    if not budgets:
        return None

    # A budget still warming up counts neither way: it can't be a breach yet. Nor does one with
    # no data, which is no budget at all.
    with_budget = [b for b in budgets if b.get("budget_remaining") is not None]
    measured = [b for b in with_budget if not b.get("warming_up")]
    total_slos = len(measured)
    slos_meeting_target = sum(1 for b in measured if meets_target(b))
    # None, not 0 %, when every SLO is still warming up: nothing was measured.
    compliance_pct = round(slos_meeting_target / total_slos * 100, 1) if total_slos > 0 else None

    # Per-service breakdown
    services_map: dict[str, list[dict]] = {}
    for b in budgets:
        svc = str(b.get("service", "unknown"))
        services_map.setdefault(svc, []).append(b)

    # Load previous report for trend comparison
    previous_report = memory.get("latest_report")
    prev_service_compliance: dict[str, float] = {}
    if isinstance(previous_report, dict):
        for svc_entry in previous_report.get("service_breakdown", []):
            svc_name = svc_entry.get("service", "")
            if svc_name:
                prev_pct = svc_entry.get("compliance_pct")
                if prev_pct is not None:
                    prev_service_compliance[svc_name] = float(prev_pct)

    service_breakdown: list[dict] = []
    for svc, svc_budgets in sorted(services_map.items()):
        burn_rates = [float(b["burn_rate"]) for b in svc_budgets if b.get("burn_rate") is not None]
        counted = [b for b in svc_budgets if not b.get("warming_up") and b.get("budget_remaining") is not None]
        slo_count = len(counted)
        meeting_count = sum(1 for b in counted if meets_target(b))
        remaining = [float(b["budget_remaining"]) for b in svc_budgets if b.get("budget_remaining") is not None]
        svc_compliance = round(meeting_count / slo_count * 100, 1) if slo_count > 0 else None

        prev_pct = prev_service_compliance.get(svc)
        if prev_pct is not None and svc_compliance is not None:
            trend = (
                "improving"
                if svc_compliance > prev_pct
                else ("degrading" if svc_compliance < prev_pct else "stable")
            )
        else:
            trend = "new"

        service_breakdown.append({
            "service": svc,
            "slo_count": slo_count,
            "meeting_count": meeting_count,
            "compliance_pct": svc_compliance,
            "worst_burn_rate": round(max(burn_rates), 2) if burn_rates else None,
            "avg_budget_remaining": round(
                sum(remaining) / len(remaining), 4
            ) if remaining else None,
            "trend": trend,
        })

    # Top 5 risks: sorted by budget_remaining ascending
    top_risks = sorted(
        measured, key=lambda b: float(b["budget_remaining"])
    )[:5]
    top_risks_out = [
        {
            "slo_id": b.get("slo_id", ""),
            "slo_name": b.get("slo_name", ""),
            "service": b.get("service", ""),
            "operation": b.get("operation", ""),
            "burn_rate": burn_or_none(b.get("burn_rate")),
            "budget_remaining": float(b.get("budget_remaining", 0)),
            # The span that budget covers, when it's less than the SLO's window (left out over the whole)
            **measured_over_field(b["budget_span"] if isinstance(b.get("budget_span"), str) else None),
        }
        for b in top_risks
    ]

    # Coverage gaps
    coverage_gaps: list[dict] = []
    try:
        coverage_map = await storage.get_slo_coverage_map()
        for entry in coverage_map:
            if service and entry.get("service_name") != service:
                continue
            if not entry.get("avail_slo_id") and not entry.get("lat_slo_id"):
                coverage_gaps.append({
                    "service": entry.get("service_name", ""),
                    "operation": entry.get("operation_name", ""),
                    "tier": entry.get("tier", ""),
                    "throughput_rpm": entry.get("throughput_rpm", 0),
                })
    except Exception as e:
        logger.warning("Failed to compute coverage gaps: %s", e, exc_info=True)

    return {
        "total_slos": total_slos,
        "slos_meeting_target": slos_meeting_target,
        "compliance_pct": compliance_pct,
        "service_breakdown": service_breakdown,
        "top_risks": top_risks_out,
        "coverage_gaps": coverage_gaps,
        "service": service,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
