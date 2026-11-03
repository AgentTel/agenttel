"""Tests for the Error Budget agent's learning module."""

from __future__ import annotations

from agenttel_server.agents.error_budget.learning import (
    get_breach_patterns,
    get_forecast_accuracy_stats,
    track_budget_event,
    track_forecast_accuracy,
)
from agenttel_server.agents.error_budget.learning import (
    get_learning_summary as eb_learning_summary,
)

# ---------------------------------------------------------------------------
# Mock memory
# ---------------------------------------------------------------------------


class MockMemory:
    def __init__(self):
        self._store = {}

    def get(self, key, default=None):
        return self._store.get(key, default)

    def set_sync(self, key, value):
        self._store[key] = value

    async def set(self, key, value):
        self._store[key] = value


# ===========================================================================
# Error Budget Agent — budget event tests
# ===========================================================================


class TestTrackBudgetEvent:
    async def test_breach_event(self):
        mem = MockMemory()
        await track_budget_event(mem, "api-gateway", "breach", {
            "budget_remaining": 0.0,
            "burn_rate": 5.2,
        })
        events = mem._store["budget_events"]
        assert len(events) == 1
        assert events[0]["service"] == "api-gateway"
        assert events[0]["event_type"] == "breach"
        assert events[0]["budget_remaining"] == 0.0

    async def test_zone_change_event(self):
        mem = MockMemory()
        await track_budget_event(mem, "auth-svc", "zone_change", {
            "from_zone": "green",
            "to_zone": "yellow",
        })
        ev = mem._store["budget_events"][0]
        assert ev["from_zone"] == "green"
        assert ev["to_zone"] == "yellow"

    async def test_freeze_events(self):
        mem = MockMemory()
        await track_budget_event(mem, "svc", "freeze_triggered", {})
        await track_budget_event(mem, "svc", "freeze_lifted", {})
        assert len(mem._store["budget_events"]) == 2

    async def test_bounded_at_300(self):
        mem = MockMemory()
        for i in range(310):
            await track_budget_event(mem, f"svc_{i}", "recovery", {})
        assert len(mem._store["budget_events"]) == 300

    async def test_corrupted_store_resets(self):
        mem = MockMemory()
        mem._store["budget_events"] = {"bad": True}
        await track_budget_event(mem, "svc", "breach", {})
        assert len(mem._store["budget_events"]) == 1

    async def test_missing_details_defaults(self):
        mem = MockMemory()
        await track_budget_event(mem, "svc", "breach", {})
        ev = mem._store["budget_events"][0]
        assert ev["budget_remaining"] is None
        assert ev["from_zone"] == ""


class TestGetBreachPatterns:
    def test_empty_memory(self):
        mem = MockMemory()
        result = get_breach_patterns(mem)
        assert result["total_breaches"] == 0
        assert result["services_by_breach_count"] == []

    async def test_single_breach(self):
        mem = MockMemory()
        await track_budget_event(mem, "api", "breach", {"budget_remaining": 0.0})
        result = get_breach_patterns(mem)
        assert result["total_breaches"] == 1
        assert result["services_by_breach_count"][0]["service"] == "api"

    async def test_multiple_services_sorted(self):
        mem = MockMemory()
        for _ in range(3):
            await track_budget_event(mem, "frequent", "breach", {})
        await track_budget_event(mem, "rare", "breach", {})
        result = get_breach_patterns(mem)
        assert result["services_by_breach_count"][0]["service"] == "frequent"
        assert result["services_by_breach_count"][0]["breaches"] == 3

    async def test_non_breach_events_not_counted(self):
        mem = MockMemory()
        await track_budget_event(mem, "svc", "zone_change", {})
        await track_budget_event(mem, "svc", "recovery", {})
        result = get_breach_patterns(mem)
        assert result["total_breaches"] == 0

    async def test_preceding_patterns(self):
        mem = MockMemory()
        await track_budget_event(mem, "api", "zone_change", {"from_zone": "green", "to_zone": "red"})
        await track_budget_event(mem, "api", "freeze_triggered", {})
        await track_budget_event(mem, "api", "breach", {})
        result = get_breach_patterns(mem)
        assert "zone_change" in result["preceding_patterns"]
        assert "freeze_triggered" in result["preceding_patterns"]

    async def test_recommendation_with_many_breaches(self):
        mem = MockMemory()
        for _ in range(5):
            await track_budget_event(mem, "bad-svc", "breach", {})
        result = get_breach_patterns(mem)
        assert "bad-svc" in result["recommendation"]

    def test_corrupted_store(self):
        mem = MockMemory()
        mem._store["budget_events"] = 999
        result = get_breach_patterns(mem)
        assert result["total_breaches"] == 0


# ===========================================================================
# Error Budget Agent — forecast accuracy tests
# ===========================================================================


