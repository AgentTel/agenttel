"""Tests for Error Budget Agent intelligence modules — forecasting,
attribution, and graduated policy.

Tests are pure-Python (no storage, no LLM, no async needed for the module
functions themselves).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget.attribution import (
    attribute_burn_to_operations,
    correlate_burn_with_deploys,
    correlate_burn_with_incidents,
)
from agenttel_server.agents.error_budget.forecasting import (
    compute_recovery_scenario,
    detect_burn_trend,
    forecast_exhaustion,
)
from agenttel_server.agents.error_budget.policy import (
    DEPLOYMENT_POLICIES,
    compute_dependency_freeze_impact,
    evaluate_exception_request,
    get_deployment_policy,
)

# ===================================================================
# forecasting.py — forecast_exhaustion
# ===================================================================


class TestForecastExhaustion:
    def test_zero_burn_rate_returns_infinity(self):
        result = forecast_exhaustion(0.5, 0.0, 30)
        assert result["days_until_exhaustion"] == float("inf")
        assert result["is_critical"] is False
        assert result["exhaustion_date"] is None

    def test_negative_burn_rate_returns_infinity(self):
        result = forecast_exhaustion(0.5, -1.0, 30)
        assert result["days_until_exhaustion"] == float("inf")
        assert result["is_critical"] is False

    def test_already_exhausted(self):
        result = forecast_exhaustion(0.0, 2.0, 30)
        assert result["days_until_exhaustion"] == 0.0
        assert result["is_critical"] is True
        assert result["exhaustion_date"] is not None

    def test_a_full_budget_at_a_burn_over_1_still_runs_out(self):
        result = forecast_exhaustion(1.0, 48.0, 30)
        assert result["hours_until_exhaustion"] == pytest.approx(15.0, abs=0.01)
        assert result["is_critical"] is True

    def test_a_burn_of_1x_or_under_never_runs_out(self):
        # The window rolls: a steady burn b settles at 1 - b left.
        for burn in (1.0, 0.57):
            result = forecast_exhaustion(0.5, burn, 30)
            assert result["days_until_exhaustion"] == float("inf")
            assert result["exhaustion_date"] is None
            assert result["is_critical"] is False
            assert "doesn't run out" in result["summary"]

    def test_just_over_1x_runs_out(self):
        # 0.5 of the budget drains at 2 less the 0.5 rolling off: 0.5 x 30 / 1.5 = 10 days
        result = forecast_exhaustion(0.5, 2.0, 30)
        assert result["days_until_exhaustion"] == pytest.approx(10.0, rel=0.01)
        assert result["is_critical"] is False

    def test_a_spent_budget_at_a_low_burn_is_spent(self):
        assert forecast_exhaustion(0.0, 0.5, 30)["days_until_exhaustion"] == 0.0

    def test_high_burn_rate_critical(self):
        # burn_rate=10.0, budget=5%, window=30
        # consumed_per_day = 10/30 = 0.333, days = 0.05/0.333 = 0.15
        result = forecast_exhaustion(0.05, 10.0, 30)
        assert result["days_until_exhaustion"] < 2.0
        assert result["is_critical"] is True
        assert "hours" in result["summary"]

    def test_moderate_burn_rate(self):
        # burn_rate=2.0, budget=30%, window=30
        # 0.3 x 30 / (2 - 0.7) = 6.92 days
        result = forecast_exhaustion(0.3, 2.0, 30)
        assert result["days_until_exhaustion"] == pytest.approx(6.92, rel=0.01)
        assert result["is_critical"] is False
        assert "days" in result["summary"]

    def test_exhaustion_date_is_future(self):
        result = forecast_exhaustion(0.5, 2.0, 30)
        if result["exhaustion_date"]:
            exhaust_dt = datetime.fromisoformat(result["exhaustion_date"])
            assert exhaust_dt > datetime.now(timezone.utc)

    def test_summary_hours_for_less_than_one_day(self):
        result = forecast_exhaustion(0.01, 5.0, 30)
        assert "hours" in result["summary"]


# ===================================================================
# forecasting.py — detect_burn_trend
# ===================================================================


class TestDetectBurnTrend:
    def test_empty_history(self):
        result = detect_burn_trend([])
        assert result["trend"] == "stable"
        assert result["current_rate"] == 0.0

    def test_single_entry(self):
        now = datetime.now(timezone.utc)
        result = detect_burn_trend([
            {"burn_rate": 2.5, "timestamp": now.isoformat()},
        ])
        assert result["current_rate"] == 2.5
        assert result["trend"] in ("stable", "accelerating", "decelerating")

    def test_accelerating_trend(self):
        now = datetime.now(timezone.utc)
        history = [
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=6)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=3)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=1)).isoformat()},
            {"burn_rate": 3.0, "timestamp": now.isoformat()},
        ]
        result = detect_burn_trend(history)
        assert result["trend"] == "accelerating"
        assert result["current_rate"] == 3.0
        assert result["change_pct_1h"] > 0

    def test_decelerating_trend(self):
        now = datetime.now(timezone.utc)
        history = [
            {"burn_rate": 5.0, "timestamp": (now - timedelta(hours=6)).isoformat()},
            {"burn_rate": 4.0, "timestamp": (now - timedelta(hours=3)).isoformat()},
            {"burn_rate": 3.0, "timestamp": (now - timedelta(hours=1)).isoformat()},
            {"burn_rate": 1.0, "timestamp": now.isoformat()},
        ]
        result = detect_burn_trend(history)
        assert result["trend"] == "decelerating"
        assert result["change_pct_1h"] < 0

    def test_stable_trend(self):
        now = datetime.now(timezone.utc)
        history = [
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=6)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=3)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=1)).isoformat()},
            {"burn_rate": 1.05, "timestamp": now.isoformat()},
        ]
        result = detect_burn_trend(history)
        assert result["trend"] == "stable"

    def test_rate_at_various_offsets(self):
        now = datetime.now(timezone.utc)
        history = [
            {"burn_rate": 0.5, "timestamp": (now - timedelta(hours=24)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (now - timedelta(hours=6)).isoformat()},
            {"burn_rate": 1.5, "timestamp": (now - timedelta(hours=1)).isoformat()},
            {"burn_rate": 2.0, "timestamp": now.isoformat()},
        ]
        result = detect_burn_trend(history)
        assert result["rate_1h_ago"] == pytest.approx(1.5, rel=0.01)
        assert result["rate_6h_ago"] == pytest.approx(1.0, rel=0.01)
        assert result["rate_24h_ago"] == pytest.approx(0.5, rel=0.01)


# ===================================================================
# forecasting.py — compute_recovery_scenario
# ===================================================================


class TestComputeRecoveryScenario:
    def test_already_at_target(self):
        result = compute_recovery_scenario(0.5, 2.0, 0.3, 30)
        assert result["is_achievable"] is True
        assert result["recovery_days"] == 0.0
        assert result["burn_rate_reduction_pct"] == 0.0

    def test_recovery_needed(self):
        result = compute_recovery_scenario(0.1, 3.0, 0.5, 30)
        assert result["is_achievable"] is True
        assert result["required_burn_rate"] < 3.0
        assert result["burn_rate_reduction_pct"] > 0
        assert result["recovery_days"] > 0

    def test_zero_remaining_full_recovery(self):
        result = compute_recovery_scenario(0.0, 5.0, 1.0, 30)
        # Need to recover from 0 to 1.0 — requires 0 burn rate for 30 days
        assert result["required_burn_rate"] == 0.0
        assert result["recovery_days"] == 30.0
        assert result["is_achievable"] is True

    def test_recovery_with_zero_burn_rate(self):
        result = compute_recovery_scenario(0.2, 0.0, 0.5, 30)
        # Already at 0 burn; recovery is achievable
        assert result["is_achievable"] is True
        assert result["recovery_days"] > 0

    def test_summary_text(self):
        result = compute_recovery_scenario(0.1, 2.0, 0.3, 30)
        assert "Reduce burn rate" in result["summary"] or "recovery" in result["summary"].lower()


# ===================================================================
# attribution.py — attribute_burn_to_operations
# ===================================================================


class TestAttributeBurnToOperations:
    def test_no_operations(self):
        budgets = [{"slo_id": "slo-1", "slo_name": "Avail", "service": "svc-a"}]
        result = attribute_burn_to_operations(budgets, [])
        assert len(result) == 1
        assert result[0]["top_burner"] == "unknown"

    def test_single_operation(self):
        budgets = [{"slo_id": "slo-1", "slo_name": "Avail", "service": "svc-a"}]
        ops = [{"service": "svc-a", "operation": "POST /api/pay", "error_rate": 0.05, "throughput_rpm": 100}]
        result = attribute_burn_to_operations(budgets, ops)
        assert len(result) == 1
        assert result[0]["top_burner"] == "POST /api/pay"
        assert result[0]["burn_contribution_pct"] == 100.0

    def test_multiple_operations_sorted(self):
        budgets = [{"slo_id": "slo-1", "slo_name": "Avail", "service": "svc-a"}]
        ops = [
            {"service": "svc-a", "operation": "GET /api/users", "error_rate": 0.01, "throughput_rpm": 100},
            {"service": "svc-a", "operation": "POST /api/pay", "error_rate": 0.10, "throughput_rpm": 100},
            {"service": "svc-a", "operation": "GET /health", "error_rate": 0.001, "throughput_rpm": 500},
        ]
        result = attribute_burn_to_operations(budgets, ops)
        assert result[0]["top_burner"] == "POST /api/pay"
        # Verify operations are sorted by contribution descending
        contribs = [float(o["contribution_pct"]) for o in result[0]["operations"]]
        assert contribs == sorted(contribs, reverse=True)

    def test_throughput_weighted(self):
        """Higher throughput means more total errors even at same rate."""
        budgets = [{"slo_id": "slo-1", "slo_name": "Avail", "service": "svc-a"}]
        ops = [
            {"service": "svc-a", "operation": "op-a", "error_rate": 0.01, "throughput_rpm": 1000},
            {"service": "svc-a", "operation": "op-b", "error_rate": 0.01, "throughput_rpm": 10},
        ]
        result = attribute_burn_to_operations(budgets, ops)
        assert result[0]["top_burner"] == "op-a"

    def test_multiple_services(self):
        budgets = [
            {"slo_id": "slo-1", "slo_name": "A Avail", "service": "svc-a"},
            {"slo_id": "slo-2", "slo_name": "B Avail", "service": "svc-b"},
        ]
        ops = [
            {"service": "svc-a", "operation": "op-a1", "error_rate": 0.05, "throughput_rpm": 100},
            {"service": "svc-b", "operation": "op-b1", "error_rate": 0.02, "throughput_rpm": 200},
        ]
        result = attribute_burn_to_operations(budgets, ops)
        assert len(result) == 2
        svc_a = [r for r in result if r["service"] == "svc-a"][0]
        svc_b = [r for r in result if r["service"] == "svc-b"][0]
        assert svc_a["top_burner"] == "op-a1"
        assert svc_b["top_burner"] == "op-b1"


# ===================================================================
# attribution.py — correlate_burn_with_deploys
# ===================================================================


class TestCorrelateBurnWithDeploys:
    def test_empty_inputs(self):
        assert correlate_burn_with_deploys([], []) == []
        assert correlate_burn_with_deploys([{"burn_rate": 1.0, "timestamp": "2025-01-01T00:00:00"}], []) == []
        assert correlate_burn_with_deploys([], [{"service": "svc", "version": "1.0", "deployed_at": "2025-01-01T00:00:00"}]) == []

    def test_deploy_causes_burn_spike(self):
        deploy_time = datetime(2025, 6, 15, 12, 0, 0)
        burns = [
            {"burn_rate": 1.0, "timestamp": (deploy_time - timedelta(minutes=30)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (deploy_time - timedelta(minutes=15)).isoformat()},
            {"burn_rate": 5.0, "timestamp": (deploy_time + timedelta(minutes=5)).isoformat()},
            {"burn_rate": 6.0, "timestamp": (deploy_time + timedelta(minutes=30)).isoformat()},
        ]
        deploys = [{"service": "pay-svc", "version": "2.0", "deployed_at": deploy_time.isoformat()}]

        result = correlate_burn_with_deploys(burns, deploys)
        assert len(result) == 1
        assert result[0]["is_likely_cause"] is True
        assert result[0]["burn_rate_after"] > result[0]["burn_rate_before"]
        assert result[0]["deploy_service"] == "pay-svc"

    def test_deploy_no_impact(self):
        deploy_time = datetime(2025, 6, 15, 12, 0, 0)
        burns = [
            {"burn_rate": 1.0, "timestamp": (deploy_time - timedelta(minutes=30)).isoformat()},
            {"burn_rate": 1.0, "timestamp": (deploy_time + timedelta(minutes=30)).isoformat()},
        ]
        deploys = [{"service": "pay-svc", "version": "2.0", "deployed_at": deploy_time.isoformat()}]

        result = correlate_burn_with_deploys(burns, deploys)
        assert len(result) == 1
        assert result[0]["is_likely_cause"] is False
        assert result[0]["burn_rate_change"] == pytest.approx(0.0, abs=0.01)


# ===================================================================
# attribution.py — correlate_burn_with_incidents
# ===================================================================


class TestCorrelateBurnWithIncidents:
    def test_empty_inputs(self):
        assert correlate_burn_with_incidents([], []) == []

    def test_incident_correlates_with_burn(self):
        inc_start = datetime(2025, 6, 15, 12, 0, 0)
        inc_end = datetime(2025, 6, 15, 14, 0, 0)
        burns = [
            {"burn_rate": 0.5, "timestamp": (inc_start - timedelta(minutes=30)).isoformat()},
            {"burn_rate": 5.0, "timestamp": (inc_start + timedelta(minutes=30)).isoformat()},
            {"burn_rate": 6.0, "timestamp": (inc_start + timedelta(minutes=90)).isoformat()},
        ]
        incidents = [{
            "incident_id": "inc-1",
            "title": "Payment outage",
            "service": "pay-svc",
            "detected_at": inc_start.isoformat(),
            "resolved_at": inc_end.isoformat(),
        }]

        result = correlate_burn_with_incidents(burns, incidents)
        assert len(result) == 1
        assert result[0]["is_primary_cause"] is True
        assert result[0]["burn_rate_during"] > result[0]["burn_rate_before"]
        assert result[0]["incident_id"] == "inc-1"

    def test_incident_not_primary_cause(self):
        inc_start = datetime(2025, 6, 15, 12, 0, 0)
        inc_end = datetime(2025, 6, 15, 13, 0, 0)
        burns = [
            {"burn_rate": 2.0, "timestamp": (inc_start - timedelta(minutes=30)).isoformat()},
            {"burn_rate": 2.0, "timestamp": (inc_start + timedelta(minutes=30)).isoformat()},
        ]
        incidents = [{
            "incident_id": "inc-2",
            "title": "Minor issue",
            "service": "svc",
            "detected_at": inc_start.isoformat(),
            "resolved_at": inc_end.isoformat(),
        }]

        result = correlate_burn_with_incidents(burns, incidents)
        assert result[0]["is_primary_cause"] is False


# ===================================================================
# policy.py — get_deployment_policy
# ===================================================================


class TestGetDeploymentPolicy:
    def test_green_zone(self):
        policy = get_deployment_policy("green")
        assert policy["can_deploy"] is True
        assert policy["requires_approval"] is False
        assert policy["fixes_only"] is False

    def test_yellow_zone(self):
        policy = get_deployment_policy("yellow")
        assert policy["can_deploy"] is True
        assert policy["requires_approval"] is True

    def test_orange_zone(self):
        policy = get_deployment_policy("orange")
        assert policy["can_deploy"] is True
        assert policy["requires_approval"] is True
        assert policy["fixes_only"] is True

    def test_red_zone(self):
        policy = get_deployment_policy("red")
        assert policy["can_deploy"] is False
        assert policy["requires_approval"] is True

    def test_unknown_zone_defaults_to_red(self):
        policy = get_deployment_policy("purple")
        assert policy["can_deploy"] is False

    def test_returns_copy(self):
        """Ensure modifying the returned dict does not affect DEPLOYMENT_POLICIES."""
        policy = get_deployment_policy("green")
        policy["can_deploy"] = False
        assert DEPLOYMENT_POLICIES["green"]["can_deploy"] is True


# ===================================================================
# policy.py — evaluate_exception_request
# ===================================================================


class TestEvaluateExceptionRequest:
    def test_green_zone_always_allows(self):
        result = evaluate_exception_request("green", "feature")
        assert result["exception_granted"] is True

    def test_rollback_always_allowed(self):
        for zone in ("green", "yellow", "orange", "red"):
            result = evaluate_exception_request(zone, "rollback")
            assert result["exception_granted"] is True

    def test_emergency_fix_with_incident_in_red(self):
        result = evaluate_exception_request("red", "emergency_fix", incident_id="inc-123")
        assert result["exception_granted"] is True
        assert "inc-123" in result["reason"]
        assert len(result["conditions"]) > 0

    def test_emergency_fix_without_incident_in_red(self):
        result = evaluate_exception_request("red", "emergency_fix")
        assert result["exception_granted"] is False

    def test_emergency_fix_without_incident_in_yellow(self):
        result = evaluate_exception_request("yellow", "emergency_fix")
        assert result["exception_granted"] is True

    def test_feature_in_orange_denied(self):
        result = evaluate_exception_request("orange", "feature")
        assert result["exception_granted"] is False

    def test_feature_in_red_denied(self):
        result = evaluate_exception_request("red", "feature")
        assert result["exception_granted"] is False

    def test_feature_in_yellow_allowed_with_conditions(self):
        result = evaluate_exception_request("yellow", "feature")
        assert result["exception_granted"] is True
        assert len(result["conditions"]) > 0

    def test_bug_fix_in_yellow(self):
        result = evaluate_exception_request("yellow", "bug_fix")
        assert result["exception_granted"] is True

    def test_bug_fix_in_orange(self):
        result = evaluate_exception_request("orange", "bug_fix")
        assert result["exception_granted"] is True
        assert "SRE approval" in result["conditions"][1]

    def test_bug_fix_in_red_denied(self):
        result = evaluate_exception_request("red", "bug_fix")
        assert result["exception_granted"] is False

    def test_unknown_request_type_denied(self):
        result = evaluate_exception_request("red", "unknown_type")
        assert result["exception_granted"] is False


# ===================================================================
# policy.py — compute_dependency_freeze_impact
# ===================================================================


class TestComputeDependencyFreezeImpact:
    def test_empty_dependencies(self):
        result = compute_dependency_freeze_impact("svc-a", [])
        assert result == []

    def test_upstream_caller_warned(self):
        deps = [
            {"source": "api-gateway", "target": "payment-svc", "error_rate": 0.01},
        ]
        result = compute_dependency_freeze_impact("payment-svc", deps)
        assert len(result) == 1
        assert result[0]["service"] == "api-gateway"
        assert result[0]["relationship"] == "depends_on"
        assert result[0]["should_also_freeze"] is False  # low error rate

    def test_upstream_caller_should_freeze_high_error(self):
        deps = [
            {"source": "api-gateway", "target": "payment-svc", "error_rate": 0.10},
        ]
        result = compute_dependency_freeze_impact("payment-svc", deps)
        assert result[0]["should_also_freeze"] is True

    def test_downstream_dependency_warned(self):
        deps = [
            {"source": "payment-svc", "target": "database-svc", "error_rate": 0.02},
        ]
        result = compute_dependency_freeze_impact("payment-svc", deps)
        assert len(result) == 1
        assert result[0]["service"] == "database-svc"
        assert result[0]["relationship"] == "depended_by"

    def test_mixed_dependencies(self):
        deps = [
            {"source": "api-gateway", "target": "payment-svc", "error_rate": 0.01},
            {"source": "checkout-svc", "target": "payment-svc", "error_rate": 0.03},
            {"source": "payment-svc", "target": "database-svc", "error_rate": 0.005},
        ]
        result = compute_dependency_freeze_impact("payment-svc", deps)
        assert len(result) == 3
        services = {r["service"] for r in result}
        assert "api-gateway" in services
        assert "checkout-svc" in services
        assert "database-svc" in services

    def test_no_duplicate_services(self):
        deps = [
            {"source": "api-gateway", "target": "payment-svc", "error_rate": 0.01},
            {"source": "api-gateway", "target": "payment-svc", "error_rate": 0.02},
        ]
        result = compute_dependency_freeze_impact("payment-svc", deps)
        # Should deduplicate by service
        assert len(result) == 1


# ===================================================================
# Integration: agent uses new modules in heuristic analysis
# ===================================================================


class TestHeuristicAnalysisWithForecasting:
    """Verify that heuristic_analysis (fallback) now includes forecast data."""

    def test_red_zone_includes_critical_forecast_in_recommendation(self):
        from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent

        agent = ErrorBudgetAgent()
        summaries = [
            {
                "service": "payment-svc",
                "slo_count": 1,
                "avg_budget_remaining": 0.05,
                "min_budget_remaining": 0.03,
                "avg_burn_rate": 8.0,
                "max_burn_rate": 10.0,
                "forecast_remaining": 0.03,
                "forecast_burn_rate": 10.0,
                "forecast_hours": 2.2,
                "forecast_window_days": 30,
                "forecast_firing": True,
                "forecast_slo_name": "payment availability",
                "zone": "red",
                "slos": [],
            },
        ]
        analysis = agent._heuristic_analysis(summaries, [])
        assessment = analysis["service_assessments"][0]

        # Should contain forecast info in reasoning
        assert "Forecast:" in assessment["reasoning"]
        # Red zone with high burn => critical forecast
        assert "CRITICAL" in assessment["deployment_recommendation"]

    def test_green_zone_no_critical_warning(self):
        from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent

        agent = ErrorBudgetAgent()
        summaries = [
            {
                "service": "user-svc",
                "slo_count": 1,
                "avg_budget_remaining": 0.80,
                "min_budget_remaining": 0.75,
                "avg_burn_rate": 0.3,
                "max_burn_rate": 0.5,
                "zone": "green",
                "slos": [],
            },
        ]
        analysis = agent._heuristic_analysis(summaries, [])
        assessment = analysis["service_assessments"][0]
        assert "CRITICAL" not in assessment["deployment_recommendation"]
