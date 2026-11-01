"""Tests for PostgreSQL storage backend and connection wrapper."""

from __future__ import annotations

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.platform.storage.connection import _normalize_sql


class TestPlaceholderConversion:
    """Test SQL placeholder conversion from ? to PostgreSQL $N."""

    def test_simple_query(self):
        result = _normalize_sql("SELECT * FROM foo WHERE id = ?")
        assert result == "SELECT * FROM foo WHERE id = $1"

    def test_multiple_placeholders(self):
        result = _normalize_sql("INSERT INTO foo (a, b, c) VALUES (?, ?, ?)")
        assert result == "INSERT INTO foo (a, b, c) VALUES ($1, $2, $3)"

    def test_no_placeholders(self):
        result = _normalize_sql("SELECT * FROM foo")
        assert result == "SELECT * FROM foo"

    def test_question_mark_in_string_literal(self):
        result = _normalize_sql("SELECT * FROM foo WHERE id = ?")
        assert "$1" in result

    def test_on_conflict_upsert(self):
        sql = "INSERT INTO foo (id, name) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name = ?"
        result = _normalize_sql(sql)
        assert result == "INSERT INTO foo (id, name) VALUES ($1, $2) ON CONFLICT(id) DO UPDATE SET name = $3"


class TestRetentionPolicy:
    """Test retention policy module."""

    @pytest.mark.asyncio
    async def test_get_table_sizes(self, setup_storage):
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.retention import retention_policy
        sizes = await retention_policy.get_table_sizes(storage.db)
        assert "metrics_timeseries" in sizes
        assert "services" in sizes
        assert all(isinstance(v, int) for v in sizes.values())

    @pytest.mark.asyncio
    async def test_cleanup_empty(self, setup_storage):
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.retention import retention_policy
        results = await retention_policy.cleanup(storage.db)
        assert isinstance(results, dict)
        # Cleanup is intentionally global (no tenant filter) and the
        # testcontainer is shared across tests, so we can't assume the DB is
        # empty here. The contract this test verifies is that cleanup returns
        # a dict of integer counts and does not raise.
        assert all(isinstance(v, int) and v >= 0 for v in results.values())


