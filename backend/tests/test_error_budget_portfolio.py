"""Tests for Error Budget portfolio module — cross-service budget views,
freeze propagation, reallocation suggestions, and fleet health scoring.

Tests are pure-Python (no storage, no LLM, no async).
"""

from __future__ import annotations

import pytest

from agenttel_server.agents.error_budget.portfolio import (
    compute_fleet_health_score,
    compute_portfolio_view,
    propagate_freeze,
    suggest_budget_reallocation,
)

# ===================================================================
# Helpers — reusable test fixtures
# ===================================================================


def _make_budget(
    service: str,
    tier: str = "standard",
    budget_remaining: float = 0.8,
    burn_rate: float = 0.5,
    zone: str = "green",
    slo_count: int = 2,
) -> dict:
    return {
        "service": service,
        "tier": tier,
        "budget_remaining": budget_remaining,
        "burn_rate": burn_rate,
        "zone": zone,
        "slo_count": slo_count,
    }


# ===================================================================
# compute_portfolio_view
# ===================================================================


class TestPortfolioViewAllGreen:
    def test_all_green_is_healthy(self):
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80),
            _make_budget("svc-b", zone="green", budget_remaining=0.70),
            _make_budget("svc-c", zone="green", budget_remaining=0.90),
        ]
        result = compute_portfolio_view(budgets)
        assert result["overall_health"] == "healthy"
        assert result["total_services"] == 3
        assert result["by_zone"]["green"] == 3
        assert result["by_zone"]["red"] == 0


class TestPortfolioViewMixedZones:
    def test_mixed_zones_at_risk(self):
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80),
            _make_budget("svc-b", zone="yellow", budget_remaining=0.40),
            _make_budget("svc-c", zone="orange", budget_remaining=0.15),
        ]
        result = compute_portfolio_view(budgets)
        assert result["overall_health"] == "at_risk"
        assert result["by_zone"]["green"] == 1
        assert result["by_zone"]["yellow"] == 1
        assert result["by_zone"]["orange"] == 1


class TestPortfolioViewCriticalRed:
    def test_critical_tier_in_red_is_critical(self):
        budgets = [
            _make_budget("svc-a", tier="critical", zone="red", budget_remaining=0.05),
            _make_budget("svc-b", tier="standard", zone="green", budget_remaining=0.80),
        ]
        result = compute_portfolio_view(budgets)
        assert result["overall_health"] == "critical"

    def test_standard_tier_in_red_is_at_risk_not_critical(self):
        budgets = [
            _make_budget("svc-a", tier="standard", zone="red", budget_remaining=0.05),
            _make_budget("svc-b", tier="standard", zone="green", budget_remaining=0.80),
        ]
        result = compute_portfolio_view(budgets)
        assert result["overall_health"] == "at_risk"


class TestPortfolioViewWorstServices:
    def test_bottom_3_by_budget(self):
        budgets = [
            _make_budget("svc-a", budget_remaining=0.80, zone="green"),
            _make_budget("svc-b", budget_remaining=0.05, zone="red"),
            _make_budget("svc-c", budget_remaining=0.20, zone="yellow"),
            _make_budget("svc-d", budget_remaining=0.10, zone="orange"),
            _make_budget("svc-e", budget_remaining=0.60, zone="green"),
        ]
        result = compute_portfolio_view(budgets)
        worst = result["worst_services"]
        assert len(worst) == 3
        # Should be ordered by budget_remaining ascending
        assert worst[0]["service"] == "svc-b"
        assert worst[1]["service"] == "svc-d"
        assert worst[2]["service"] == "svc-c"

    def test_fewer_than_3_services(self):
        budgets = [
            _make_budget("svc-a", budget_remaining=0.50, zone="yellow"),
            _make_budget("svc-b", budget_remaining=0.30, zone="yellow"),
        ]
        result = compute_portfolio_view(budgets)
        assert len(result["worst_services"]) == 2


