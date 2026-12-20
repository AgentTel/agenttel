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
from agenttel_server.platform.telemetry.sketch_aggregator import SketchAggregator
from agenttel_server.platform.telemetry.sketches import current_minute_bucket, sketch_store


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

    async def hgetall(self, key: str):
        self._call("hgetall")
        return {}

    def pipeline(self, transaction: bool = True):
        redis = self

        class Pipe:
            def __getattr__(self, name):
                return lambda *args, **kwargs: None

            async def execute(self):
                redis._call("pipeline")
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
    aggregator._baselines_written_at = time.monotonic()  # baselines aren't what these tests are about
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

    assert down.calls == ["scan"]  # finding the operations; none of the three asked Redis again
    for op in ("op-1", "op-2", "op-3"):  # written from this process's data
        metrics = await storage.get_metrics("svc-h", op)
        assert 39 <= metrics["computed_latency_p99_ms"] <= 41
        assert metrics["computed_span_count"] == 1.0


async def test_a_stall_lasts_one_pass(redis_down):
    # After a pass that stalled, a read outside a pass (as the tests' own calls) still asks Redis.
    down = redis_down(RedisConnectionError("Connection closed by server."))
    aggregator = _fresh()
    await aggregator._aggregate_once()
    assert down.calls == ["scan"]
    await aggregator._sum_recent_counts(get_tenant_id(), "svc-s", "op-s")
    assert len(down.calls) > 1


async def test_redis_failing_part_way_through_a_pass_leaves_operations_without_local_data_as_they_were(redis_down):
    tenant = get_tenant_id()
    stored = {
        "computed_latency_p50_ms": 80.0, "computed_latency_p95_ms": 110.0, "computed_latency_p99_ms": 123.0,
        "computed_error_rate": 0.02, "computed_span_count": 50.0, "computed_throughput_rpm": 10.0,
    }
    ops = ("op-a", "op-b", "op-c")
    for op in ops:
        await storage.record_metrics("svc-p", op, stored)
    keys = tuple(f"errcount:{tenant}:svc-p:{op}:{current_minute_bucket()}" for op in ops)
    # The two discovery scans answer (an ingest-free worker learns its operations from Redis); then it goes.
    down = redis_down(RedisConnectionError("Connection closed by server."), works=2, keys=keys)

    await _fresh()._aggregate_once()

    for op in ops:
        metrics = await storage.get_metrics("svc-p", op)
        assert {name: metrics[name] for name in stored} == stored
    assert down.calls == ["scan", "scan", "scan"]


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
