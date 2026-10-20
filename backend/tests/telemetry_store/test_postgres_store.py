"""What only the Postgres telemetry store does: the background SLI index and rows written before it."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import OperationKey, SpanRecord
from agenttel_server.platform.telemetry_store.postgres import SLI_INDEX, PostgresTelemetryStore
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to


async def _index_valid(pg) -> bool | None:
    async with pg.pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = $1",
            SLI_INDEX,
        )


async def test_the_sli_index_is_built_once_and_rebuilt_when_invalid(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    assert await _index_valid(_pg_storage) is True
    await store.ensure_sli_index()  # idempotent
    assert await _index_valid(_pg_storage) is True

    # A CREATE INDEX CONCURRENTLY that fails part-way leaves an invalid index.
    async with _pg_storage.pool.acquire() as conn:
        await conn.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = $1::regclass", SLI_INDEX,
        )
    assert await _index_valid(_pg_storage) is False
    await store.ensure_sli_index()
    assert await _index_valid(_pg_storage) is True


async def test_the_sli_index_matches_the_sli_query(_pg_storage):
    """The index leads with the SLI query's equality filters, then its time range.

    A structural check: whether the planner picks it depends on table statistics.
    """
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    await store.ensure_sli_index()
    async with _pg_storage.pool.acquire() as conn:
        definition = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", SLI_INDEX)
    assert definition.endswith("(tenant_id, service_name, operation_name, recorded_at)")


async def test_writes_keep_working_while_the_index_builds(_pg_storage):
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    now = datetime.now(timezone.utc)
    spans = [
        SpanRecord(trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name="svc",
                   operation_name="op", start_time=now - timedelta(milliseconds=5), end_time=now,
                   duration_ms=5.0)
        for _ in range(50)
    ]
    await asyncio.gather(store.ensure_sli_index(), store.write_spans(tenant, spans))
    assert len(await store.get_trace(tenant, spans[0].trace_id)) == 1


async def test_rows_written_before_the_store_still_count(_pg_storage):
    """Old rows have no is_error or sample_weight: status_code = 2 means error, weight is 1."""
    store = PostgresTelemetryStore(_pg_storage, build_index=False)
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    base = floor_to(datetime.now(timezone.utc) - timedelta(hours=2), HOUR)
    when = (base + timedelta(seconds=30)).isoformat()
    async with _pg_storage.pool.acquire() as conn:
        for status in (2, 1):
            await conn.execute(
                """INSERT INTO spans (id, tenant_id, trace_id, service_name, operation_name, span_kind,
                       status_code, start_time, end_time, duration_ms, attributes, events, recorded_at)
                   VALUES ($1, $2, $3, 'svc', 'op', 'SERVER', $4, '', '', 40.0, '{}', '[]', $5)""",
                uuid.uuid4().hex, tenant, uuid.uuid4().hex, status, when,
            )
    key = OperationKey("svc", "op")
    [bucket] = (await store.sli_series(tenant, [key], base, base + MINUTE, MINUTE))[key].buckets
    assert (bucket.total, bucket.errors) == (2.0, 1.0)