class TestPortfolioViewByTier:
    def test_tier_breakdown(self):
        budgets = [
            _make_budget("svc-a", tier="critical", budget_remaining=0.60),
            _make_budget("svc-b", tier="critical", budget_remaining=0.40),
            _make_budget("svc-c", tier="standard", budget_remaining=0.90),
            _make_budget("svc-d", tier="background", budget_remaining=0.95),
        ]
        result = compute_portfolio_view(budgets)
        by_tier = result["by_tier"]

        assert "critical" in by_tier
        assert by_tier["critical"]["count"] == 2
        assert by_tier["critical"]["avg_budget"] == pytest.approx(0.50, rel=0.01)
        assert by_tier["critical"]["worst_service"] == "svc-b"

        assert "standard" in by_tier
        assert by_tier["standard"]["count"] == 1

        assert "background" in by_tier
        assert by_tier["background"]["count"] == 1


class TestPortfolioViewEmpty:
    def test_empty_input(self):
        result = compute_portfolio_view([])
        assert result["total_services"] == 0
        assert result["overall_health"] == "healthy"
        assert result["by_zone"] == {"green": 0, "yellow": 0, "orange": 0, "red": 0}
        assert result["by_tier"] == {}
        assert result["worst_services"] == []
        assert result["recommendations"] == []


class TestPortfolioViewRecommendations:
    def test_red_zone_generates_recommendation(self):
        budgets = [
            _make_budget("payment-svc", zone="red", budget_remaining=0.03),
            _make_budget("user-svc", zone="green", budget_remaining=0.80),
        ]
        result = compute_portfolio_view(budgets)
        recs = result["recommendations"]
        assert len(recs) >= 1
        assert any("payment-svc" in r for r in recs)
        assert any("red zone" in r for r in recs)

    def test_orange_zone_generates_recommendation(self):
        budgets = [
            _make_budget("api-svc", zone="orange", budget_remaining=0.15),
            _make_budget("user-svc", zone="green", budget_remaining=0.80),
        ]
        result = compute_portfolio_view(budgets)
        recs = result["recommendations"]
        assert any("api-svc" in r for r in recs)
        assert any("orange zone" in r for r in recs)

    def test_all_healthy_generates_no_action_recommendation(self):
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80),
            _make_budget("svc-b", zone="green", budget_remaining=0.90),
        ]
        result = compute_portfolio_view(budgets)
        recs = result["recommendations"]
        assert any("no action required" in r.lower() for r in recs)

    def test_critical_tier_red_generates_escalation(self):
        budgets = [
            _make_budget("svc-a", tier="critical", zone="red", budget_remaining=0.02),
        ]
        result = compute_portfolio_view(budgets)
        recs = result["recommendations"]
        assert any("escalate" in r.lower() for r in recs)


# ===================================================================
# propagate_freeze
# ===================================================================


class TestPropagateFreezeUpstreamWarnings:
    def test_upstream_services_warned(self):
        dependencies = [
            {"source": "api-gateway", "target": "payment-svc"},
            {"source": "checkout-svc", "target": "payment-svc"},
        ]
        budgets = [
            _make_budget("payment-svc", zone="red", budget_remaining=0.03),
            _make_budget("api-gateway", zone="green", budget_remaining=0.80),
            _make_budget("checkout-svc", zone="yellow", budget_remaining=0.35),
        ]
        result = propagate_freeze("payment-svc", dependencies, budgets)
        assert result["frozen_service"] == "payment-svc"
        assert len(result["upstream_warnings"]) == 2
        upstream_names = [w["service"] for w in result["upstream_warnings"]]
        assert "api-gateway" in upstream_names
        assert "checkout-svc" in upstream_names
        assert result["total_affected"] >= 2


class TestPropagateFreezeNoDependencies:
    def test_no_deps_no_warnings(self):
        budgets = [
            _make_budget("payment-svc", zone="red", budget_remaining=0.03),
        ]
        result = propagate_freeze("payment-svc", [], budgets)
        assert result["upstream_warnings"] == []
        assert result["downstream_at_risk"] == []
        assert result["total_affected"] == 0
        assert "No dependent services" in result["recommendation"]


