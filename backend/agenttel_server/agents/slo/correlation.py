"""SLO Agent incident-budget correlation — extracted from SloAgent."""

from __future__ import annotations

from datetime import datetime, timezone

from agenttel_server.platform.slo.windows import burn_or_none


def correlate_incidents_with_budgets(
    incidents: list[dict], budgets: list[dict]
) -> list[dict]:
    """Match active incidents to SLO budgets by service where burn_rate > 1.0."""
    correlations: list[dict] = []

    # Build a lookup of budgets by service_name
    budgets_by_service: dict[str, list[dict]] = {}
    for b in budgets:
        svc = str(b.get("service", ""))
        if svc:
            budgets_by_service.setdefault(svc, []).append(b)

    for inc in incidents:
        svc = str(inc.get("service_name", ""))
        matching_budgets = budgets_by_service.get(svc, [])

        for b in matching_budgets:
            burn_rate = burn_or_none(b.get("burn_rate"))
            if burn_rate is None or burn_rate <= 1.0:  # None: no requests in the last hour
                continue

            budget_remaining = float(b.get("budget_remaining", 1.0))

            # Compute incident duration in hours
            duration_hours = 0.0
            detected_at_str = inc.get("detected_at", "")
            if detected_at_str:
                try:
                    detected_at = datetime.fromisoformat(str(detected_at_str))
                    duration_hours = max(
                        0.0,
                        (datetime.now(timezone.utc) - detected_at).total_seconds() / 3600,
                    )
                except (ValueError, TypeError):
                    pass

            # Budget consumed = excess burn rate * duration as fraction of 30-day window
            window_hours = 30 * 24  # 30-day window
            if duration_hours > 0 and burn_rate > 1.0:
                estimated_consumed = round(
                    min((burn_rate - 1.0) * (duration_hours / window_hours) * 100, 100.0), 1
                )
            else:
                estimated_consumed = round(
                    min((burn_rate - 1.0) / max(burn_rate, 0.01) * 100, 100.0), 1
                )

            correlations.append({
                "incident_id": inc.get("id", ""),
                "incident_title": inc.get("title", ""),
                "incident_severity": inc.get("severity", ""),
                "slo_id": str(b.get("slo_id", "")),
                "slo_name": b.get("slo_name", ""),
                "service": svc,
                "operation": b.get("operation", ""),
                "burn_rate_during_incident": burn_rate,
                "budget_remaining": budget_remaining,
                # The span that budget covers, when it's less than the SLO's window
                **({"budget_span": b["budget_span"]} if b.get("budget_span") else {}),
                "estimated_budget_consumed_pct": estimated_consumed,
            })

    return correlations
