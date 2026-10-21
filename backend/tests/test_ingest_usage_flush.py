"""Ingest usage reaches Postgres in batches, not per request (platform/ingest_stats.py)."""

from __future__ import annotations

from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.platform.ingest_stats import ingest_stats


async def _usage(tenant_id: str) -> dict:
    return await storage.get_ingest_usage_totals(tenant_id)


async def _send_spans(client: AsyncClient, n: int) -> None:
    response = await client.post("/api/ingest/spans", json={"spans": [
        {"service_name": "usage-svc", "operation_name": "op", "duration_ms": 5} for _ in range(n)
    ]})
    assert response.status_code == 200


async def test_requests_write_no_usage_until_the_flush(client: AsyncClient, isolated_test_tenant, memory_telemetry_store):
    await ingest_stats.flush_usage()  # whatever earlier tests left
    for n in (3, 4):
        await _send_spans(client, n)
    assert (await _usage(isolated_test_tenant)).get("spans", 0) == 0

    await ingest_stats.flush_usage()
    assert (await _usage(isolated_test_tenant))["spans"] == 7  # one UPSERT for both requests

    await ingest_stats.flush_usage()
    assert (await _usage(isolated_test_tenant))["spans"] == 7  # nothing counted twice


async def test_a_failed_flush_keeps_the_counts(client: AsyncClient, isolated_test_tenant, memory_telemetry_store, monkeypatch):
    await ingest_stats.flush_usage()
    await _send_spans(client, 5)
    real = storage.record_ingest_usage

    async def down(*args, **kwargs):
        raise ConnectionError("postgres down")

    monkeypatch.setattr(storage, "record_ingest_usage", down)
    await ingest_stats.flush_usage()
    monkeypatch.setattr(storage, "record_ingest_usage", real)
    assert (await _usage(isolated_test_tenant)).get("spans", 0) == 0

    await ingest_stats.flush_usage()
    assert (await _usage(isolated_test_tenant))["spans"] == 5


async def test_counts_added_during_a_flush_wait_for_the_next(isolated_test_tenant, monkeypatch):
    await ingest_stats.flush_usage()
    await ingest_stats.record_spans(2, tenant_id=isolated_test_tenant)
    real = storage.record_ingest_usage

    async def slow_write(*args, **kwargs):
        await ingest_stats.record_spans(3, tenant_id=isolated_test_tenant)  # a request lands mid-flush
        await real(*args, **kwargs)

    monkeypatch.setattr(storage, "record_ingest_usage", slow_write)
    await ingest_stats.flush_usage()
    monkeypatch.setattr(storage, "record_ingest_usage", real)
    assert (await _usage(isolated_test_tenant))["spans"] == 2

    await ingest_stats.flush_usage()
    assert (await _usage(isolated_test_tenant))["spans"] == 5
