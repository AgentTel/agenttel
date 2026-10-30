"""Tests for the service health scoring engine."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.core.health import (
    WEIGHTS,
    ComponentScore,
    HealthScore,
    _status_from_score,
    health_scorer,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency, Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType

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
) -> None:
    op = Operation(
        name=op_name,
        service_name=service_name,
        error_rate=error_rate,
        latency_p50_ms=latency_p50_ms,
        latency_p99_ms=latency_p99_ms,
        throughput_rpm=throughput_rpm,
        last_seen=datetime.now(timezone.utc),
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
# Health trend storage and retrieval
# ---------------------------------------------------------------------------

class TestHealthTrend:
    @pytest.mark.asyncio
    async def test_save_and_retrieve(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        score = await health_scorer.compute_score("svc-a")
        await health_scorer.save_snapshot(score)
        trend = await health_scorer.get_health_trend("svc-a", hours=1)
        assert len(trend) == 1
        assert trend[0]["overall_score"] == score.overall_score

    @pytest.mark.asyncio
    async def test_multiple_snapshots(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        # Save three snapshots
        for _ in range(3):
            score = await health_scorer.compute_score("svc-a")
            await health_scorer.save_snapshot(score)
        trend = await health_scorer.get_health_trend("svc-a", hours=1)
        assert len(trend) == 3

    @pytest.mark.asyncio
    async def test_trend_filters_by_time(self):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        # Save an old snapshot manually
        old_time = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
        await storage.save_health_score(
            service_name="svc-a",
            overall_score=50.0,
            status="degraded",
            components="{}",
            computed_at=old_time,
        )
        # Save a recent one
        score = await health_scorer.compute_score("svc-a")
        await health_scorer.save_snapshot(score)
        # Only recent should come back with hours=24
        trend = await health_scorer.get_health_trend("svc-a", hours=24)
        assert len(trend) == 1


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
    async def test_topology_uses_the_same_health_as_the_services_list(self, client):
        """The map called a 250 ms service degraded while the list called it healthy (D1)."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1", latency_p99_ms=250.0)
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
    async def test_get_trend(self, client):
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        # Create a snapshot first
        score = await health_scorer.compute_score("svc-a")
        await health_scorer.save_snapshot(score)
        resp = await client.get("/api/health/services/svc-a/trend?hours=1")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) >= 1

    @pytest.mark.asyncio
    async def test_reading_the_score_records_nothing_and_the_trend_is_the_workers(
        self, client, monkeypatch, isolated_test_tenant,
    ):
        """The page asks every 15 s: a read that saved a snapshot added a row each time.
        The trend is what the worker's hourly pass records."""
        await _create_service("svc-a")
        await _create_operation("svc-a", "op1")
        for _ in range(3):
            assert (await client.get("/api/health/services/svc-a")).status_code == 200
        assert (await client.get("/api/health/services/svc-a/trend?hours=1")).json()["data"] == []

        async def only_this_tenant():
            return [isolated_test_tenant]

        monkeypatch.setattr(storage, "list_active_tenant_ids", only_this_tenant)
        await health_scorer.snapshot_all_tenants()  # the worker's hourly pass
        [point] = (await client.get("/api/health/services/svc-a/trend?hours=1")).json()["data"]
        assert 0 <= point["overall_score"] <= 100

    @pytest.mark.asyncio
    async def test_get_trend_not_found(self, client):
        resp = await client.get("/api/health/services/nope/trend")
        assert resp.status_code == 404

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
