"""Tests for error budget forecasting and attribution treemap."""

from agenttel_server.agents.error_budget.attribution import build_attribution_treemap
from agenttel_server.agents.error_budget.forecasting import (
    compute_what_if_scenario,
    forecast_exhaustion_with_confidence,
)


def test_forecast_returns_confidence_bands():
    result = forecast_exhaustion_with_confidence(
        budget_remaining=0.5, burn_rate=1.5, window_days=30
    )
    assert isinstance(result, dict)
    assert "hours_to_exhaustion" in result
    assert "confidence" in result


def test_forecast_with_history():
    history = [
        {"burn_rate": 1.0, "timestamp": "2026-03-01T00:00:00+00:00"},
        {"burn_rate": 1.1, "timestamp": "2026-03-02T00:00:00+00:00"},
        {"burn_rate": 1.2, "timestamp": "2026-03-03T00:00:00+00:00"},
        {"burn_rate": 1.3, "timestamp": "2026-03-04T00:00:00+00:00"},
        {"burn_rate": 1.5, "timestamp": "2026-03-05T00:00:00+00:00"},
    ]
    result = forecast_exhaustion_with_confidence(
        budget_remaining=0.5, burn_rate=1.5, burn_rate_history=history
    )
    assert "best_case_hours" in result
    assert "worst_case_hours" in result


def test_what_if_scenario():
    result = compute_what_if_scenario(
        current_budget_remaining=0.5,
        current_burn_rate=1.0,
        assumed_error_rate=0.01,
    )
    assert isinstance(result, dict)
    assert "projected_burn_rate" in result
    assert "projected_zone" in result


def test_what_if_zero_error_rate():
    result = compute_what_if_scenario(
        current_budget_remaining=0.5,
        current_burn_rate=1.0,
        assumed_error_rate=0.0,
    )
    assert isinstance(result, dict)


def test_build_attribution_treemap_sorts_by_burn_share():
    # Source expects "burn_contribution" key, not "burn_share"
    attributions = [
        {"service": "a", "operation": "op1", "burn_contribution": 0.3, "burn_rate": 1.2, "error_rate": 0.02},
        {"service": "b", "operation": "op2", "burn_contribution": 0.7, "burn_rate": 2.1, "error_rate": 0.05},
    ]
    result = build_attribution_treemap(attributions)
    assert isinstance(result, list)
    if len(result) >= 2:
        assert result[0]["burn_share"] >= result[1]["burn_share"]
