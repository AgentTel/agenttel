"""OTLP metric exports as an app's SDK sends them, and the stream state ingest keeps between them.

    sum_export(...)       one monotonic (or not) sum point, cumulative or delta
    duration_export(...)  ``http.server.request.duration`` (or a name of the app's own): one point per status code,
                          every request in the 10 to 50 ms bucket
    every_minute(...)     export times, one a minute
    cumulative_state      a fixture: each test twice, with the stream state in the test Redis and in this process

An export is OTLP JSON for ``/v1/metrics``. Times are the point's own: an SDK stamps each export with the time it
was taken, and a cumulative point with the start it has counted from since the app started.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.config import settings
from agenttel_server.platform.redis_client import redis_client

CUMULATIVE, DELTA, UNSPECIFIED = 2, 1, 0  # OTLP AggregationTemporality
DURATION = "http.server.request.duration"
BOUNDS = [0.01, 0.05]  # seconds: every request falls in the middle bucket, 10 to 50 ms
# Where ingest keeps a tenant's cumulative streams in Redis, written out so a test reads no module of the change.
STATE_KEY_PREFIX = "agenttel:otlp:cumulative:"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def nanos(when: datetime) -> str:
    """OTLP's time: nanoseconds since the Unix epoch, counted in whole numbers (a float would round them)."""
    return str((when - _EPOCH) // timedelta(microseconds=1) * 1000)


def every_minute(first: datetime, count: int) -> list[datetime]:
    return [first + timedelta(minutes=n) for n in range(count)]


def _attributes(values: Mapping[str, object]) -> list[dict]:
    out = []
    for key, value in values.items():
        if isinstance(value, bool):
            out.append({"key": key, "value": {"boolValue": value}})
        elif isinstance(value, int):
            out.append({"key": key, "value": {"intValue": str(value)}})
        else:
            out.append({"key": key, "value": {"stringValue": str(value)}})
    return out


def _export(service: str, metric: dict, resource: Mapping[str, object] | None) -> dict:
    return {
        "resourceMetrics": [{
            "resource": {"attributes": _attributes({"service.name": service, **(resource or {})})},
            "scopeMetrics": [{"scope": {"name": "app", "version": "1.0.0"}, "metrics": [metric]}],
        }],
    }


def _times(point: dict, start: datetime | None, at: datetime) -> dict:
    point["timeUnixNano"] = nanos(at)
    if start is not None:
        point["startTimeUnixNano"] = nanos(start)
    return point


def sum_export(
    service: str, name: str, value: float, *, temporality: int, start: datetime | None, at: datetime,
    resource: Mapping[str, object] | None = None, monotonic: bool = True, unit: str = "",
    attributes: Mapping[str, object] | None = None,
) -> dict:
    """One sum point: a counter's total since ``start`` (cumulative) or its increase over [start, at) (delta)."""
    point = _times({"asInt": str(int(value))} if float(value).is_integer() else {"asDouble": value}, start, at)
    point["attributes"] = _attributes(attributes or {})
    return _export(service, {
        "name": name, "unit": unit,
        "sum": {"dataPoints": [point], "aggregationTemporality": temporality, "isMonotonic": monotonic},
    }, resource)


def duration_export(
    service: str, counts: Mapping[int, int], *, temporality: int, start: datetime | None, at: datetime,
    resource: Mapping[str, object] | None = None, name: str = DURATION, route: str = "/users/:id",
) -> dict:
    """``GET <route>``'s request durations, one point per status code and its count, each request 30 ms."""
    points = []
    for status, count in counts.items():
        point = _times({
            "attributes": _attributes({
                "http.request.method": "GET", "http.route": route, "http.response.status_code": status,
            }),
            "count": str(count),
            "sum": count * 0.03,
            "bucketCounts": ["0", str(count), "0"],
            "explicitBounds": BOUNDS,
        }, start, at)
        points.append(point)
    return _export(service, {
        "name": name, "unit": "s", "histogram": {"dataPoints": points, "aggregationTemporality": temporality},
    }, resource)


async def _forget(tenant_id: str) -> None:
    async for key in redis_client.client.scan_iter(match=f"{STATE_KEY_PREFIX}{tenant_id}:*", count=200):
        await redis_client.client.delete(key)


@pytest.fixture(params=["redis", "memory"])
async def cumulative_state(request, monkeypatch, isolated_test_tenant) -> AsyncIterator[str]:
    """The stream state in the test Redis (as split ingest processes share it) or in this process (one process,
    no Redis). In Redis, this test's tenant's keys are deleted after it, and no one else's."""
    if request.param == "memory":
        monkeypatch.setattr(redis_client, "_client", None)
        yield "memory"
        return
    initialized_here = not redis_client.configured
    if initialized_here:
        await redis_client.initialize(settings.redis_url)
    tenant_id = isolated_test_tenant
    try:
        yield "redis"
    finally:
        with contextlib.suppress(Exception):
            await _forget(tenant_id)
        if initialized_here:
            with contextlib.suppress(Exception):
                await redis_client.close()
            redis_client._client = None
