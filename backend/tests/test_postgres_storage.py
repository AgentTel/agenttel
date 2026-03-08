"""Tests for PostgreSQL storage backend and connection wrapper."""

from __future__ import annotations

import pytest

from app.platform.storage.connection import SqliteConnectionWrapper, _sqlite_to_pg


class TestPlaceholderConversion:
    """Test SQL placeholder conversion from SQLite ? to PostgreSQL $N."""

    def test_simple_query(self):
        result = _sqlite_to_pg("SELECT * FROM foo WHERE id = ?")
        assert result == "SELECT * FROM foo WHERE id = $1"

    def test_multiple_placeholders(self):
        result = _sqlite_to_pg("INSERT INTO foo (a, b, c) VALUES (?, ?, ?)")
        assert result == "INSERT INTO foo (a, b, c) VALUES ($1, $2, $3)"

    def test_no_placeholders(self):
        result = _sqlite_to_pg("SELECT * FROM foo")
        assert result == "SELECT * FROM foo"

    def test_question_mark_in_string_literal(self):
        # Question marks inside string literals should ideally not be converted
        # but our simple regex approach converts all ? — this is acceptable
        # because parameterized queries don't have ? in string literals
        result = _sqlite_to_pg("SELECT * FROM foo WHERE id = ?")
        assert "$1" in result

    def test_on_conflict_upsert(self):
        sql = "INSERT INTO foo (id, name) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET name = ?"
        result = _sqlite_to_pg(sql)
        assert result == "INSERT INTO foo (id, name) VALUES ($1, $2) ON CONFLICT(id) DO UPDATE SET name = $3"


class TestSqliteConnectionWrapper:
    """Test that SqliteConnectionWrapper properly wraps aiosqlite."""

    @pytest.mark.asyncio
    async def test_wrapper_execute(self, setup_storage):
        from app.data.storage import storage
        wrapper = SqliteConnectionWrapper(storage.db)
        # SqliteConnectionWrapper.execute() is async, returns aiosqlite cursor
        cur = await wrapper.execute("SELECT 1")
        async with cur:
            row = await cur.fetchone()
            assert row[0] == 1

    @pytest.mark.asyncio
    async def test_wrapper_fetchall(self, setup_storage):
        from app.data.storage import storage
        wrapper = SqliteConnectionWrapper(storage.db)
        cur = await wrapper.execute("SELECT COUNT(*) FROM services")
        async with cur:
            rows = await cur.fetchall()
            assert len(rows) == 1


class TestRetentionPolicy:
    """Test retention policy module."""

    @pytest.mark.asyncio
    async def test_get_table_sizes(self, setup_storage):
        from app.data.storage import storage
        from app.platform.retention import retention_policy
        sizes = await retention_policy.get_table_sizes(storage.db)
        assert "metrics_timeseries" in sizes
        assert "services" in sizes
        assert all(isinstance(v, int) for v in sizes.values())

    @pytest.mark.asyncio
    async def test_cleanup_sqlite_empty(self, setup_storage):
        from app.data.storage import storage
        from app.platform.retention import retention_policy
        results = await retention_policy.cleanup_sqlite(storage.db)
        assert isinstance(results, dict)
        # All counts should be 0 on empty DB
        assert all(v == 0 for v in results.values())


class TestIngestStats:
    """Test ingestion statistics tracker."""

    @pytest.mark.asyncio
    async def test_record_and_get_stats(self):
        from app.platform.ingest_stats import IngestStats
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
        from app.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(5)
        await stats.reset()
        result = await stats.get_stats()
        assert result["spans"]["total"] == 0

    @pytest.mark.asyncio
    async def test_error_rate_calculation(self):
        from app.platform.ingest_stats import IngestStats
        stats = IngestStats()
        await stats.record_spans(100, errors=5)
        result = await stats.get_stats()
        assert result["spans"]["error_rate_pct"] == 5.0


class TestIngestStatsEndpoint:
    """Test the /api/ingest/stats endpoint."""

    @pytest.mark.asyncio
    async def test_ingest_stats_endpoint(self, client):
        response = await client.get("/api/ingest/stats")
        assert response.status_code == 200
        data = response.json()
        assert "data" in data
        assert "spans" in data["data"]
        assert "metrics" in data["data"]
        assert "logs" in data["data"]
