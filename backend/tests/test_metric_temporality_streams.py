"""CumulativeStreams: the stream state behind cumulative OTLP ingest, in Redis and in memory.

    Redis ─▶ one Lua script per request; split ingest processes share it
    memory ▶ one process with no Redis; a cap on how many streams it keeps

Needs the test Redis. A test here deletes only its own tenant's ``agenttel:otlp:cumulative:<tenant>:*`` keys.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.config import settings
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import cumulative
from agenttel_server.platform.telemetry.cumulative import (
    KEY_PREFIX,
    STALE_AFTER,
    CumulativeStreams,
    Outcome,
    StreamPoint,
)
from tests.kit.otlp_metrics import CUMULATIVE, DELTA, sum_export

S = 1_000_000_000
M = 60 * S
T0 = 1_767_225_600 * S


def c(at: int, value: float, start: int = T0) -> StreamPoint:
    return StreamPoint(start=start, time=at, value=value)


# One stream's exports, and the outcome each gives, the last point's state moving only forward.
EVERY_OUTCOME = [
    (c(T0 + M, 10.0), Outcome.BASELINE),
    (c(T0 + 2 * M, 20.0), Outcome.DELTA),
    (c(T0 + 2 * M, 20.0), Outcome.RESENT),
    (c(T0 + 2 * M, 21.0), Outcome.CONFLICT),
    (c(T0 + M, 10.0), Outcome.LATE),
    (c(T0 + 3 * M, 5.0, start=T0 + 2 * M + 30 * S), Outcome.OWN_INTERVAL),
    (c(T0 + 4 * M, 15.0, start=T0 + 2 * M + 30 * S), Outcome.DELTA),
    (c(T0 + 5 * M, 30.0, start=T0), Outcome.BASELINE),  # the start moved back
    (c(T0 + 6 * M, 20.0, start=T0), Outcome.BASELINE),  # fell, start unchanged
    (c(T0 + 6 * M + 61 * M, 700.0, start=T0), Outcome.BASELINE),  # over an hour since the last point
    (c(T0 + 6 * M + 62 * M, 710.0, start=T0), Outcome.DELTA),
]


@pytest.fixture
async def redis(isolated_test_tenant):
    initialized_here = not redis_client.configured
    if initialized_here:
        await redis_client.initialize(settings.redis_url)
    try:
        yield redis_client.client
    finally:
        with contextlib.suppress(Exception):
            async for key in redis_client.client.scan_iter(match=f"{KEY_PREFIX}{isolated_test_tenant}:*", count=200):
                await redis_client.client.delete(key)
        if initialized_here:
            with contextlib.suppress(Exception):
                await redis_client.close()
            redis_client._client = None


async def _one_by_one(streams: CumulativeStreams, tenant: str, points) -> list:
    return [(await streams.observe(tenant, [("s1", point)]))[0] for point in points]


async def test_the_two_stores_agree_on_every_outcome(redis, isolated_test_tenant, monkeypatch):
    points = [point for point, _ in EVERY_OUTCOME]
    in_redis = await _one_by_one(CumulativeStreams(), isolated_test_tenant, points)
    assert [d.outcome for d in in_redis] == [outcome for _, outcome in EVERY_OUTCOME]

    monkeypatch.setattr(redis_client, "_client", None)
    in_memory = await _one_by_one(CumulativeStreams(), isolated_test_tenant, points)
    assert in_memory == in_redis
    assert [d.interval.value for d in in_redis if d.interval] == [10.0, 10.0, 5.0, 10.0, 10.0]


async def test_one_request_is_observed_item_by_item(redis, isolated_test_tenant):
    """Several points of one stream in one call: each is worked out against the one before it."""
    points = [c(T0 + n * M, 10.0 * n) for n in range(1, 5)]
    found = await CumulativeStreams().observe(isolated_test_tenant, [("s1", p) for p in points])
    assert [d.outcome for d in found] == [Outcome.BASELINE] + [Outcome.DELTA] * 3
    assert {d.interval.value for d in found[1:]} == {10.0}


async def test_two_ingest_processes_give_one_processs_points(redis, isolated_test_tenant):
    one, other = CumulativeStreams(), CumulativeStreams()
    points = [c(T0 + n * M, 10.0 * n) for n in range(1, 11)]
    found = [(await (one if n % 2 else other).observe(isolated_test_tenant, [("s1", p)]))[0] for n, p in enumerate(points)]
    assert [d.outcome for d in found] == [Outcome.BASELINE] + [Outcome.DELTA] * 9
    assert [d.interval.value for d in found[1:]] == [10.0] * 9


async def test_a_streams_key_expires_after_stale_after(redis, isolated_test_tenant):
    await CumulativeStreams().observe(isolated_test_tenant, [("s1", c(T0 + M, 10.0))])
    ttl_ms = await redis.pttl(f"{KEY_PREFIX}{isolated_test_tenant}:s1")
    assert STALE_AFTER.total_seconds() * 1000 - 5_000 < ttl_ms <= STALE_AFTER.total_seconds() * 1000


async def test_times_a_nanosecond_apart_are_told_apart(redis, isolated_test_tenant):
    """A double can't tell T0 + 1 ns from T0: the script compares the times as strings."""
    streams = CumulativeStreams()
    first, second = c(T0 + M, 10.0), c(T0 + M + 1, 11.0)
    assert float(first.time) == float(second.time)
    found = await streams.observe(isolated_test_tenant, [("s1", first), ("s1", second)])
    assert [d.outcome for d in found] == [Outcome.BASELINE, Outcome.DELTA]
    assert (await streams.observe(isolated_test_tenant, [("s1", first)]))[0].outcome is Outcome.LATE


