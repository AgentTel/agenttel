"""Cross-service error budget portfolio — aggregates budget health across
services, propagates deployment freezes through dependency graphs, and
suggests budget reallocation strategies."""

from __future__ import annotations

from agenttel_server.platform.slo.windows import burn_or_none

# ---------------------------------------------------------------------------
# Zone/tier weights and thresholds
# ---------------------------------------------------------------------------

TIER_WEIGHTS: dict[str, float] = {
    "critical": 3.0,
    "standard": 1.0,
    "background": 0.5,
}

GRADE_THRESHOLDS: list[tuple[float, str]] = [
    (90.0, "A"),
    (75.0, "B"),
    (60.0, "C"),
    (40.0, "D"),
]
# Below 40 => "F"


# ---------------------------------------------------------------------------
# Portfolio view
# ---------------------------------------------------------------------------


def compute_portfolio_view(
    service_budgets: list[dict],
) -> dict:
    """Compute a cross-service portfolio view of all error budgets.

    Args:
        service_budgets: List of dicts, each with:
            service: str
            tier: str ("critical", "standard", "background")
            budget_remaining: float (0.0-1.0)
            burn_rate: float | None (None without requests in the last hour)
            zone: str ("green", "yellow", "orange", "red")
            slo_count: int

    Returns: dict with:
        total_services: int
        by_zone: dict[str, int] -- count per zone
        by_tier: dict[str, dict] -- per-tier summary (avg_budget, worst_service, count)
        overall_health: str -- "healthy", "at_risk", "critical"
        worst_services: list[dict] -- bottom 3 by budget_remaining
        recommendations: list[str]
    """
    if not service_budgets:
        return {
            "total_services": 0,
            "by_zone": {"green": 0, "yellow": 0, "orange": 0, "red": 0},
            "by_tier": {},
            "overall_health": "healthy",
            "worst_services": [],
            "recommendations": [],
        }

    # --- Count by zone ---
    by_zone: dict[str, int] = {"green": 0, "yellow": 0, "orange": 0, "red": 0}
    for sb in service_budgets:
        zone = str(sb.get("zone", "green"))
        by_zone[zone] = by_zone.get(zone, 0) + 1

    # --- Group by tier ---
    tier_groups: dict[str, list[dict]] = {}
    for sb in service_budgets:
        tier = str(sb.get("tier", "standard"))
        tier_groups.setdefault(tier, []).append(sb)

    by_tier: dict[str, dict] = {}
    for tier, members in tier_groups.items():
        budgets = [float(m.get("budget_remaining", 1.0)) for m in members]
        avg_budget = sum(budgets) / len(budgets) if budgets else 1.0
        worst_idx = budgets.index(min(budgets))
        worst_service = str(members[worst_idx].get("service", "unknown"))
        by_tier[tier] = {
            "avg_budget": round(avg_budget, 4),
            "worst_service": worst_service,
            "count": len(members),
        }

    # --- Overall health ---
    # "critical" if any critical-tier service is in red zone
    # "at_risk" if any service is in orange or red, or >30% are yellow
    # "healthy" otherwise
    critical_tier_services = tier_groups.get("critical", [])
    critical_in_red = any(
        str(s.get("zone", "green")) == "red" for s in critical_tier_services
    )

    if critical_in_red:
        overall_health = "critical"
    elif by_zone.get("red", 0) > 0 or by_zone.get("orange", 0) > 0 or len(service_budgets) > 0 and (
        by_zone.get("yellow", 0) / len(service_budgets) > 0.3
    ):
        overall_health = "at_risk"
    else:
        overall_health = "healthy"

    # --- Worst services (bottom 3 by budget_remaining) ---
    sorted_services = sorted(
        service_budgets,
        key=lambda s: float(s.get("budget_remaining", 1.0)),
    )
    worst_services = [
        {
            "service": str(s.get("service", "")),
            "tier": str(s.get("tier", "standard")),
            "budget_remaining": float(s.get("budget_remaining", 1.0)),
            "burn_rate": burn_or_none(s.get("burn_rate")),
            "zone": str(s.get("zone", "green")),
        }
        for s in sorted_services[:3]
    ]

    # --- Recommendations ---
    recommendations: list[str] = []
    if by_zone.get("red", 0) > 0:
        red_svcs = [
            str(s.get("service", ""))
            for s in service_budgets
            if str(s.get("zone", "")) == "red"
        ]
        recommendations.append(
            "Immediate action required: {} in red zone with "
            "depleted error budgets".format(", ".join(red_svcs))
        )
    if by_zone.get("orange", 0) > 0:
        orange_svcs = [
            str(s.get("service", ""))
            for s in service_budgets
            if str(s.get("zone", "")) == "orange"
        ]
        recommendations.append(
            "Monitor closely: {} in orange zone, restrict to bug "
            "fixes only".format(", ".join(orange_svcs))
        )
    if critical_in_red:
        recommendations.append(
            "Critical-tier service in red zone -- escalate to SRE leadership"
        )
    if overall_health == "healthy" and not recommendations:
        recommendations.append(
            "All services healthy -- no action required"
        )

    return {
        "total_services": len(service_budgets),
        "by_zone": by_zone,
        "by_tier": by_tier,
        "overall_health": overall_health,
        "worst_services": worst_services,
        "recommendations": recommendations,
    }


