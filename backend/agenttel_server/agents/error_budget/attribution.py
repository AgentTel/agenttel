"""Burn attribution — pure-Python analysis that attributes error budget
consumption to specific operations, deployments, and incidents."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Operation-level attribution
# ---------------------------------------------------------------------------


def attribute_burn_to_operations(
    slo_budgets: list[dict[str, object]],
    operation_metrics: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Break down budget consumption per operation for each SLO.

    For each SLO, finds the operations that belong to its service and
    computes each operation's proportional contribution to the overall
    error rate (and thus budget burn).

    Args:
        slo_budgets: List of dicts, each with at minimum ``slo_id``,
            ``slo_name``, ``service``, ``burn_rate``.
        operation_metrics: List of dicts, each with ``service``,
            ``operation``, ``error_rate``, and optionally ``throughput_rpm``.

    Returns:
        List of attribution dicts per SLO, each containing
        ``top_burner``, ``burn_contribution_pct``, and per-operation
        breakdown in ``operations``.
    """
    # Index operations by service
    ops_by_service: dict[str, list[dict[str, object]]] = {}
    for op in operation_metrics:
        svc = str(op.get("service", ""))
        ops_by_service.setdefault(svc, []).append(op)

    results: list[dict[str, object]] = []

    for budget in slo_budgets:
        slo_service = str(budget.get("service", ""))
        slo_id = str(budget.get("slo_id", ""))
        slo_name = str(budget.get("slo_name", ""))

        ops = ops_by_service.get(slo_service, [])
        if not ops:
            results.append({
                "slo_id": slo_id,
                "slo_name": slo_name,
                "service": slo_service,
                "top_burner": "unknown",
                "burn_contribution_pct": 0.0,
                "operations": [],
            })
            continue

        # Compute weighted contribution: error_rate * throughput gives a
        # proxy for total errors.  Throughput-weighted error contribution
        # is more meaningful than raw error rate alone.
        weighted: list[dict[str, object]] = []
        total_weighted_errors = 0.0

        for op in ops:
            error_rate = float(op.get("error_rate", 0.0))
            throughput = float(op.get("throughput_rpm", 1.0))
            weighted_errors = error_rate * max(throughput, 1.0)
            total_weighted_errors += weighted_errors
            weighted.append({
                "operation": str(op.get("operation", "")),
                "error_rate": round(error_rate, 6),
                "weighted_errors": weighted_errors,
            })

        # Convert to percentages
        op_results: list[dict[str, object]] = []
        for w in weighted:
            pct = (
                (float(w["weighted_errors"]) / total_weighted_errors * 100.0)
                if total_weighted_errors > 0
                else 0.0
            )
            op_results.append({
                "operation": w["operation"],
                "error_rate": w["error_rate"],
                "contribution_pct": round(pct, 2),
            })

        # Sort by contribution descending
        op_results.sort(key=lambda x: float(x["contribution_pct"]), reverse=True)

        top_burner = str(op_results[0]["operation"]) if op_results else "unknown"
        top_pct = float(op_results[0]["contribution_pct"]) if op_results else 0.0

        results.append({
            "slo_id": slo_id,
            "slo_name": slo_name,
            "service": slo_service,
            "top_burner": top_burner,
            "burn_contribution_pct": top_pct,
            "operations": op_results,
        })

    return results


# ---------------------------------------------------------------------------
# Deploy correlation
# ---------------------------------------------------------------------------


