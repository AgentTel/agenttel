"""Tests for the service health scoring engine."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.core.health import (
    MAX_WITH_FAILURES,
    WEIGHTS,
    ComponentScore,
    HealthScore,
    _status_from_score,
    failed_share,
    failure_cap,
    health_scorer,
)
from agenttel_server.core.health import (
    overall_score as weighted_overall,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency, Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from tests.sli_traffic import write_traffic

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _create_service(
    name: str,
    tier: str = "standard",
    dependencies: list[Dependency] | None = None,
) -> None:
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        dependencies=dependencies or [],
    )
    await storage.save_service(svc)


async def _create_operation(
    service_name: str,
    op_name: str,
    error_rate: float = 0.0,
    latency_p50_ms: float = 50.0,
    latency_p99_ms: float = 200.0,
    throughput_rpm: float = 100.0,
    span_kind: str = "",
) -> None:
    op = Operation(
        name=op_name,
        service_name=service_name,
        error_rate=error_rate,
        latency_p50_ms=latency_p50_ms,
        latency_p99_ms=latency_p99_ms,
        throughput_rpm=throughput_rpm,
        last_seen=datetime.now(timezone.utc),
        span_kind=span_kind,
    )
    await storage.save_operation(op)


async def _create_slo_with_budget(
    service_name: str,
    slo_id: str,
    budget_remaining: float,
    burn_rate: float = 1.0,
) -> None:
    # SLOs use a global ``id`` PK, so different tests using the same
    # ``slo_id`` would collide if test data accumulates. Suffix with a
    # short uuid to keep tests independent without relying on TRUNCATE.
    actual_id = f"{slo_id}-{uuid.uuid4().hex[:8]}"
    slo = SloDefinition(
        id=actual_id,
        name=f"SLO {slo_id}",
        service_name=service_name,
        operation_name=None,
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc),
    )
    await storage.save_slo(slo)
    budget = SloBudget(
        slo_id=actual_id,
        budget_remaining=budget_remaining,
        burn_rate=burn_rate,
        computed_at=datetime.now(timezone.utc),
    )
    await storage.save_slo_budget(budget)


# ---------------------------------------------------------------------------
# Status threshold tests
# ---------------------------------------------------------------------------

class TestStatusThresholds:
    def test_healthy_at_90(self):
        assert _status_from_score(90.0) == "healthy"

    def test_healthy_above_90(self):
        assert _status_from_score(95.5) == "healthy"

    def test_healthy_at_100(self):
        assert _status_from_score(100.0) == "healthy"

    def test_warning_at_70(self):
        assert _status_from_score(70.0) == "warning"

    def test_warning_between_70_90(self):
        assert _status_from_score(85.0) == "warning"

    def test_warning_just_below_90(self):
        assert _status_from_score(89.9) == "warning"

    def test_degraded_at_40(self):
        assert _status_from_score(40.0) == "degraded"

    def test_degraded_between_40_70(self):
        assert _status_from_score(55.0) == "degraded"

    def test_critical_below_40(self):
        assert _status_from_score(39.9) == "critical"

    def test_critical_at_0(self):
        assert _status_from_score(0.0) == "critical"


# ---------------------------------------------------------------------------
# Error rate scoring
# ---------------------------------------------------------------------------

class TestErrorRateScoring:
    @pytest.mark.asyncio
    async def test_zero_error_rate(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.0)
        comp = await health_scorer._score_error_rate("svc-a")
        assert comp.score == 100.0
        assert comp.weight == WEIGHTS["error_rate"]

    @pytest.mark.asyncio
    async def test_small_error_rate(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.01)
        comp = await health_scorer._score_error_rate("svc-a")
        # 100 - (0.01 * 1000) = 90
        assert comp.score == 90.0

    @pytest.mark.asyncio
    async def test_high_error_rate_clamped(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.15)
        comp = await health_scorer._score_error_rate("svc-a")
        # 100 - (0.15 * 1000) = -50 -> clamped to 0
        assert comp.score == 0.0

    @pytest.mark.asyncio
    async def test_average_across_ops(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.02)
        await _create_operation("svc-a", "op2", error_rate=0.04)
        comp = await health_scorer._score_error_rate("svc-a")
        # avg = 0.03, score = 100 - 30 = 70
        assert comp.score == 70.0

    @pytest.mark.asyncio
    async def test_no_operations(self):
        await _create_service("svc-a")
        comp = await health_scorer._score_error_rate("svc-a")
        assert comp.score == 100.0


# ---------------------------------------------------------------------------
# Latency scoring
# ---------------------------------------------------------------------------

class TestLatencyScoring:
    @pytest.mark.asyncio
    async def test_zero_latency(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", latency_p99_ms=0.0)
        comp = await health_scorer._score_latency("svc-a")
        assert comp.score == 100.0

    @pytest.mark.asyncio
    async def test_standard_tier_threshold(self):
        await _create_service("svc-a", tier="standard")
        await _create_operation("svc-a", "op1", latency_p99_ms=1000.0)
        comp = await health_scorer._score_latency("svc-a")
        # 100 * max(0, 1 - 1000/2000) = 100 * 0.5 = 50
        assert comp.score == 50.0

    @pytest.mark.asyncio
    async def test_critical_tier_threshold(self):
        await _create_service("svc-a", tier="critical")
        await _create_operation("svc-a", "op1", latency_p99_ms=250.0)
        comp = await health_scorer._score_latency("svc-a")
        # 100 * max(0, 1 - 250/500) = 100 * 0.5 = 50
        assert comp.score == 50.0

    @pytest.mark.asyncio
    async def test_latency_exceeds_threshold(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", latency_p99_ms=3000.0)
        comp = await health_scorer._score_latency("svc-a")
        # 100 * max(0, 1 - 3000/2000) = 100 * max(0, -0.5) = 0
        assert comp.score == 0.0

    @pytest.mark.asyncio
    async def test_uses_max_p99(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", latency_p99_ms=400.0)
        await _create_operation("svc-a", "op2", latency_p99_ms=1000.0)
        comp = await health_scorer._score_latency("svc-a")
        # max p99 = 1000, threshold = 2000
        # 100 * (1 - 1000/2000) = 50
        assert comp.score == 50.0

    @pytest.mark.asyncio
    async def test_no_operations(self):
        await _create_service("svc-a")
        comp = await health_scorer._score_latency("svc-a")
        assert comp.score == 100.0


# ---------------------------------------------------------------------------
# Throughput stability scoring
# ---------------------------------------------------------------------------

class TestThroughputScoring:
    @pytest.mark.asyncio
    async def test_uniform_throughput(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", throughput_rpm=100.0)
        await _create_operation("svc-a", "op2", throughput_rpm=100.0)
        comp = await health_scorer._score_throughput("svc-a")
        assert comp.score == 100.0

    @pytest.mark.asyncio
    async def test_within_20_percent_deviation(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", throughput_rpm=100.0)
        await _create_operation("svc-a", "op2", throughput_rpm=120.0)
        comp = await health_scorer._score_throughput("svc-a")
        # avg = 110, deviations = [10/110, 10/110] ~ [0.0909, 0.0909]
        # avg_deviation ~ 0.0909, < 0.20 => score = 100
        assert comp.score == 100.0

    @pytest.mark.asyncio
    async def test_high_deviation(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", throughput_rpm=100.0)
        await _create_operation("svc-a", "op2", throughput_rpm=300.0)
        comp = await health_scorer._score_throughput("svc-a")
        # avg = 200, deviations = [100/200, 100/200] = [0.5, 0.5]
        # avg_deviation = 0.5, > 0.20
        # score = max(0, 100 * (1 - (0.5 - 0.20)/0.80)) = 100 * (1 - 0.375) = 62.5
        assert comp.score == 62.5

    @pytest.mark.asyncio
    async def test_extreme_deviation(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", throughput_rpm=10.0)
        await _create_operation("svc-a", "op2", throughput_rpm=200.0)
        comp = await health_scorer._score_throughput("svc-a")
        # avg = 105, deviations = [95/105, 95/105] ~ [0.9048, 0.9048]
        # avg_deviation ~ 0.9048, > 0.20
        # score = max(0, 100 * (1 - (0.9048 - 0.20)/0.80)) = max(0, 100*(1-0.881)) = 11.9
        assert 0.0 <= comp.score <= 20.0

    @pytest.mark.asyncio
    async def test_zero_throughput(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", throughput_rpm=0.0)
        comp = await health_scorer._score_throughput("svc-a")
        assert comp.score == 100.0  # no traffic = cannot assess

    @pytest.mark.asyncio
    async def test_no_operations(self):
        await _create_service("svc-a")
        comp = await health_scorer._score_throughput("svc-a")
        assert comp.score == 100.0


# ---------------------------------------------------------------------------
# SLO compliance scoring
# ---------------------------------------------------------------------------

class TestSloComplianceScoring:
    @pytest.mark.asyncio
    async def test_no_slos(self):
        await _create_service("svc-a")
        comp = await health_scorer._score_slo_compliance("svc-a")
        assert comp.score == 100.0
        assert comp.details["slo_count"] == 0

    @pytest.mark.asyncio
    async def test_full_budget(self):
        await _create_service("svc-a")
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=1.0)
        comp = await health_scorer._score_slo_compliance("svc-a")
        # min(1.0 * 100, 100) = 100
        assert comp.score == 100.0

    @pytest.mark.asyncio
    async def test_partial_budget(self):
        await _create_service("svc-a")
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=0.5)
        comp = await health_scorer._score_slo_compliance("svc-a")
        # min(0.5 * 100, 100) = 50
        assert comp.score == 50.0

    @pytest.mark.asyncio
    async def test_depleted_budget(self):
        await _create_service("svc-a")
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=0.0)
        comp = await health_scorer._score_slo_compliance("svc-a")
        assert comp.score == 0.0

    @pytest.mark.asyncio
    async def test_multiple_slos_averaged(self):
        await _create_service("svc-a")
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=1.0)
        await _create_slo_with_budget("svc-a", "slo-2", budget_remaining=0.5)
        comp = await health_scorer._score_slo_compliance("svc-a")
        # (100 + 50) / 2 = 75
        assert comp.score == 75.0

    @pytest.mark.asyncio
    async def test_budget_over_1_clamped(self):
        await _create_service("svc-a")
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=1.5)
        comp = await health_scorer._score_slo_compliance("svc-a")
        # min(1.5 * 100, 100) = 100
        assert comp.score == 100.0


# ---------------------------------------------------------------------------
# Dependency health scoring
# ---------------------------------------------------------------------------

class TestDependencyHealthScoring:
    @pytest.mark.asyncio
    async def test_no_dependencies(self):
        await _create_service("svc-a")
        comp = await health_scorer._score_dependency_health("svc-a")
        assert comp.score == 100.0

    @pytest.mark.asyncio
    async def test_healthy_dependency(self):
        await _create_service("svc-b")
        await _create_operation("svc-b", "op1", error_rate=0.0, latency_p99_ms=100.0)
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-b")],
        )
        await _create_operation("svc-a", "op1")
        comp = await health_scorer._score_dependency_health("svc-a")
        # svc-b is healthy => dependency score should be high
        assert comp.score >= 90.0

    @pytest.mark.asyncio
    async def test_degraded_dependency(self):
        await _create_service("svc-b")
        await _create_operation("svc-b", "op1", error_rate=0.08, latency_p99_ms=1800.0)
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-b")],
        )
        await _create_operation("svc-a", "op1")
        comp = await health_scorer._score_dependency_health("svc-a")
        # svc-b has high error rate and latency
        assert comp.score < 80.0

    @pytest.mark.asyncio
    async def test_two_level_deep(self):
        # svc-c is healthy
        await _create_service("svc-c")
        await _create_operation("svc-c", "op1", error_rate=0.0, latency_p99_ms=50.0)
        # svc-b depends on svc-c
        await _create_service(
            "svc-b",
            dependencies=[Dependency(source="svc-b", target="svc-c")],
        )
        await _create_operation("svc-b", "op1", error_rate=0.0, latency_p99_ms=100.0)
        # svc-a depends on svc-b
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-b")],
        )
        await _create_operation("svc-a", "op1")
        comp = await health_scorer._score_dependency_health("svc-a")
        assert comp.score >= 80.0

    @pytest.mark.asyncio
    async def test_three_level_deep(self):
        # svc-d
        await _create_service("svc-d")
        await _create_operation("svc-d", "op1", error_rate=0.0)
        # svc-c -> svc-d
        await _create_service(
            "svc-c",
            dependencies=[Dependency(source="svc-c", target="svc-d")],
        )
        await _create_operation("svc-c", "op1", error_rate=0.0)
        # svc-b -> svc-c
        await _create_service(
            "svc-b",
            dependencies=[Dependency(source="svc-b", target="svc-c")],
        )
        await _create_operation("svc-b", "op1", error_rate=0.0)
        # svc-a -> svc-b
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-b")],
        )
        await _create_operation("svc-a", "op1")
        comp = await health_scorer._score_dependency_health("svc-a")
        assert comp.score >= 70.0  # deep but healthy chain

    @pytest.mark.asyncio
    async def test_cycle_detection(self):
        # svc-a -> svc-b -> svc-a (cycle)
        await _create_service(
            "svc-b",
            dependencies=[Dependency(source="svc-b", target="svc-a")],
        )
        await _create_operation("svc-b", "op1", error_rate=0.0)
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-b")],
        )
        await _create_operation("svc-a", "op1")
        # Should not hang or error
        comp = await health_scorer._score_dependency_health("svc-a")
        assert 0.0 <= comp.score <= 100.0

    @pytest.mark.asyncio
    async def test_missing_dependency_service(self):
        # svc-a depends on svc-b but svc-b does not exist
        await _create_service(
            "svc-a",
            dependencies=[Dependency(source="svc-a", target="svc-ghost")],
        )
        await _create_operation("svc-a", "op1")
        comp = await health_scorer._score_dependency_health("svc-a")
        # ghost service returns 0 score (critical)
        assert comp.score == 0.0


# ---------------------------------------------------------------------------
# What it served: the operations requests come into, as the service page counts
# ---------------------------------------------------------------------------

class TestScoresWhatItServed:
    """An Express service: its route served every request and none failed, at 100 ms. Its middleware are
    INTERNAL operations of a fraction of a millisecond, and half its calls out to a slow, failing
    dependency failed. The page's headline counts only the route, and so does the score's error rate and
    latency; the failing calls show as a dependency, named."""

    async def _express(self, name: str = "web") -> None:
        await _create_service(name)
        await _create_operation(name, "GET /users/:id", latency_p99_ms=100.0, throughput_rpm=210.0, span_kind="SERVER")
        await _create_operation(name, "middleware - query", latency_p99_ms=0.05, throughput_rpm=210.0, span_kind="INTERNAL")
        await _create_operation(name, "GET", error_rate=0.5, latency_p99_ms=3000.0, throughput_rpm=40.0, span_kind="CLIENT")

    @pytest.mark.asyncio
    async def test_error_rate_latency_and_throughput_read_the_route(self):
        await self._express()

        assert (await health_scorer._score_error_rate("web")).details == {"avg_error_rate": 0.0, "operations": 1}
        latency = await health_scorer._score_latency("web")
        assert (latency.details["max_p99_ms"], latency.score) == (100.0, 95.0)
        assert (await health_scorer._score_throughput("web")).details["operations"] == 1

    @pytest.mark.asyncio
    async def test_a_failing_call_out_lowers_dependency_health_and_says_so(self):
        await self._express()

        score = await health_scorer.compute_score("web")

        dependency = score.components["dependency_health"]
        assert dependency.score == 0.0  # half the calls failed: scored as a 50% error rate is
        assert dependency.details["failing_calls_out"] == [{"operation": "GET", "error_rate": 0.5}]
        assert score.components["error_rate"].score == 100.0
        # Not capped as a service with failing requests: none of its requests failed.
        assert score.overall_score == pytest.approx(100 - 100 * WEIGHTS["dependency_health"] - 0.25 * 5)

    @pytest.mark.asyncio
    async def test_a_service_that_only_calls_out_is_scored_on_its_calls(self):
        await _create_service("worker")
        await _create_operation("worker", "GET", error_rate=0.01, latency_p99_ms=200.0, span_kind="CLIENT")

        score = await health_scorer.compute_score("worker")

        assert score.components["error_rate"].score == 90.0
        assert "failing_calls_out" not in score.components["dependency_health"].details
        assert score.overall_score <= MAX_WITH_FAILURES


# ---------------------------------------------------------------------------
# Overall composite scoring
# ---------------------------------------------------------------------------

class TestCompositeScoring:
    @pytest.mark.asyncio
    async def test_perfect_health(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.0, latency_p99_ms=50.0)
        score = await health_scorer.compute_score("svc-a")
        assert score.overall_score >= 90.0
        assert score.status == "healthy"
        assert "error_rate" in score.components
        assert "latency" in score.components
        assert "throughput" in score.components
        assert "slo_compliance" in score.components
        assert "dependency_health" in score.components

    @pytest.mark.asyncio
    async def test_degraded_service(self):
        await _create_service("svc-a")
        await _create_operation(
            "svc-a", "op1",
            error_rate=0.05,
            latency_p99_ms=1500.0,
        )
        await _create_slo_with_budget("svc-a", "slo-1", budget_remaining=0.3)
        score = await health_scorer.compute_score("svc-a")
        assert score.overall_score < 70.0
        assert score.status in ("degraded", "critical")

    @pytest.mark.asyncio
    async def test_failing_requests_are_never_fully_healthy(self):
        """A share of failures too small to move the rounded score used to score 100."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.00001, latency_p99_ms=0.0)
        await _create_operation("svc-a", "op2", error_rate=0.0, latency_p99_ms=0.0)
        score = await health_scorer.compute_score("svc-a")
        assert score.overall_score == MAX_WITH_FAILURES == 99.0

    @pytest.mark.asyncio
    async def test_a_service_where_every_request_fails_scores_0(self):
        """Its other parts are perfect, which used to leave it at 70."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=1.0, latency_p99_ms=0.0)
        score = await health_scorer.compute_score("svc-a")
        assert score.overall_score == 0.0
        assert score.status == "critical"

    @pytest.mark.asyncio
    async def test_half_the_requests_failing_scores_no_more_than_50(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=1.0, latency_p99_ms=0.0, throughput_rpm=100.0)
        await _create_operation("svc-a", "op2", error_rate=0.0, latency_p99_ms=0.0, throughput_rpm=100.0)
        assert (await health_scorer.compute_score("svc-a")).overall_score <= 50.0

    @pytest.mark.asyncio
    async def test_a_dependency_where_every_request_fails_brings_its_caller_down(self):
        await _create_service("db")
        await _create_operation("db", "query", error_rate=1.0, latency_p99_ms=0.0)
        await _create_service("api", dependencies=[Dependency(source="api", target="db")])
        await _create_operation("api", "op1", error_rate=0.0, latency_p99_ms=0.0)
        score = await health_scorer.compute_score("api")
        assert score.components["dependency_health"].score == 0.0
        assert score.overall_score == pytest.approx(100 - 100 * WEIGHTS["dependency_health"])

    @pytest.mark.asyncio
    async def test_no_failures_can_still_score_100(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.0, latency_p99_ms=0.0)
        assert (await health_scorer.compute_score("svc-a")).overall_score == 100.0

    @pytest.mark.asyncio
    async def test_weights_sum_to_one(self):
        total = sum(WEIGHTS.values())
        assert abs(total - 1.0) < 1e-9

    @pytest.mark.asyncio
    async def test_nonexistent_service(self):
        score = await health_scorer.compute_score("does-not-exist")
        assert score.overall_score == 0.0
        assert score.status == "critical"

    @pytest.mark.asyncio
    async def test_score_clamped_0_100(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.0, latency_p99_ms=0.0)
        score = await health_scorer.compute_score("svc-a")
        assert 0.0 <= score.overall_score <= 100.0

    @pytest.mark.asyncio
    async def test_compute_all_scores(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        await _create_service("svc-b")
        await _create_operation("svc-b", "op1")
        all_scores = await health_scorer.compute_all_scores()
        assert "svc-a" in all_scores
        assert "svc-b" in all_scores
        assert isinstance(all_scores["svc-a"], HealthScore)


# ---------------------------------------------------------------------------
# Health score history in storage
# ---------------------------------------------------------------------------

class TestHealthTrendStorage:
    @pytest.mark.asyncio
    async def test_returns_only_snapshots_since_the_cutoff(self):
        await _create_service("svc-a")
        now = datetime.now(timezone.utc)
        for overall_score, hours_ago in ((50.0, 48), (90.0, 1)):
            await storage.save_health_score(
                service_name="svc-a",
                overall_score=overall_score,
                status="degraded",
                components="{}",
                computed_at=(now - timedelta(hours=hours_ago)).isoformat(),
            )

        trend = await storage.get_health_trend("svc-a", (now - timedelta(hours=24)).isoformat())

        assert [point["overall_score"] for point in trend] == [90.0]


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------

class TestHealthAPI:
    @pytest.mark.asyncio
    async def test_get_all_services_empty(self, client):
        resp = await client.get("/api/health/services")
        assert resp.status_code == 200
        data = resp.json()
        assert data["data"] == []

    @pytest.mark.asyncio
    async def test_get_all_services(self, client):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        resp = await client.get("/api/health/services")
        assert resp.status_code == 200
        items = resp.json()["data"]
        assert isinstance(items, list)
        assert any(hs["service_name"] == "svc-a" for hs in items)
        assert "overall_score" in items[0]

    @pytest.mark.asyncio
    async def test_topology_uses_the_same_health_as_the_services_list(self, client, memory_telemetry_store):
        """The map called a 250 ms service degraded while the list called it healthy."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", latency_p99_ms=250.0)
        # Enough requests in the range for the list to score it, none failed: the scorer's score stands.
        await write_traffic(memory_telemetry_store, "svc-a", "op1", requests=100)
        health = {
            hs["service_name"]: hs
            for hs in (await client.get("/api/health/services")).json()["data"]
        }
        nodes = {
            n["id"]: n for n in (await client.get("/api/topology")).json()["data"]["nodes"]
        }
        listed = {s["name"]: s for s in (await client.get("/api/services")).json()["data"]}
        # The status is the service summary's (its SLOs'), the same on the map and the list.
        assert nodes["svc-a"]["status"] == listed["svc-a"]["status"] == "no_slo"
        assert nodes["svc-a"]["health_score"] == pytest.approx(health["svc-a"]["overall_score"])
        assert listed["svc-a"]["health_score"] == pytest.approx(health["svc-a"]["overall_score"])

    @pytest.mark.asyncio
    async def test_get_single_service(self, client):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        resp = await client.get("/api/health/services/svc-a")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["service_name"] == "svc-a"
        assert "components" in data
        assert "error_rate" in data["components"]

    @pytest.mark.asyncio
    async def test_get_single_service_not_found(self, client):
        resp = await client.get("/api/health/services/nope")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_reading_the_score_records_nothing(self, client):
        """A read that saved a snapshot added a row each time."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        for _ in range(3):
            assert (await client.get("/api/health/services/svc-a")).status_code == 200
        assert await storage.get_health_trend("svc-a", "2020-01-01") == []

    @pytest.mark.asyncio
    async def test_the_score_history_route_is_gone(self, client):
        await _create_service("svc-a")
        assert (await client.get("/api/health/services/svc-a/trend")).status_code == 404

    @pytest.mark.asyncio
    async def test_summary_empty(self, client):
        resp = await client.get("/api/health/summary")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total_services"] == 0

    @pytest.mark.asyncio
    async def test_summary_with_services(self, client):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", error_rate=0.0)
        await _create_service("svc-b")
        await _create_operation("svc-b", "op1", error_rate=0.05)
        resp = await client.get("/api/health/summary")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total_services"] == 2
        assert "average_score" in data
        assert "status_counts" in data
        assert "worst_services" in data
        assert "best_services" in data
        # worst_services should list svc-b first (higher error rate)
        assert data["worst_services"][0]["service_name"] == "svc-b"


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------

class TestModels:
    def test_component_score_model(self):
        comp = ComponentScore(
            name="error_rate", score=85.0, weight=0.30, details={"foo": "bar"}
        )
        assert comp.name == "error_rate"
        assert comp.score == 85.0
        d = comp.model_dump()
        assert d["weight"] == 0.30

    def test_health_score_model(self):
        hs = HealthScore(
            service_name="svc-a",
            overall_score=92.0,
            status="healthy",
            components={},
            computed_at=datetime.now(timezone.utc).isoformat(),
        )
        assert hs.service_name == "svc-a"
        d = hs.model_dump()
        assert "overall_score" in d


# ---------------------------------------------------------------------------
# The cap on a score with failed requests
# ---------------------------------------------------------------------------

def _perfect() -> dict[str, ComponentScore]:
    return {name: ComponentScore(name=name, score=100.0, weight=weight) for name, weight in WEIGHTS.items()}


class TestFailureCap:
    @pytest.mark.parametrize(
        ("error_rate", "cap"),
        [
            (1.0, 0.0),  # every request failed
            (0.5, 50.0),
            (0.07, 93.0),  # 1 - 0.07 is 0.9299... in floats: still 93
            (0.125, 87.0),  # 87.5% succeeded: the whole percentage below it
            (0.009, 99.0),
            (0.00001, MAX_WITH_FAILURES),  # the 99 cap still holds for a tiny share
        ],
    )
    def test_the_cap_is_the_whole_percentage_that_succeeded(self, error_rate: float, cap: float):
        assert failure_cap(error_rate) == cap

    def test_failed_requests_cap_the_overall(self):
        assert weighted_overall(_perfect(), failing=True, error_rate=1.0) == 0.0
        assert weighted_overall(_perfect(), failing=True, error_rate=0.5) == 50.0
        assert weighted_overall(_perfect(), failing=True, error_rate=0.00001) == MAX_WITH_FAILURES

    def test_a_lower_weighted_sum_stands(self):
        parts = _perfect()
        parts["latency"] = parts["latency"].model_copy(update={"score": 0.0})
        assert weighted_overall(parts, failing=True, error_rate=0.01) == pytest.approx(100 - 100 * WEIGHTS["latency"])

    def test_no_failures_leave_the_overall_unchanged(self):
        assert weighted_overall(_perfect(), failing=False, error_rate=0.0) == 100.0

    def test_the_failed_share_weighs_each_operation_by_its_throughput(self):
        busy = Operation(name="a", service_name="s", error_rate=0.0, throughput_rpm=300.0)
        quiet = Operation(name="b", service_name="s", error_rate=1.0, throughput_rpm=100.0)
        assert failed_share([busy, quiet]) == pytest.approx(0.25)
        idle = [busy.model_copy(update={"throughput_rpm": 0.0}), quiet.model_copy(update={"throughput_rpm": 0.0})]
        assert failed_share(idle) == pytest.approx(0.5)  # none has throughput: the mean
        assert failed_share([]) == 0.0