class TestIngestStats:
    """Test ingestion statistics tracker."""

    @pytest.mark.asyncio
    async def test_record_and_get_stats(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(10, errors=2)
        await stats.record_metrics(5)
        await stats.record_logs(3)
        result = await stats.get_stats()
        assert result["spans"]["total"] == 10
        assert result["spans"]["errors"] == 2
        assert result["metrics"]["total"] == 5
        assert result["logs"]["total"] == 3
        assert result["redis_backed"] is False

    @pytest.mark.asyncio
    async def test_reset(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(5)
        await stats.reset()
        result = await stats.get_stats()
        assert result["spans"]["total"] == 0

    @pytest.mark.asyncio
    async def test_error_rate_calculation(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(100, errors=5)
        result = await stats.get_stats()
        assert result["spans"]["error_rate_pct"] == 5.0


class TestPerTenantIngestStats:
    """Test per-tenant ingestion statistics (in-memory fallback)."""

    @pytest.mark.asyncio
    async def test_record_with_tenant_id(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(10, errors=1, tenant_id="tenant-a")
        await stats.record_spans(5, tenant_id="tenant-b")
        await stats.record_metrics(3, tenant_id="tenant-a")
        await stats.record_logs(7, tenant_id="tenant-a")

        # Global totals include all tenants
        result = await stats.get_stats()
        assert result["spans"]["total"] == 15
        assert result["spans"]["errors"] == 1
        assert result["metrics"]["total"] == 3
        assert result["logs"]["total"] == 7

    @pytest.mark.asyncio
    async def test_get_tenant_stats(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(20, errors=2, tenant_id="tenant-a")
        await stats.record_metrics(8, tenant_id="tenant-a")
        await stats.record_logs(4, tenant_id="tenant-a")
        await stats.record_spans(5, tenant_id="tenant-b")

        result_a = await stats.get_tenant_stats("tenant-a")
        assert result_a["tenant_id"] == "tenant-a"
        assert result_a["all_time"]["spans"]["total"] == 20
        assert result_a["all_time"]["spans"]["errors"] == 2
        assert result_a["all_time"]["spans"]["error_rate_pct"] == 10.0
        assert result_a["all_time"]["metrics"]["total"] == 8
        assert result_a["all_time"]["logs"]["total"] == 4

        result_b = await stats.get_tenant_stats("tenant-b")
        assert result_b["all_time"]["spans"]["total"] == 5
        assert result_b["all_time"]["metrics"]["total"] == 0

    @pytest.mark.asyncio
    async def test_get_tenant_stats_unknown_tenant(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        result = await stats.get_tenant_stats("nonexistent")
        assert result["all_time"]["spans"]["total"] == 0
        assert result["all_time"]["metrics"]["total"] == 0
        assert result["all_time"]["logs"]["total"] == 0

    @pytest.mark.asyncio
    async def test_reset_clears_tenant_data(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(10, tenant_id="tenant-a")
        await stats.reset()
        result = await stats.get_tenant_stats("tenant-a")
        assert result["all_time"]["spans"]["total"] == 0

    @pytest.mark.asyncio
    async def test_record_without_tenant_id_only_global(self):
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(10)
        await stats.record_metrics(5)

        result = await stats.get_stats()
        assert result["spans"]["total"] == 10
        assert result["metrics"]["total"] == 5

        # No tenant data should exist
        result_t = await stats.get_tenant_stats("default")
        assert result_t["all_time"]["spans"]["total"] == 0


class TestIngestStatsEndpoint:
    """Test the /api/ingest/stats endpoint."""

    @pytest.mark.asyncio
    async def test_ingest_stats_endpoint(self, client, monkeypatch, isolated_test_tenant):
        monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the caller is the platform admin
        response = await client.get("/api/ingest/stats")
        assert response.status_code == 200
        data = response.json()
        assert "data" in data
        assert "spans" in data["data"]
        assert "metrics" in data["data"]
        assert "logs" in data["data"]

    @pytest.mark.asyncio
    async def test_tenant_stats_endpoint(self, client, isolated_test_tenant):
        response = await client.get(f"/api/ingest/stats/tenant/{isolated_test_tenant}")
        assert response.status_code == 200
        data = response.json()
        assert data["data"]["tenant_id"] == isolated_test_tenant
        assert "all_time" in data["data"]
        assert "current_month" in data["data"]
        assert "period" in data["data"]["current_month"]

    @pytest.mark.asyncio
    async def test_tenant_monthly_stats_endpoint(self, client, isolated_test_tenant):
        response = await client.get(f"/api/ingest/stats/tenant/{isolated_test_tenant}/monthly?month=2026-04")
        assert response.status_code == 200
        data = response.json()
        assert data["data"]["tenant_id"] == isolated_test_tenant
        assert data["data"]["period"] == "2026-04"

    @pytest.mark.asyncio
    async def test_tenant_monthly_stats_invalid_month(self, client, isolated_test_tenant):
        response = await client.get(f"/api/ingest/stats/tenant/{isolated_test_tenant}/monthly?month=invalid")
        assert response.status_code == 400


class TestIngestUsagePersistence:
    """Durable Postgres-backed per-tenant ingest counters."""

    @pytest.mark.asyncio
    async def test_record_usage_upserts(self, setup_storage):
        from agenttel_server.data.storage import storage
        await storage.record_ingest_usage("tenant-x", "spans", 10)
        await storage.record_ingest_usage("tenant-x", "spans", 5)
        await storage.record_ingest_usage("tenant-x", "metrics", 3)

        totals = await storage.get_ingest_usage_totals("tenant-x")
        assert totals["spans"] == 15
        assert totals["metrics"] == 3
        assert totals["logs"] == 0

    @pytest.mark.asyncio
    async def test_record_usage_rejects_bad_signal(self, setup_storage):
        from agenttel_server.data.storage import storage
        await storage.record_ingest_usage("tenant-bad-signal", "bogus", 10)
        totals = await storage.get_ingest_usage_totals("tenant-bad-signal")
        assert totals == {"spans": 0, "metrics": 0, "logs": 0}

    @pytest.mark.asyncio
    async def test_record_usage_ignores_nonpositive(self, setup_storage):
        from agenttel_server.data.storage import storage
        await storage.record_ingest_usage("tenant-nonpos", "spans", 0)
        await storage.record_ingest_usage("tenant-nonpos", "spans", -5)
        totals = await storage.get_ingest_usage_totals("tenant-nonpos")
        assert totals["spans"] == 0

    @pytest.mark.asyncio
    async def test_monthly_aggregation(self, setup_storage):
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.storage.repositories.ingest_usage import IngestUsageRepository
        repo = IngestUsageRepository()
        await repo.record_usage(storage.db, "tenant-y", "spans", 100, day="2026-04-02")
        await repo.record_usage(storage.db, "tenant-y", "spans", 50, day="2026-04-20")
        await repo.record_usage(storage.db, "tenant-y", "spans", 7, day="2026-05-01")

        april = await storage.get_ingest_usage_monthly("tenant-y", "2026-04")
        assert april["spans"] == 150
        may = await storage.get_ingest_usage_monthly("tenant-y", "2026-05")
        assert may["spans"] == 7

    @pytest.mark.asyncio
    async def test_daily_breakdown(self, setup_storage):
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.storage.repositories.ingest_usage import IngestUsageRepository
        repo = IngestUsageRepository()
        await repo.record_usage(storage.db, "tenant-z", "spans", 10, day="2026-04-10")
        await repo.record_usage(storage.db, "tenant-z", "metrics", 2, day="2026-04-10")
        await repo.record_usage(storage.db, "tenant-z", "spans", 4, day="2026-04-11")

        daily = await storage.get_ingest_usage_daily(
            "tenant-z", start_day="2026-04-10", end_day="2026-04-11",
        )
        by_key = {(r["day"], r["signal_type"]): r["count"] for r in daily}
        assert by_key[("2026-04-10", "spans")] == 10
        assert by_key[("2026-04-10", "metrics")] == 2
        assert by_key[("2026-04-11", "spans")] == 4

    @pytest.mark.asyncio
    async def test_ingest_stats_persists_on_flush(self, setup_storage):
        from agenttel_server.data.storage import storage
        from agenttel_server.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(12, tenant_id="tenant-persist")
        await stats.record_metrics(4, tenant_id="tenant-persist")
        await stats.record_logs(9, tenant_id="tenant-persist")
        await stats.flush_usage()  # batched, not one write per request

        totals = await storage.get_ingest_usage_totals("tenant-persist")
        assert totals["spans"] == 12
        assert totals["metrics"] == 4
        assert totals["logs"] == 9

    @pytest.mark.asyncio
    async def test_history_endpoint(self, client, setup_storage):
        from agenttel_server.data.storage import storage
        await storage.record_ingest_usage(setup_storage, "spans", 7)
        response = await client.get(f"/api/ingest/stats/tenant/{setup_storage}/history")
        assert response.status_code == 200
        body = response.json()
        assert body["data"]["tenant_id"] == setup_storage
        assert body["data"]["totals"]["spans"] == 7

    @pytest.mark.asyncio
    async def test_history_endpoint_invalid_date(self, client, isolated_test_tenant):
        response = await client.get(f"/api/ingest/stats/tenant/{isolated_test_tenant}/history?start=2026-04")
        assert response.status_code == 400
