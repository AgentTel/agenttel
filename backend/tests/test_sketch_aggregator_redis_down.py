"""The sketch aggregator with a Redis client kept and Redis down or not answering.

    flush      the first connection error or timeout ends it; minutes it couldn't write stay local, and
               are dropped after LOCAL_UNFLUSHED_DROP_MIN, as with no client at all
    aggregate  the first connection error or timeout stops Redis reads for the rest of the pass; an
               operation with no local data keeps its stored values

Redis here is a stand-in that refuses or times out on every command after its first ``works`` ones,
so each test counts what it was asked.
"""

from __future__ import annotations

import fnmatch
import time

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.telemetry import sketch_aggregator as aggregator_module
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketch_aggregator import (
    SketchAggregator,
    _counter_key,
    _redis_key,
)
from agenttel_server.platform.telemetry.sketches import (
    SketchKey,
    current_minute_bucket,
    sketch_store,
)


@pytest.fixture(autouse=True)
def _clean_stores(monkeypatch):
    monkeypatch.setattr(settings, "slo_streaming_p99_enabled", True)
    monkeypatch.setattr(settings, "slo_streaming_error_rate_enabled", True)
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()
    sketch_store._last_warning_at.clear()
    yield
    error_counter_store.clear()
    sketch_store._sketches.clear()
    sketch_store._tenant_counts.clear()


class DownRedis:
    """Answers its first ``works`` commands from ``keys`` (key names only), then raises ``error`` on each."""

    def __init__(self, error: Exception, works: int = 0, keys: tuple[str, ...] = ()) -> None:
        self.error, self.works, self.keys, self.calls = error, works, keys, []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if len(self.calls) > self.works:
            raise self.error

    def scan_iter(self, match: str = "*", count: int | None = None):
        async def scan():
            self._call("scan")
            for key in self.keys:
                if fnmatch.fnmatchcase(key, match):
                    yield key
        return scan()

    async def get(self, key: str):
        self._call("get")

    async def set(self, key: str, value: str, ex: int | None = None):
        self._call("set")

    def pipeline(self, transaction: bool = True):
        redis, replies = self, []

        class Pipe:
            def execute_command(self, command: str, key: str, **options):
                replies.append({} if command == "HGETALL" else None)

            def __getattr__(self, name):
                return lambda *args, **kwargs: replies.append(0)

            async def execute(self, raise_on_error: bool = True):
                redis._call("pipeline")
                return replies
        return Pipe()


@pytest.fixture
def redis_down(monkeypatch):
    def use(error: Exception, works: int = 0, keys: tuple[str, ...] = ()) -> DownRedis:
        down = DownRedis(error, works, keys)
        monkeypatch.setattr(redis_client, "_client", down)
        return down
    return use


def _fresh() -> SketchAggregator:
    aggregator = SketchAggregator()
    # Baselines aren't what these tests are about.
    aggregator._baselines_written_at, aggregator._baselines_complete = time.monotonic(), True
    return aggregator


STALLS = [RedisConnectionError("Error 111 connecting to redis:6379. Connection refused."),
          RedisTimeoutError("Timeout reading from redis:6379")]


@pytest.mark.parametrize("error", STALLS, ids=["refused", "timed out"])
async def test_while_writes_fail_the_local_backlog_stays_bounded(redis_down, error):
    tenant, now = get_tenant_id(), current_minute_bucket()
    for minutes_ago in (1, 2, 20, 30):
        sketch_store.add(tenant, "svc-d", "op-d", now - minutes_ago, 10.0)
        error_counter_store.add(tenant, "svc-d", "op-d", now - minutes_ago, False)
    down = redis_down(error)

    await _fresh()._flush_once()

    # What's younger than LOCAL_UNFLUSHED_DROP_MIN waits for the next flush; the rest is gone.
    assert sorted(now - k.bucket for k in sketch_store.closed_buckets(now)) == [1, 2]
    assert sorted(now - k.bucket for k in error_counter_store.closed_buckets(now)) == [1, 2]
    # The first write failed and ended the flush: one call, the counters not tried.
    assert down.calls == ["get"]