def build_attribution_treemap(
    attributions: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Reshape attribution data into treemap-compatible format.

    Computes ``burn_share`` (0-1) for each operation based on its
    ``burn_contribution`` relative to the total burn across all operations.

    Args:
        attributions: List of dicts, each with at minimum ``service``,
            ``operation``, ``burn_contribution``, ``burn_rate``, ``error_rate``.

    Returns:
        List of treemap nodes sorted by ``burn_share`` descending, each with
        ``service``, ``operation``, ``burn_share``, ``burn_rate``, ``error_rate``.
        Returns empty list when total burn is zero or negative.
    """
    total_burn = sum(float(a.get("burn_contribution", 0) or 0) for a in attributions)
    if total_burn <= 0:
        return []

    nodes: list[dict[str, object]] = []
    for a in attributions:
        burn_contribution = float(a.get("burn_contribution", 0) or 0)
        burn_share = round(burn_contribution / total_burn, 4)
        nodes.append({
            "service": a.get("service", ""),
            "operation": a.get("operation", ""),
            "burn_share": burn_share,
            "burn_rate": a.get("burn_rate", 0),
            "error_rate": a.get("error_rate", 0),
        })

    nodes.sort(key=lambda n: float(n.get("burn_share", 0)), reverse=True)
    return nodes


def correlate_burn_with_deploys(
    burn_rate_history: list[dict[str, object]],
    deploy_events: list[dict[str, object]],
    window_minutes: int = 60,
) -> list[dict[str, object]]:
    """Correlate burn rate spikes with recent deployment events.

    For each deployment, computes the average burn rate in the window
    before and after the deploy.  If burn rate increases by more than
    50% after deployment, the deploy is flagged as a likely cause of
    budget burn.

    Args:
        burn_rate_history: Chronological list of
            ``{"burn_rate": float, "timestamp": str}`` samples.
        deploy_events: List of deploy dicts, each with ``service``,
            ``version``, ``deployed_at`` (ISO-8601).
        window_minutes: How many minutes before/after the deploy to
            compare (default 60).

    Returns:
        List of correlation dicts per deploy event, each containing
        ``burn_rate_before``, ``burn_rate_after``, ``burn_rate_change``,
        ``is_likely_cause``, and ``correlation_confidence``.
    """
    if not burn_rate_history or not deploy_events:
        return []

    def _parse_ts(val: object) -> datetime:
        if isinstance(val, datetime):
            return val
        try:
            return datetime.fromisoformat(str(val))
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)

    # Pre-sort burn history by time
    sorted_burns = sorted(
        burn_rate_history,
        key=lambda e: _parse_ts(e.get("timestamp", "")),
    )

    results: list[dict[str, object]] = []

    for deploy in deploy_events:
        deploy_ts = _parse_ts(deploy.get("timestamp", deploy.get("deployed_at", "")))
        window = timedelta(minutes=window_minutes)

        # Burns before the deploy
        before_rates = [
            float(b.get("burn_rate", 0.0))
            for b in sorted_burns
            if deploy_ts - window <= _parse_ts(b.get("timestamp", "")) < deploy_ts
        ]

        # Burns after the deploy
        after_rates = [
            float(b.get("burn_rate", 0.0))
            for b in sorted_burns
            if deploy_ts <= _parse_ts(b.get("timestamp", "")) <= deploy_ts + window
        ]

        rate_before = (
            sum(before_rates) / len(before_rates) if before_rates else 0.0
        )
        rate_after = (
            sum(after_rates) / len(after_rates) if after_rates else 0.0
        )
        rate_change = rate_after - rate_before

        # A deploy is "likely cause" if burn rate increased > 50%
        if rate_before > 0:
            change_pct = (rate_change / rate_before) * 100.0
            is_likely = change_pct > 50.0
            # Confidence is proportional to the magnitude of change,
            # capped at 1.0
            confidence = min(1.0, abs(change_pct) / 100.0)
        else:
            change_pct = 100.0 if rate_after > 0 else 0.0
            is_likely = rate_after > 0
            confidence = 0.5 if rate_after > 0 else 0.0

        results.append({
            "deploy_service": str(deploy.get("service", "")),
            "deploy_version": str(deploy.get("version", "")),
            "deployed_at": deploy_ts.isoformat(),
            "burn_rate_before": round(rate_before, 4),
            "burn_rate_after": round(rate_after, 4),
            "burn_rate_change": round(rate_change, 4),
            "is_likely_cause": is_likely,
            "correlation_confidence": round(confidence, 4),
        })

    return results


# ---------------------------------------------------------------------------
# Incident correlation
# ---------------------------------------------------------------------------


def correlate_burn_with_incidents(
    burn_rate_history: list[dict[str, object]],
    incidents: list[dict[str, object]],
    window_days: int = 30,
) -> list[dict[str, object]]:
    """Correlate budget burn with active or recent incidents.

    For each incident, computes the average burn rate during the incident
    window (from ``detected_at`` to ``resolved_at`` or now) and compares
    it to the burn rate in the hour before the incident started.

    Args:
        burn_rate_history: Chronological list of
            ``{"burn_rate": float, "timestamp": str}`` samples.
        incidents: List of incident dicts, each with ``incident_id``,
            ``title``, ``service``, ``detected_at``, and optionally
            ``resolved_at`` (ISO-8601).

    Returns:
        List of correlation dicts per incident containing
        ``burn_rate_during``, ``burn_rate_before``,
        ``budget_consumed_during_incident_pct``, and
        ``is_primary_cause``.
    """
    if not burn_rate_history or not incidents:
        return []

    now = datetime.now(timezone.utc)

    def _parse_ts(val: object) -> datetime:
        if isinstance(val, datetime):
            return val
        if val is None:
            return now
        try:
            return datetime.fromisoformat(str(val))
        except (ValueError, TypeError):
            return datetime.min.replace(tzinfo=timezone.utc)

    sorted_burns = sorted(
        burn_rate_history,
        key=lambda e: _parse_ts(e.get("timestamp", "")),
    )

    results: list[dict[str, object]] = []

    for incident in incidents:
        inc_start = _parse_ts(
            incident.get("detected_at")
            or incident.get("timestamp")
            or incident.get("created_at")
            or ""
        )
        inc_end = _parse_ts(incident.get("resolved_at", None))
        if inc_end <= inc_start:
            inc_end = now

        # Burn rates during the incident
        during_rates = [
            float(b.get("burn_rate", 0.0))
            for b in sorted_burns
            if inc_start <= _parse_ts(b.get("timestamp", "")) <= inc_end
        ]

        # Burn rates in the hour before the incident
        pre_window = timedelta(hours=1)
        before_rates = [
            float(b.get("burn_rate", 0.0))
            for b in sorted_burns
            if inc_start - pre_window <= _parse_ts(b.get("timestamp", "")) < inc_start
        ]

        rate_during = (
            sum(during_rates) / len(during_rates) if during_rates else 0.0
        )
        rate_before = (
            sum(before_rates) / len(before_rates) if before_rates else 0.0
        )

        # Estimate budget consumed during the incident.
        # Duration in days * (burn_rate / window_days) approximates fraction consumed.
        duration_days = (inc_end - inc_start).total_seconds() / 86400.0
        budget_consumed_pct = round(rate_during * duration_days / max(window_days, 1) * 100.0, 4)

        # Primary cause: burn rate during incident is > 2x the pre-incident rate
        is_primary = (
            rate_during > rate_before * 2.0 if rate_before > 0 else rate_during > 0
        )

        results.append({
            "incident_id": str(incident.get("incident_id", "")),
            "incident_title": str(incident.get("title", "")),
            "service": str(incident.get("service", "")),
            "budget_consumed_during_incident_pct": budget_consumed_pct,
            "burn_rate_during": round(rate_during, 4),
            "burn_rate_before": round(rate_before, 4),
            "is_primary_cause": is_primary,
        })

    return results