class TestPropagateFreezeChain:
    def test_transitive_propagation(self):
        """A->B->C: freezing C should warn B and transitively warn A."""
        dependencies = [
            {"source": "svc-a", "target": "svc-b"},
            {"source": "svc-b", "target": "svc-c"},
        ]
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80),
            _make_budget("svc-b", zone="yellow", budget_remaining=0.40),
            _make_budget("svc-c", zone="red", budget_remaining=0.03),
        ]
        result = propagate_freeze("svc-c", dependencies, budgets)
        upstream_names = [w["service"] for w in result["upstream_warnings"]]
        assert "svc-b" in upstream_names
        assert "svc-a" in upstream_names
        assert result["total_affected"] >= 2

    def test_chain_of_three(self):
        """D->C->B->A: freezing A should warn B, C, and D."""
        dependencies = [
            {"source": "svc-b", "target": "svc-a"},
            {"source": "svc-c", "target": "svc-b"},
            {"source": "svc-d", "target": "svc-c"},
        ]
        budgets = [
            _make_budget("svc-a", zone="red", budget_remaining=0.02),
            _make_budget("svc-b", zone="green", budget_remaining=0.80),
            _make_budget("svc-c", zone="green", budget_remaining=0.70),
            _make_budget("svc-d", zone="green", budget_remaining=0.90),
        ]
        result = propagate_freeze("svc-a", dependencies, budgets)
        upstream_names = [w["service"] for w in result["upstream_warnings"]]
        assert "svc-b" in upstream_names
        assert "svc-c" in upstream_names
        assert "svc-d" in upstream_names


class TestPropagateFreezeDownstreamAtRisk:
    def test_downstream_red_flagged(self):
        dependencies = [
            {"source": "payment-svc", "target": "database-svc"},
            {"source": "payment-svc", "target": "cache-svc"},
        ]
        budgets = [
            _make_budget("payment-svc", zone="red", budget_remaining=0.03),
            _make_budget("database-svc", zone="red", budget_remaining=0.05),
            _make_budget("cache-svc", zone="green", budget_remaining=0.80),
        ]
        result = propagate_freeze("payment-svc", dependencies, budgets)
        assert len(result["downstream_at_risk"]) == 1
        assert result["downstream_at_risk"][0]["service"] == "database-svc"
        assert result["downstream_at_risk"][0]["zone"] == "red"

    def test_downstream_orange_flagged(self):
        dependencies = [
            {"source": "svc-a", "target": "svc-b"},
        ]
        budgets = [
            _make_budget("svc-a", zone="red", budget_remaining=0.03),
            _make_budget("svc-b", zone="orange", budget_remaining=0.12),
        ]
        result = propagate_freeze("svc-a", dependencies, budgets)
        assert len(result["downstream_at_risk"]) == 1
        assert result["downstream_at_risk"][0]["zone"] == "orange"

    def test_downstream_green_not_flagged(self):
        dependencies = [
            {"source": "svc-a", "target": "svc-b"},
        ]
        budgets = [
            _make_budget("svc-a", zone="red", budget_remaining=0.03),
            _make_budget("svc-b", zone="green", budget_remaining=0.80),
        ]
        result = propagate_freeze("svc-a", dependencies, budgets)
        assert len(result["downstream_at_risk"]) == 0


# ===================================================================
# suggest_budget_reallocation
# ===================================================================


