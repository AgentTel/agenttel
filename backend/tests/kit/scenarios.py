"""Traffic with known answers: what an app sent, and what a right read of it says.

    quiet_route        6 requests a minute for half an hour, 1 of them failed, then none for half an hour
    sdk_defaults       2 requests a second for 105 minutes, beside the SDK's own running total once a minute
    client_only_keys   a service that serves one route, and an operation in it that only calls out
    collector_down     10 requests a minute, 20 minutes of which never arrived, metrics included
    late_store         requests on both sides of where a 7-day window starts, and a minute before it ends

A builder takes ``now`` and a tenant id and reads no clock, so it gives the same scenario every time. Its
``facts`` are worked out from the numbers above, not read back from a store. A window in them is ``(start, end)``,
to be read with ``now=scenario.now``. Times count back from the whole minute ``now`` is in, except
``late_store``'s, which count from ``now`` itself.

A minute with no traffic has no span and no metric point. That's what an app that serves nothing sends, and
one whose telemetry is lost: a point saying 0 would be a measurement, which neither made.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any

from agenttel_server.models.telemetry_store import MetricPoint, OperationKey, SpanRecord
from agenttel_server.platform.metrics import normalize_metric_name
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to

# The metric an app's request counts are kept under, by the name its SDK sends the histogram with.
REQUEST_COUNT = normalize_metric_name("http.server.request.duration.count")


@dataclass(frozen=True)
class Scenario:
    """What one app sent up to ``now``, and the facts a read of it must agree with, by name."""

    tenant_id: str
    now: datetime
    spans: tuple[SpanRecord, ...]
    metric_points: tuple[MetricPoint, ...]
    facts: Mapping[str, Any]


Builder = Callable[[datetime, str], Scenario]


def _scenario(
    tenant_id: str, now: datetime, spans: Iterable[SpanRecord], points: Iterable[MetricPoint] = (), **facts: Any,
) -> Scenario:
    return Scenario(tenant_id, now, tuple(spans), tuple(points), MappingProxyType(facts))


def _span(
    tenant_id: str, key: OperationKey, end: datetime, *, kind: str = "SERVER", error: bool = False, weight: float = 1.0,
    duration_ms: float = 30.0,
) -> SpanRecord:
    """One request (or call out) that ended at ``end``. Its ids come from the tenant, the key and that time."""
    one = uuid.uuid5(uuid.NAMESPACE_URL, f"{tenant_id}/{key.service_name}/{key.operation_name}/{end.isoformat()}")
    return SpanRecord(
        trace_id=one.hex,
        span_id=one.hex[:16],
        service_name=key.service_name,
        operation_name=key.operation_name or "",
        span_kind=kind,
        start_time=end - timedelta(milliseconds=duration_ms),
        end_time=end,
        duration_ms=duration_ms,
        status_code=2 if error else 0,
        is_error=error,
        sample_weight=weight,
    )


def _steady(
    tenant_id: str, key: OperationKey, start: datetime, end: datetime, a_minute: int, *, kind: str = "SERVER",
    failed: frozenset[int] = frozenset(),
) -> list[SpanRecord]:
    """``a_minute`` requests in each whole minute of [start, end), evenly spread and clear of its edges.
    ``failed``: which of them failed, counted from 0."""
    gap = MINUTE / a_minute
    count = a_minute * round((end - start) / MINUTE)
    return [
        _span(tenant_id, key, start + gap * i + gap / 2, kind=kind, error=i in failed) for i in range(count)
    ]


def _count_points(key: OperationKey, start: datetime, end: datetime, value: Callable[[int], float]) -> list[MetricPoint]:
    """The app's request count, sent in the last second of each whole minute of [start, end): ``value(minutes gone by)``."""
    return [
        MetricPoint(
            service_name=key.service_name, operation_name=key.operation_name or "", metric_name=REQUEST_COUNT,
            timestamp=start + n * MINUTE - timedelta(seconds=1), value=value(n),
        )
        for n in range(1, round((end - start) / MINUTE) + 1)
    ]