# ---------------------------------------------------------------------------
# Freeze propagation
# ---------------------------------------------------------------------------


def propagate_freeze(
    frozen_service: str,
    dependencies: list[dict],
    service_budgets: list[dict],
) -> dict:
    """Compute which services should also be frozen due to dependencies.

    When a service is frozen, its upstream dependents may need warnings
    (they can't deploy if their dependency is frozen).

    Args:
        frozen_service: Service name that's being frozen
        dependencies: List of {source, target} dicts
        service_budgets: List of service budget dicts (for context)

    Returns: dict with:
        frozen_service: str
        upstream_warnings: list[dict] -- services that depend on frozen service
        downstream_at_risk: list[dict] -- frozen service's own dependencies
            that are also red/orange
        total_affected: int
        recommendation: str
    """
    # Build a budget lookup
    budget_lookup: dict[str, dict] = {}
    for sb in service_budgets:
        svc = str(sb.get("service", ""))
        budget_lookup[svc] = sb

    # Find upstream dependents (services that call frozen_service)
    upstream_warnings: list[dict] = []
    seen_upstream: set[str] = set()
    for dep in dependencies:
        source = str(dep.get("source", ""))
        target = str(dep.get("target", ""))
        if target == frozen_service and source not in seen_upstream:
            seen_upstream.add(source)
            svc_budget = budget_lookup.get(source, {})
            upstream_warnings.append({
                "service": source,
                "tier": str(svc_budget.get("tier", "standard")),
                "budget_remaining": float(svc_budget.get("budget_remaining", 1.0)),
                "warning": (
                    f"{source} depends on {frozen_service} which is frozen -- "
                    "deployments may be blocked"
                ),
            })

    # Propagate transitively: if A->B->C and C is frozen, B is warned,
    # then find services that depend on B (i.e., A)
    wave = list(seen_upstream)
    while wave:
        next_wave: list[str] = []
        for warned_svc in wave:
            for dep in dependencies:
                source = str(dep.get("source", ""))
                target = str(dep.get("target", ""))
                if target == warned_svc and source not in seen_upstream:
                    seen_upstream.add(source)
                    svc_budget = budget_lookup.get(source, {})
                    upstream_warnings.append({
                        "service": source,
                        "tier": str(svc_budget.get("tier", "standard")),
                        "budget_remaining": float(
                            svc_budget.get("budget_remaining", 1.0)
                        ),
                        "warning": (
                            f"{source} transitively depends on frozen service {frozen_service} "
                            f"via {warned_svc}"
                        ),
                    })
                    next_wave.append(source)
        wave = next_wave

    # Find downstream dependencies of the frozen service that are at risk
    downstream_at_risk: list[dict] = []
    seen_downstream: set[str] = set()
    for dep in dependencies:
        source = str(dep.get("source", ""))
        target = str(dep.get("target", ""))
        if source == frozen_service and target not in seen_downstream:
            seen_downstream.add(target)
            svc_budget = budget_lookup.get(target, {})
            zone = str(svc_budget.get("zone", "green"))
            if zone in ("red", "orange"):
                downstream_at_risk.append({
                    "service": target,
                    "zone": zone,
                    "budget_remaining": float(
                        svc_budget.get("budget_remaining", 1.0)
                    ),
                    "warning": (
                        f"{target} is a dependency of frozen service {frozen_service} and is "
                        f"also in {zone} zone"
                    ),
                })

    total_affected = len(upstream_warnings) + len(downstream_at_risk)

    if total_affected == 0:
        recommendation = (
            f"No dependent services affected by freezing {frozen_service}"
        )
    elif downstream_at_risk:
        recommendation = (
            f"Freeze of {frozen_service} affects {len(upstream_warnings)} upstream services and {len(downstream_at_risk)} downstream "
            "services are also at risk -- consider coordinated freeze"
        )
    else:
        recommendation = (
            f"Notify {len(upstream_warnings)} upstream services that depend on frozen service "
            f"{frozen_service}"
        )

    return {
        "frozen_service": frozen_service,
        "upstream_warnings": upstream_warnings,
        "downstream_at_risk": downstream_at_risk,
        "total_affected": total_affected,
        "recommendation": recommendation,
    }