class TestSuggestReallocationExcessToDeficit:
    def test_green_donates_to_red(self):
        budgets = [
            _make_budget("donor-svc", zone="green", budget_remaining=0.90, burn_rate=0.2),
            _make_budget("needy-svc", zone="red", budget_remaining=0.03, burn_rate=5.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert len(suggestions) == 1
        assert suggestions[0]["from_service"] == "donor-svc"
        assert suggestions[0]["to_service"] == "needy-svc"
        assert "donor-svc" in suggestions[0]["reason"]
        assert "needy-svc" in suggestions[0]["reason"]

    def test_green_donates_to_orange(self):
        budgets = [
            _make_budget("donor-svc", zone="green", budget_remaining=0.85, burn_rate=0.3),
            _make_budget("needy-svc", zone="orange", budget_remaining=0.12, burn_rate=3.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert len(suggestions) == 1
        assert suggestions[0]["from_service"] == "donor-svc"
        assert suggestions[0]["to_service"] == "needy-svc"


class TestSuggestReallocationNoAction:
    def test_all_healthy_no_suggestions(self):
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80, burn_rate=0.3),
            _make_budget("svc-b", zone="green", budget_remaining=0.90, burn_rate=0.2),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert suggestions == []

    def test_empty_budgets(self):
        suggestions = suggest_budget_reallocation([])
        assert suggestions == []

    def test_no_donors_available(self):
        """All services are in red/orange -- no donors."""
        budgets = [
            _make_budget("svc-a", zone="red", budget_remaining=0.03, burn_rate=5.0),
            _make_budget("svc-b", zone="orange", budget_remaining=0.12, burn_rate=3.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert suggestions == []

    def test_donors_with_high_burn_rate_excluded(self):
        """Green zone but burn_rate >= 0.5 should not donate."""
        budgets = [
            _make_budget("svc-a", zone="green", budget_remaining=0.80, burn_rate=0.8),
            _make_budget("svc-b", zone="red", budget_remaining=0.03, burn_rate=5.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert suggestions == []


class TestSuggestReallocationPriority:
    def test_critical_tier_gets_high_priority(self):
        budgets = [
            _make_budget("donor-svc", zone="green", budget_remaining=0.90, burn_rate=0.2),
            _make_budget("critical-svc", tier="critical", zone="red", budget_remaining=0.03, burn_rate=5.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert len(suggestions) == 1
        assert suggestions[0]["priority"] == "high"

    def test_red_zone_gets_high_priority(self):
        budgets = [
            _make_budget("donor-svc", zone="green", budget_remaining=0.90, burn_rate=0.2),
            _make_budget("svc-b", tier="standard", zone="red", budget_remaining=0.04, burn_rate=5.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert suggestions[0]["priority"] == "high"

    def test_orange_zone_gets_medium_priority(self):
        budgets = [
            _make_budget("donor-svc", zone="green", budget_remaining=0.90, burn_rate=0.2),
            _make_budget("svc-b", tier="standard", zone="orange", budget_remaining=0.15, burn_rate=2.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert suggestions[0]["priority"] == "medium"

    def test_multiple_recipients_worst_first(self):
        budgets = [
            _make_budget("donor-a", zone="green", budget_remaining=0.95, burn_rate=0.1),
            _make_budget("donor-b", zone="green", budget_remaining=0.85, burn_rate=0.3),
            _make_budget("needy-1", zone="red", budget_remaining=0.02, burn_rate=8.0),
            _make_budget("needy-2", zone="orange", budget_remaining=0.15, burn_rate=2.0),
        ]
        suggestions = suggest_budget_reallocation(budgets)
        assert len(suggestions) == 2
        # Worst recipient (needy-1) should be paired with best donor (donor-a)
        assert suggestions[0]["to_service"] == "needy-1"
        assert suggestions[0]["from_service"] == "donor-a"


# ===================================================================
# compute_fleet_health_score
# ===================================================================


class TestFleetHealthScoreAllHealthy:
    def test_full_budget_score_near_100(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=1.0, zone="green"),
            _make_budget("svc-b", tier="standard", budget_remaining=1.0, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["score"] == pytest.approx(100.0, abs=0.1)
        assert result["grade"] == "A"

    def test_mostly_full_budget(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.95, zone="green"),
            _make_budget("svc-b", tier="standard", budget_remaining=0.85, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["score"] >= 85.0
        assert result["grade"] == "A"


class TestFleetHealthScoreAllCritical:
    def test_empty_budgets_score_near_zero(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.0, zone="red"),
            _make_budget("svc-b", tier="standard", budget_remaining=0.0, zone="red"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["score"] == pytest.approx(0.0, abs=0.1)
        assert result["grade"] == "F"

    def test_very_low_budgets(self):
        budgets = [
            _make_budget("svc-a", tier="critical", budget_remaining=0.02, zone="red"),
            _make_budget("svc-b", tier="standard", budget_remaining=0.05, zone="red"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["score"] < 10.0
        assert result["grade"] == "F"


class TestFleetHealthScoreTierWeighting:
    def test_critical_tier_weighs_more(self):
        """A critical-tier service with low budget should drag the score
        down more than a background-tier service."""
        # Scenario 1: critical tier is unhealthy
        budgets_critical_bad = [
            _make_budget("critical-svc", tier="critical", budget_remaining=0.1, zone="red"),
            _make_budget("bg-svc", tier="background", budget_remaining=0.9, zone="green"),
        ]
        result_critical_bad = compute_fleet_health_score(budgets_critical_bad)

        # Scenario 2: background tier is unhealthy
        budgets_bg_bad = [
            _make_budget("critical-svc", tier="critical", budget_remaining=0.9, zone="green"),
            _make_budget("bg-svc", tier="background", budget_remaining=0.1, zone="red"),
        ]
        result_bg_bad = compute_fleet_health_score(budgets_bg_bad)

        # When critical is bad, overall score should be lower
        assert result_critical_bad["score"] < result_bg_bad["score"]

    def test_standard_tier_weight_is_1(self):
        """Two standard services at 50% should average to 50."""
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.5, zone="yellow"),
            _make_budget("svc-b", tier="standard", budget_remaining=0.5, zone="yellow"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["score"] == pytest.approx(50.0, abs=0.1)

    def test_empty_input_returns_perfect(self):
        result = compute_fleet_health_score([])
        assert result["score"] == 100.0
        assert result["grade"] == "A"


class TestFleetHealthScoreGrade:
    def test_grade_a(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.95, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["grade"] == "A"

    def test_grade_b(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.80, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["grade"] == "B"

    def test_grade_c(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.65, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["grade"] == "C"

    def test_grade_d(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.45, zone="yellow"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["grade"] == "D"

    def test_grade_f(self):
        budgets = [
            _make_budget("svc-a", tier="standard", budget_remaining=0.20, zone="orange"),
        ]
        result = compute_fleet_health_score(budgets)
        assert result["grade"] == "F"

    def test_grade_boundaries(self):
        """Verify exact boundary values."""
        # 90 => A
        budgets_90 = [_make_budget("svc", budget_remaining=0.90)]
        assert compute_fleet_health_score(budgets_90)["grade"] == "A"

        # 89.99 => B
        budgets_89 = [_make_budget("svc", budget_remaining=0.8999)]
        assert compute_fleet_health_score(budgets_89)["grade"] == "B"

        # 75 => B
        budgets_75 = [_make_budget("svc", budget_remaining=0.75)]
        assert compute_fleet_health_score(budgets_75)["grade"] == "B"

        # 60 => C
        budgets_60 = [_make_budget("svc", budget_remaining=0.60)]
        assert compute_fleet_health_score(budgets_60)["grade"] == "C"

        # 40 => D
        budgets_40 = [_make_budget("svc", budget_remaining=0.40, zone="yellow")]
        assert compute_fleet_health_score(budgets_40)["grade"] == "D"

        # 39 => F
        budgets_39 = [_make_budget("svc", budget_remaining=0.39, zone="yellow")]
        assert compute_fleet_health_score(budgets_39)["grade"] == "F"

    def test_contributing_factors_for_red_services(self):
        budgets = [
            _make_budget("svc-a", tier="critical", budget_remaining=0.03, zone="red"),
        ]
        result = compute_fleet_health_score(budgets)
        assert len(result["contributing_factors"]) >= 1
        assert any("red zone" in f for f in result["contributing_factors"])

    def test_contributing_factors_all_green(self):
        budgets = [
            _make_budget("svc-a", budget_remaining=0.90, zone="green"),
        ]
        result = compute_fleet_health_score(budgets)
        assert any("green zone" in f.lower() for f in result["contributing_factors"])