@pytest.mark.parametrize("error", STALLS, ids=["refused", "timed out"])
async def test_a_redis_that_doesnt_answer_costs_one_call_a_pass(redis_down, error):
    tenant, now = get_tenant_id(), current_minute_bucket()
    for op in ("op-1", "op-2", "op-3"):
        sketch_store.add(tenant, "svc-h", op, now, 40.0)
        error_counter_store.add(tenant, "svc-h", op, now, False)
    down = redis_down(error)

    await _fresh()._aggregate_once()

    assert down.calls == ["scan"]  # finding the keys; nothing asked Redis again
    for op in ("op-1", "op-2", "op-3"):  # written from this process's data
        metrics = await storage.get_metrics("svc-h", op)
        assert 39 <= metrics["computed_latency_p99_ms"] <= 41
        assert metrics["computed_span_count"] == 1.0


async def test_a_stall_lasts_one_pass(redis_down):
    # After a pass that stalled, the next one asks Redis again.
    down = redis_down(RedisConnectionError("Connection closed by server."))
    aggregator = _fresh()
    await aggregator._aggregate_once()
    assert down.calls == ["scan"]
    await aggregator._aggregate_once()
    assert down.calls == ["scan", "scan"]


STORED = {
    "computed_latency_p50_ms": 80.0, "computed_latency_p95_ms": 110.0, "computed_latency_p99_ms": 123.0,
    "computed_error_rate": 0.02, "computed_span_count": 50.0, "computed_throughput_rpm": 10.0,
}


@pytest.mark.parametrize("works", [1, 2, 3])
async def test_redis_failing_part_way_through_a_pass_leaves_operations_without_local_data_as_they_were(
    redis_down, works,
):
    ops = ("op-a", "op-b", "op-c")
    for op in ops:
        await storage.record_metrics("svc-p", op, STORED)
    minutes = [SketchKey(get_tenant_id(), "svc-p", op, current_minute_bucket()) for op in ops]
    keys = tuple(to_key(minute) for minute in minutes for to_key in (_counter_key, _redis_key))
    # At least the first scan answers (an ingest-free worker learns its operations from Redis); then it goes.
    down = redis_down(RedisConnectionError("Connection closed by server."), works=works, keys=keys)

    await _fresh()._aggregate_once()

    for op in ops:
        metrics = await storage.get_metrics("svc-p", op)
        assert {name: metrics[name] for name in STORED} == STORED
    assert down.calls == ["scan", "pipeline", "scan", "pipeline"][:works + 1]


async def test_while_redis_is_down_only_what_this_process_has_in_the_window_is_written(redis_down):
    """The minutes a failing flush leaves here outlast the window: an operation with only such minutes has
    nothing to write, and Redis, which may hold other processes' minutes of it, wasn't read."""
    tenant, now = get_tenant_id(), current_minute_bucket()
    old = now - aggregator_module.AGGREGATE_WINDOW_BUCKETS - 2
    for op in ("op-old", "op-counted"):
        await storage.record_metrics("svc-w", op, STORED)
        sketch_store.add(tenant, "svc-w", op, old, 1.0)
        error_counter_store.add(tenant, "svc-w", op, old, False)
    error_counter_store.add(tenant, "svc-w", "op-counted", now, False)  # no sketch for this minute
    redis_down(STALLS[0])

    await _fresh()._aggregate_once()

    metrics = await storage.get_metrics("svc-w", "op-old")
    assert {name: metrics[name] for name in STORED} == STORED
    metrics = await storage.get_metrics("svc-w", "op-counted")
    assert (metrics["computed_span_count"], metrics["computed_error_rate"]) == (1.0, 0.0)
    assert metrics["computed_latency_p99_ms"] == 123.0


async def test_with_no_client_an_operation_with_no_data_still_reads_as_none(monkeypatch):
    """No REDIS_URL: this process's data is all there is, so no data writes the zeros, as before."""
    monkeypatch.setattr(redis_client, "_client", None)
    tenant, now = get_tenant_id(), current_minute_bucket()
    await storage.record_metrics("svc-n", "op-n", {"computed_latency_p99_ms": 123.0, "computed_span_count": 50.0})
    sketch_store.add(tenant, "svc-n", "op-n", now - aggregator_module.AGGREGATE_WINDOW_BUCKETS - 2, 1.0)
    error_counter_store.add(tenant, "svc-n", "op-n", now - aggregator_module.AGGREGATE_WINDOW_BUCKETS - 2, False)

    await _fresh()._aggregate_once()

    metrics = await storage.get_metrics("svc-n", "op-n")
    assert (metrics["computed_latency_p99_ms"], metrics["computed_span_count"]) == (0.0, 0.0)