def quiet_route(now: datetime, tenant_id: str) -> Scenario:
    """A route few people use: 180 requests in the first half hour, 1 failed, and nobody in the second."""
    key = OperationKey("back-office", "GET /exports/:id")
    end = floor_to(now, MINUTE)
    start, stopped = end - 60 * MINUTE, end - 30 * MINUTE
    return _scenario(
        tenant_id, now,
        _steady(tenant_id, key, start, stopped, 6, failed=frozenset({90})),
        _count_points(key, start, stopped, lambda _: 6.0),
        key=key, busy=(start, stopped), quiet=(stopped, end), requests=180.0, bad=1.0,
    )


def sdk_defaults(now: datetime, tenant_id: str) -> Scenario:
    """The current Node.js SDK with nothing set: a span for each request, and ``http.server.request.duration``
    once a minute as a cumulative histogram, whose count is every request since the app started.

    The metric points are that count kept as requests a minute, as it once was, so a read that takes it for the
    rate shows ``running_total`` a minute: 208 a second, for an app serving 2. The total due at the end of the
    last minute hasn't arrived yet.
    """
    key = OperationKey("items-api", "GET /users/:id")
    end = floor_to(now, MINUTE)
    start, a_minute = end - 105 * MINUTE, 120
    return _scenario(
        tenant_id, now,
        _steady(tenant_id, key, start, end, a_minute),
        _count_points(key, start, end - MINUTE, lambda minutes: float(a_minute * minutes)),
        key=key, whole=(start, end), requests=12_600.0, a_second=2.0, running_total=12_480.0,
    )


def client_only_keys(now: datetime, tenant_id: str) -> Scenario:
    """``checkout-api`` serves ``POST /orders``, and calls out three times for each: ``GET stock`` is CLIENT
    spans and nothing else. What the service served is its route's requests. The calls are no part of that,
    and a read of every span has them all. Asked for by itself, ``GET stock`` serves nothing, so what it
    counts is its calls (series.py: a key with no deciding span)."""
    served, calls = OperationKey("checkout-api", "POST /orders"), OperationKey("checkout-api", "GET stock")
    end = floor_to(now, MINUTE)
    start = end - 30 * MINUTE
    return _scenario(
        tenant_id, now,
        [
            *_steady(tenant_id, served, start, end, 2),
            *_steady(tenant_id, calls, start, end, 6, kind="CLIENT"),
        ],
        service=OperationKey("checkout-api", None), served_key=served, client_key=calls, whole=(start, end),
        served=60.0, calls=180.0,
    )


def collector_down(now: datetime, tenant_id: str) -> Scenario:
    """The app served 10 requests a minute for an hour. For the 20 minutes in the middle its collector was
    down, so nothing of them arrived, spans or metrics. Nothing says how many there were."""
    key = OperationKey("search-api", "GET /search")
    end = floor_to(now, MINUTE)
    start = end - 60 * MINUTE
    down, back = start + 20 * MINUTE, start + 40 * MINUTE
    return _scenario(
        tenant_id, now,
        [*_steady(tenant_id, key, start, down, 10), *_steady(tenant_id, key, back, end, 10)],
        [*_count_points(key, start, down, lambda _: 10.0), *_count_points(key, back, end, lambda _: 10.0)],
        key=key, hour=(start, end), gap=(down, back), inside_gap=(down + 5 * MINUTE, back - 5 * MINUTE),
        arrived=400.0, a_minute=10.0,
    )


def late_store(now: datetime, tenant_id: str) -> Scenario:
    """A 7-day window, for a store that reads its own clock a moment after the caller read ``now``: 100
    failures 2 minutes before the window starts, 3 failures 2 minutes after it starts, and 10 good requests a
    minute before it ends. Read as of ``now`` it holds the last two."""
    key = OperationKey("ledger", "POST /entries")
    start = now - timedelta(days=7)
    return _scenario(
        tenant_id, now,
        [
            _span(tenant_id, key, start - 2 * MINUTE, error=True, weight=100.0),
            _span(tenant_id, key, start + 2 * MINUTE, error=True, weight=3.0),
            _span(tenant_id, key, now - MINUTE, weight=10.0),
        ],
        key=key, week=(start, now), requests=13.0, bad=3.0,
    )


SCENARIOS: tuple[Builder, ...] = (quiet_route, sdk_defaults, client_only_keys, collector_down, late_store)