class TestTrackForecastAccuracy:
    async def test_basic_tracking(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "api", 10.0, 8.0)
        forecasts = mem._store["forecast_accuracy"]
        assert len(forecasts) == 1
        assert forecasts[0]["predicted_days"] == 10.0
        assert forecasts[0]["actual_days"] == 8.0
        assert forecasts[0]["error"] == 2.0  # optimistic
        assert forecasts[0]["abs_error"] == 2.0

    async def test_pessimistic_forecast(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "api", 5.0, 8.0)
        f = mem._store["forecast_accuracy"][0]
        assert f["error"] == -3.0  # pessimistic

    async def test_exact_forecast(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "api", 7.0, 7.0)
        f = mem._store["forecast_accuracy"][0]
        assert f["error"] == 0.0
        assert f["abs_error"] == 0.0

    async def test_bounded_at_300(self):
        mem = MockMemory()
        for i in range(310):
            await track_forecast_accuracy(mem, f"svc_{i}", 10.0, 10.0)
        assert len(mem._store["forecast_accuracy"]) == 300

    async def test_corrupted_store_resets(self):
        mem = MockMemory()
        mem._store["forecast_accuracy"] = "bad"
        await track_forecast_accuracy(mem, "svc", 1.0, 1.0)
        assert len(mem._store["forecast_accuracy"]) == 1


class TestGetForecastAccuracyStats:
    def test_empty_memory(self):
        mem = MockMemory()
        result = get_forecast_accuracy_stats(mem)
        assert result["total_forecasts"] == 0
        assert result["bias"] == "unknown"

    async def test_optimistic_bias(self):
        mem = MockMemory()
        # Consistently over-predicting (predicted > actual)
        for _ in range(10):
            await track_forecast_accuracy(mem, "api", 10.0, 7.0)
        result = get_forecast_accuracy_stats(mem)
        assert result["bias"] == "optimistic"
        assert result["mean_error_days"] == 3.0
        assert "optimistic" in result["recommendation"]

    async def test_pessimistic_bias(self):
        mem = MockMemory()
        # Consistently under-predicting (predicted < actual)
        for _ in range(10):
            await track_forecast_accuracy(mem, "api", 5.0, 8.0)
        result = get_forecast_accuracy_stats(mem)
        assert result["bias"] == "pessimistic"
        assert result["mean_error_days"] == -3.0
        assert "pessimistic" in result["recommendation"]

    async def test_neutral_bias(self):
        mem = MockMemory()
        # Balanced predictions
        await track_forecast_accuracy(mem, "api", 10.0, 10.5)
        await track_forecast_accuracy(mem, "api", 10.0, 9.5)
        result = get_forecast_accuracy_stats(mem)
        assert result["bias"] == "neutral"

    async def test_excellent_accuracy(self):
        mem = MockMemory()
        for _ in range(5):
            await track_forecast_accuracy(mem, "api", 10.0, 10.5)
        result = get_forecast_accuracy_stats(mem)
        assert result["mean_absolute_error_days"] == 0.5
        assert "excellent" in result["recommendation"]

    async def test_poor_accuracy(self):
        mem = MockMemory()
        for _ in range(5):
            await track_forecast_accuracy(mem, "api", 20.0, 10.0)
        result = get_forecast_accuracy_stats(mem)
        assert result["mean_absolute_error_days"] == 10.0
        assert "poor" in result["recommendation"]

    async def test_per_service_breakdown(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "api", 10.0, 8.0)
        await track_forecast_accuracy(mem, "api", 10.0, 9.0)
        await track_forecast_accuracy(mem, "web", 5.0, 5.0)
        result = get_forecast_accuracy_stats(mem)
        assert "api" in result["accuracy_by_service"]
        assert "web" in result["accuracy_by_service"]
        assert result["accuracy_by_service"]["api"]["count"] == 2
        assert result["accuracy_by_service"]["web"]["mae_days"] == 0.0

    def test_corrupted_store(self):
        mem = MockMemory()
        mem._store["forecast_accuracy"] = None
        result = get_forecast_accuracy_stats(mem)
        assert result["total_forecasts"] == 0

    async def test_single_entry(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "svc", 10.0, 8.0)
        result = get_forecast_accuracy_stats(mem)
        assert result["total_forecasts"] == 1
        assert result["mean_absolute_error_days"] == 2.0

    async def test_zero_actual_days(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "svc", 5.0, 0.0)
        f = mem._store["forecast_accuracy"][0]
        assert f["error"] == 5.0
        assert f["abs_error"] == 5.0


# ===========================================================================
# Error Budget Agent — learning summary
# ===========================================================================


class TestEBLearningSummary:
    def test_empty_summary(self):
        mem = MockMemory()
        result = eb_learning_summary(mem)
        assert "breach_patterns" in result
        assert "forecast_accuracy" in result
        assert len(result["recommendations"]) >= 1

    async def test_with_data(self):
        mem = MockMemory()
        await track_budget_event(mem, "api", "breach", {"budget_remaining": 0.0})
        await track_forecast_accuracy(mem, "api", 10.0, 8.0)
        result = eb_learning_summary(mem)
        assert result["breach_patterns"]["total_breaches"] == 1
        assert result["forecast_accuracy"]["total_forecasts"] == 1
        assert len(result["recommendations"]) == 2

    async def test_breach_only(self):
        mem = MockMemory()
        await track_budget_event(mem, "api", "breach", {})
        result = eb_learning_summary(mem)
        assert len(result["recommendations"]) == 1
        assert result["forecast_accuracy"]["total_forecasts"] == 0

    async def test_forecast_only(self):
        mem = MockMemory()
        await track_forecast_accuracy(mem, "api", 5.0, 5.0)
        result = eb_learning_summary(mem)
        assert len(result["recommendations"]) == 1
        assert result["breach_patterns"]["total_breaches"] == 0
