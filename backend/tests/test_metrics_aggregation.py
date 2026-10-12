"""Tests for the metrics aggregation pipeline — timeseries, rollups, and API."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.core.metrics import metrics_aggregator
from agenttel_server.data.storage import storage

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _utc(**kwargs: int) -> datetime:
    """Build a UTC datetime for 2025-01-15 with optional hour/minute/second."""
    return datetime(2025, 1, 15, **kwargs, tzinfo=timezone.utc)


# Per-test unique service name (rollup compute is intentionally global across
# tenants; using a unique service name per test avoids cross-test data
# pollution at the rollup layer).
TEST_SERVICE = "payment-service"


@pytest.fixture(autouse=True)
def _set_test_service():
    global TEST_SERVICE
    TEST_SERVICE = f"payment-service-{uuid.uuid4().hex[:8]}"
    yield


async def _seed_timeseries(
    service: str | None = None,
    operation: str = "POST /pay",
    metric: str = "error_rate",
    values: list[tuple[datetime, float]] | None = None,
) -> None:
    """Insert a list of (datetime, value) pairs into the timeseries table."""
    if service is None:
        service = TEST_SERVICE
    if values is None:
        values = [
            (_utc(hour=10, minute=0, second=0), 0.01),
            (_utc(hour=10, minute=0, second=30), 0.02),
            (_utc(hour=10, minute=1, second=0), 0.05),
            (_utc(hour=10, minute=1, second=30), 0.03),
            (_utc(hour=10, minute=2, second=0), 0.04),
        ]
    for ts, val in values:
        await storage.record_timeseries(
            service, operation, metric, val, ts.isoformat()
        )


# ===========================================================================
# Unit tests — MetricsAggregator
# ===========================================================================


class TestRecordMetrics:
    """Verify that record() writes to both tables."""

    @pytest.mark.asyncio
    async def test_record_creates_timeseries_entry(self):
        agg = metrics_aggregator
        ts = _utc(hour=10)
        await agg.record("svc", "op", "error_rate", 0.05, recorded_at=ts)

        rows = await storage.query_timeseries_raw("svc", "op", "error_rate",
                                                   "2025-01-15T00:00:00",
                                                   "2025-01-16T00:00:00")
        assert len(rows) == 1
        assert rows[0]["value"] == 0.05

    @pytest.mark.asyncio
    async def test_record_updates_current_metrics(self):
        agg = metrics_aggregator
        await agg.record("svc", "op", "latency_p50_ms", 42.0, recorded_at=_utc(hour=10))

        current = await storage.get_metrics("svc", "op")
        assert current is not None
        assert current["latency_p50_ms"] == 42.0

    @pytest.mark.asyncio
    async def test_record_multiple_values_appends(self):
        agg = metrics_aggregator
        await agg.record("svc", "op", "throughput_rpm", 100.0, recorded_at=_utc(hour=10))
        await agg.record("svc", "op", "throughput_rpm", 200.0, recorded_at=_utc(hour=11))

        rows = await storage.query_timeseries_raw("svc", "op", "throughput_rpm",
                                                   "2025-01-15T00:00:00",
                                                   "2025-01-16T00:00:00")
        assert len(rows) == 2
        assert rows[0]["value"] == 100.0
        assert rows[1]["value"] == 200.0

    @pytest.mark.asyncio
    async def test_record_defaults_to_utc_now(self):
        """When no recorded_at is given, the timestamp should be very recent."""
        agg = metrics_aggregator
        before = datetime.now(timezone.utc)
        await agg.record("svc", "op", "request_count", 1.0)
        after = datetime.now(timezone.utc)

        rows = await storage.query_timeseries_raw(
            "svc", "op", "request_count",
            before.isoformat(), after.isoformat(),
        )
        assert len(rows) == 1


class TestRollup:
    """Verify rollup aggregation logic."""

    @pytest.mark.asyncio
    async def test_rollup_1m_correct_aggregation(self):
        """Two data points in the same 1-min bucket should aggregate."""
        await _seed_timeseries(values=[
            (_utc(hour=10, minute=0, second=0), 2.0),
            (_utc(hour=10, minute=0, second=30), 8.0),
        ])
        count = await metrics_aggregator.rollup("1m")
        assert count >= 1

        rollups = await storage.query_timeseries_rollup(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2025-01-15T09:00:00", "2025-01-15T11:00:00", "1m",
        )
        assert len(rollups) >= 1
        bucket = rollups[0]
        assert bucket["min"] == 2.0
        assert bucket["max"] == 8.0
        assert bucket["avg"] == pytest.approx(5.0)
        assert bucket["count"] == 2

    @pytest.mark.asyncio
    async def test_rollup_5m_groups_multiple_minutes(self):
        """Data spanning 5 minutes should collapse into one 5m bucket."""
        values = [
            (_utc(hour=10, minute=0, second=0), 1.0),
            (_utc(hour=10, minute=1, second=0), 2.0),
            (_utc(hour=10, minute=2, second=0), 3.0),
            (_utc(hour=10, minute=3, second=0), 4.0),
            (_utc(hour=10, minute=4, second=0), 5.0),
        ]
        await _seed_timeseries(values=values)
        count = await metrics_aggregator.rollup("5m")
        assert count >= 1

        rollups = await storage.query_timeseries_rollup(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2025-01-15T09:00:00", "2025-01-15T11:00:00", "5m",
        )
        assert len(rollups) == 1
        bucket = rollups[0]
        assert bucket["min"] == 1.0
        assert bucket["max"] == 5.0
        assert bucket["avg"] == pytest.approx(3.0)
        assert bucket["count"] == 5

    @pytest.mark.asyncio
    async def test_rollup_1h_resolution(self):
        """All data within the same hour should be in one 1h bucket."""
        values = [
            (_utc(hour=10, minute=0), 10.0),
            (_utc(hour=10, minute=30), 20.0),
            (_utc(hour=10, minute=59), 30.0),
        ]
        await _seed_timeseries(values=values)
        count = await metrics_aggregator.rollup("1h")
        assert count >= 1

        rollups = await storage.query_timeseries_rollup(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2025-01-15T09:00:00", "2025-01-15T12:00:00", "1h",
        )
        assert len(rollups) == 1
        assert rollups[0]["min"] == 10.0
        assert rollups[0]["max"] == 30.0
        assert rollups[0]["count"] == 3

    @pytest.mark.asyncio
    async def test_rollup_invalid_resolution_raises(self):
        with pytest.raises(ValueError, match="Unsupported resolution"):
            await metrics_aggregator.rollup("10s")

    @pytest.mark.asyncio
    async def test_rollup_upserts_on_repeat(self):
        """Running rollup twice should update, not duplicate, buckets."""
        await _seed_timeseries(values=[
            (_utc(hour=10, minute=0, second=0), 5.0),
        ])
        await metrics_aggregator.rollup("1m")
        await metrics_aggregator.rollup("1m")

        rollups = await storage.query_timeseries_rollup(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2025-01-15T09:00:00", "2025-01-15T11:00:00", "1m",
        )
        # Should be exactly 1 bucket, not duplicated
        assert len(rollups) == 1

    @pytest.mark.asyncio
    async def test_rollup_sum_value(self):
        """Verify sum_value is computed correctly."""
        await _seed_timeseries(values=[
            (_utc(hour=10, minute=0, second=0), 3.0),
            (_utc(hour=10, minute=0, second=15), 7.0),
            (_utc(hour=10, minute=0, second=45), 10.0),
        ])
        await metrics_aggregator.rollup("1m")

        rollups = await storage.query_timeseries_rollup(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2025-01-15T09:00:00", "2025-01-15T11:00:00", "1m",
        )
        assert len(rollups) >= 1
        assert rollups[0]["sum"] == pytest.approx(20.0)


class TestQueryTimeseries:
    """Verify query_timeseries for both raw and rollup modes."""

    @pytest.mark.asyncio
    async def test_query_raw_returns_data_in_range(self):
        await _seed_timeseries()

        result = await metrics_aggregator.query_timeseries(
            TEST_SERVICE, "POST /pay", "error_rate",
            _utc(hour=10, minute=0), _utc(hour=10, minute=1),
        )
        # Should include points at 10:00:00 and 10:00:30 and 10:01:00
        assert len(result) == 3
        for row in result:
            assert "timestamp" in row
            assert "value" in row

    @pytest.mark.asyncio
    async def test_query_raw_excludes_out_of_range(self):
        await _seed_timeseries()

        result = await metrics_aggregator.query_timeseries(
            TEST_SERVICE, "POST /pay", "error_rate",
            _utc(hour=11, minute=0), _utc(hour=12, minute=0),
        )
        assert len(result) == 0

    @pytest.mark.asyncio
    async def test_query_with_resolution_returns_rollup_format(self):
        await _seed_timeseries(values=[
            (_utc(hour=10, minute=0, second=0), 1.0),
            (_utc(hour=10, minute=0, second=30), 3.0),
        ])
        await metrics_aggregator.rollup("1m")

        result = await metrics_aggregator.query_timeseries(
            TEST_SERVICE, "POST /pay", "error_rate",
            _utc(hour=9), _utc(hour=11),
            resolution="1m",
        )
        assert len(result) >= 1
        row = result[0]
        assert "bucket_start" in row
        assert "min" in row
        assert "max" in row
        assert "avg" in row
        assert "count" in row

    @pytest.mark.asyncio
    async def test_query_raw_order_is_chronological(self):
        await _seed_timeseries(values=[
            (_utc(hour=10, minute=5), 5.0),
            (_utc(hour=10, minute=0), 1.0),
            (_utc(hour=10, minute=3), 3.0),
        ])

        result = await metrics_aggregator.query_timeseries(
            TEST_SERVICE, "POST /pay", "error_rate",
            _utc(hour=9), _utc(hour=11),
        )
        values = [r["value"] for r in result]
        assert values == [1.0, 3.0, 5.0]


class TestDashboardSummary:
    """Verify query_dashboard_summary returns structured output."""

    @pytest.mark.asyncio
    async def test_summary_with_recent_data(self):
        # Insert data that is "recent" (within 1 hour of now)
        now = datetime.now(timezone.utc)
        values = [
            (now - timedelta(minutes=30), 0.01),
            (now - timedelta(minutes=20), 0.03),
            (now - timedelta(minutes=10), 0.02),
        ]
        await _seed_timeseries(service="svc-a", operation="GET /health",
                               metric="error_rate", values=values)

        summary = await metrics_aggregator.query_dashboard_summary("svc-a")
        assert summary["service_name"] == "svc-a"
        assert summary["window"] == "1h"
        assert "GET /health" in summary["operations"]
        op_metrics = summary["operations"]["GET /health"]
        assert "error_rate" in op_metrics
        stats = op_metrics["error_rate"]
        assert stats["count"] == 3
        assert stats["min"] == pytest.approx(0.01)
        assert stats["max"] == pytest.approx(0.03)

    @pytest.mark.asyncio
    async def test_summary_empty_when_no_data(self):
        summary = await metrics_aggregator.query_dashboard_summary("no-such-service")
        assert summary["operations"] == {}

    @pytest.mark.asyncio
    async def test_summary_multiple_operations(self):
        now = datetime.now(timezone.utc)
        await _seed_timeseries(service="svc-b", operation="op1",
                               metric="latency_p50_ms",
                               values=[(now - timedelta(minutes=5), 50.0)])
        await _seed_timeseries(service="svc-b", operation="op2",
                               metric="latency_p50_ms",
                               values=[(now - timedelta(minutes=5), 80.0)])

        summary = await metrics_aggregator.query_dashboard_summary("svc-b")
        assert "op1" in summary["operations"]
        assert "op2" in summary["operations"]


class TestCleanup:
    """Verify cleanup removes old raw data but keeps rollups."""

    @pytest.mark.asyncio
    async def test_cleanup_deletes_old_raw_data(self):
        old_ts = datetime.now(timezone.utc) - timedelta(days=10)
        await _seed_timeseries(values=[(old_ts, 0.99)])

        result = await metrics_aggregator.cleanup(retention_days=7)
        # cleanup is intentionally global (no tenant filter), so the count
        # may include rows from other tests' tenants. We only need to confirm
        # at least one row was removed and that *this* test's row is gone.
        assert result["raw_deleted"] >= 1

        # Verify the raw data this test seeded is gone
        rows = await storage.query_timeseries_raw(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2000-01-01T00:00:00", "2099-01-01T00:00:00",
        )
        assert len(rows) == 0

    @pytest.mark.asyncio
    async def test_cleanup_keeps_recent_raw_data(self):
        recent_ts = datetime.now(timezone.utc) - timedelta(days=1)
        await _seed_timeseries(values=[(recent_ts, 0.05)])

        result = await metrics_aggregator.cleanup(retention_days=7)
        assert result["raw_deleted"] == 0

        rows = await storage.query_timeseries_raw(
            TEST_SERVICE, "POST /pay", "error_rate",
            "2000-01-01T00:00:00", "2099-01-01T00:00:00",
        )
        assert len(rows) == 1

    @pytest.mark.asyncio
    async def test_cleanup_keeps_rollups_longer(self):
        """Rollups should only be deleted if older than 10x retention (min 90 days)."""
        # Insert a rollup from 30 days ago — should NOT be deleted with 7-day retention
        ts_30d_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        await storage.upsert_rollup(
            "svc", "op", "error_rate", "1m",
            ts_30d_ago, 0.01, 0.05, 0.03, 0.09, 3,
        )
        await storage.commit()

        result = await metrics_aggregator.cleanup(retention_days=7)
        assert result["rollup_deleted"] == 0


# ===========================================================================
# API endpoint tests
# ===========================================================================


class TestMetricsAPI:
    """Integration tests for the metrics REST endpoints."""

    @pytest.mark.asyncio
    async def test_get_current_metrics(self, client: AsyncClient):
        await storage.record_metrics("svc", "op", {"error_rate": 0.05, "latency_p50_ms": 120.0})

        resp = await client.get("/api/metrics/svc/op")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["error_rate"] == 0.05
        assert data["latency_p50_ms"] == 120.0

    @pytest.mark.asyncio
    async def test_get_current_metrics_404(self, client: AsyncClient):
        resp = await client.get("/api/metrics/nonexistent/op")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_timeseries_endpoint_raw(self, client: AsyncClient):
        ts = _utc(hour=10, minute=0)
        await storage.record_timeseries("svc", "op", "error_rate", 0.05, ts.isoformat())

        resp = await client.get(
            "/api/metrics/svc/timeseries",
            params={
                "metric": "error_rate",
                "operation": "op",
                "start": "2025-01-15T09:00:00+00:00",
                "end": "2025-01-15T11:00:00+00:00",
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) == 1
        assert data[0]["value"] == 0.05

    @pytest.mark.asyncio
    async def test_timeseries_endpoint_with_resolution(self, client: AsyncClient):
        await _seed_timeseries(service="svc", operation="op", values=[
            (_utc(hour=10, minute=0, second=0), 1.0),
            (_utc(hour=10, minute=0, second=30), 3.0),
        ])
        await metrics_aggregator.rollup("1m")

        resp = await client.get(
            "/api/metrics/svc/timeseries",
            params={
                "metric": "error_rate",
                "operation": "op",
                "start": "2025-01-15T09:00:00+00:00",
                "end": "2025-01-15T11:00:00+00:00",
                "resolution": "1m",
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert len(data) >= 1
        assert "bucket_start" in data[0]

    @pytest.mark.asyncio
    async def test_timeseries_bad_resolution(self, client: AsyncClient):
        resp = await client.get(
            "/api/metrics/svc/timeseries",
            params={
                "metric": "error_rate",
                "operation": "op",
                "start": "2025-01-15T09:00:00",
                "end": "2025-01-15T10:00:00",
                "resolution": "10s",
            },
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_timeseries_bad_date_format(self, client: AsyncClient):
        resp = await client.get(
            "/api/metrics/svc/timeseries",
            params={
                "metric": "error_rate",
                "operation": "op",
                "start": "not-a-date",
                "end": "2025-01-15T10:00:00",
            },
        )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_dashboard_summary_endpoint(self, client: AsyncClient):
        now = datetime.now(timezone.utc)
        await _seed_timeseries(
            service="my-svc", operation="GET /foo", metric="error_rate",
            values=[(now - timedelta(minutes=5), 0.02)],
        )

        resp = await client.get("/api/metrics/my-svc/summary")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["service_name"] == "my-svc"
        assert "operations" in data

    @pytest.mark.asyncio
    async def test_rollup_endpoint(self, client: AsyncClient):
        await _seed_timeseries(service="svc", operation="op", values=[
            (_utc(hour=10, minute=0, second=0), 1.0),
        ])

        resp = await client.post("/api/metrics/rollup", params={"resolution": "1m"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["resolution"] == "1m"
        assert data["buckets_written"] >= 1

    @pytest.mark.asyncio
    async def test_rollup_endpoint_invalid_resolution(self, client: AsyncClient):
        resp = await client.post("/api/metrics/rollup", params={"resolution": "99x"})
        assert resp.status_code == 400