# ---------------------------------------------------------------------------
# Budget reallocation suggestions
# ---------------------------------------------------------------------------


def suggest_budget_reallocation(
    service_budgets: list[dict],
) -> list[dict]:
    """Suggest error budget reallocation across services.

    Services with excess budget (green, burn_rate < 0.5) could accept more
    risk. Services near exhaustion need relief.

    Returns: list of dict with:
        from_service: str
        to_service: str
        reason: str
        priority: str ("high", "medium", "low")
    """
    if not service_budgets:
        return []

    # Identify donors: green zone with low burn rate
    donors: list[dict] = []
    # Identify recipients: red or orange zone needing relief
    recipients: list[dict] = []

    for sb in service_budgets:
        zone = str(sb.get("zone", "green"))
        burn_rate = burn_or_none(sb.get("burn_rate"))
        if zone == "green" and burn_rate is not None and burn_rate < 0.5:
            donors.append(sb)
        elif zone in ("red", "orange"):
            recipients.append(sb)

    if not donors or not recipients:
        return []

    # Sort recipients by budget_remaining ascending (worst first)
    recipients.sort(key=lambda s: float(s.get("budget_remaining", 1.0)))
    # Sort donors by budget_remaining descending (most excess first)
    donors.sort(
        key=lambda s: float(s.get("budget_remaining", 1.0)), reverse=True
    )

    suggestions: list[dict] = []
    for recipient in recipients:
        recipient_svc = str(recipient.get("service", ""))
        recipient_tier = str(recipient.get("tier", "standard"))
        recipient_zone = str(recipient.get("zone", "orange"))
        recipient_remaining = float(recipient.get("budget_remaining", 0.0))

        # Determine priority based on recipient tier and zone
        if recipient_tier == "critical" or recipient_zone == "red":
            priority = "high"
        elif recipient_zone == "orange":
            priority = "medium"
        else:
            priority = "low"

        for donor in donors:
            donor_svc = str(donor.get("service", ""))
            if donor_svc == recipient_svc:
                continue
            donor_remaining = float(donor.get("budget_remaining", 1.0))
            suggestions.append({
                "from_service": donor_svc,
                "to_service": recipient_svc,
                "reason": (
                    "{} has excess budget ({:.0f}% remaining, burn rate "
                    "{:.2f}x) that could offset {}'s depleted budget "
                    "({:.0f}% remaining) through relaxed SLO targets".format(
                        donor_svc,
                        donor_remaining * 100,
                        float(donor.get("burn_rate", 0.0)),
                        recipient_svc,
                        recipient_remaining * 100,
                    )
                ),
                "priority": priority,
            })
            break  # One donor per recipient

    return suggestions


# ---------------------------------------------------------------------------
# Fleet health score
# ---------------------------------------------------------------------------


def compute_fleet_health_score(
    service_budgets: list[dict],
) -> dict:
    """Compute an aggregate fleet health score (0-100).

    Weighted by tier: critical services count 3x, standard 1x, background 0.5x.

    Returns: dict with:
        score: float (0-100)
        grade: str (A/B/C/D/F)
        contributing_factors: list[str]
    """
    if not service_budgets:
        return {
            "score": 100.0,
            "grade": "A",
            "contributing_factors": ["No services to evaluate"],
        }

    total_weight = 0.0
    weighted_score = 0.0
    factors: list[str] = []

    for sb in service_budgets:
        tier = str(sb.get("tier", "standard"))
        budget_remaining = float(sb.get("budget_remaining", 1.0))
        service = str(sb.get("service", "unknown"))
        zone = str(sb.get("zone", "green"))

        weight = TIER_WEIGHTS.get(tier, 1.0)
        total_weight += weight

        # Score per service: budget_remaining * 100, clamped to 0-100
        svc_score = max(0.0, min(100.0, budget_remaining * 100.0))
        weighted_score += svc_score * weight

        # Note contributing factors for non-green services
        if zone == "red":
            factors.append(
                f"{service} ({tier} tier) is in red zone with {budget_remaining * 100:.0f}% budget "
                "remaining"
            )
        elif zone == "orange":
            factors.append(
                f"{service} ({tier} tier) is in orange zone with {budget_remaining * 100:.0f}% budget "
                "remaining"
            )
        elif zone == "yellow":
            factors.append(
                f"{service} ({tier} tier) is in yellow zone with {budget_remaining * 100:.0f}% budget "
                "remaining"
            )

    score = round(weighted_score / total_weight, 2) if total_weight > 0 else 100.0

    # Determine letter grade
    grade = "F"
    for threshold, letter in GRADE_THRESHOLDS:
        if score >= threshold:
            grade = letter
            break

    if not factors:
        factors.append("All services are in green zone")

    return {
        "score": score,
        "grade": grade,
        "contributing_factors": factors,
    }