async def test_a_failing_redis_stores_no_cumulative_point_and_warns_once(
    redis, client: AsyncClient, monkeypatch, caplog, isolated_test_tenant,
):
    """A cumulative point can't be worked out without the shared state (a process's own would count twice against
    another's): it isn't stored. The request's delta points and gauges are, as usual."""
    async def failing(*args, **kwargs):
        raise ConnectionError("Redis is down")

    monkeypatch.setattr(redis_client.client, "eval", failing)
    monkeypatch.setattr(cumulative, "cumulative_streams", CumulativeStreams())
    monkeypatch.setattr(ingest_metrics, "cumulative_streams", cumulative.cumulative_streams)
    stored: list = []

    async def write(tenant_id, points, dedup_token=None):
        stored.extend(points)

    monkeypatch.setattr(ingest_metrics.telemetry_store.backend, "write_metric_points", write)
    now = datetime.now(timezone.utc)
    export = sum_export("shop", "orders.placed", 10, temporality=CUMULATIVE, start=now - timedelta(minutes=5), at=now)
    metrics = export["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    metrics += sum_export("shop", "orders.shipped", 4, temporality=DELTA, start=now - timedelta(minutes=1), at=now)[
        "resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    metrics.append({"name": "queue.depth", "gauge": {"dataPoints": [{"asDouble": 3.0, "timeUnixNano": str(int(now.timestamp()) * S)}]}})

    with caplog.at_level(logging.WARNING, logger=cumulative.__name__):
        for _ in range(2):
            response = await client.post("/v1/metrics", json=export)
            assert response.status_code == 200, response.text
            assert response.json()["data"]["rejected"] == 0 and "partialSuccess" not in response.json()
    assert sorted({(p.metric_name, p.value) for p in stored}) == [("orders.shipped", 4.0), ("queue.depth", 3.0)]
    assert len([r for r in caplog.records if r.name == cumulative.__name__]) == 1


async def test_the_memory_cap_keeps_no_stream_past_it(isolated_test_tenant, monkeypatch, caplog):
    monkeypatch.setattr(redis_client, "_client", None)
    monkeypatch.setattr(cumulative, "PER_INSTANCE_STREAM_CAP", 2)
    streams = CumulativeStreams()
    with caplog.at_level(logging.WARNING, logger=cumulative.__name__):
        for at in (T0 + M, T0 + 2 * M):
            found = await streams.observe(isolated_test_tenant, [(f"s{n}", c(at, at / M)) for n in range(3)])
    assert [d.outcome for d in found] == [Outcome.DELTA, Outcome.DELTA, Outcome.UNTRACKED]
    assert len([r for r in caplog.records if r.name == cumulative.__name__]) == 1
