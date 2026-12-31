"""The kit's scenarios as far as they had got at some moment, and two more: a route that breaks, and a collector
down for hours.

An agent reads the real clock, so what it finds at minute 16 of a scenario is found by building the scenario to
end 44 minutes from now and storing what it had sent by now.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloType
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.telemetry_store.base import TelemetryStore
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.kit.scenarios import Builder, Scenario, _count_points, _scenario, _steady
from tests.kit.stores import write
from tests.sli_traffic import save_slo, seed_operation

LONG_AGO = timedelta(days=5)


def outage(now: datetime, tenant_id: str, *, service: str = "checkout") -> Scenario:
    """A route with 10 requests a minute for an hour, where every request of the last 6 minutes failed."""
    key = OperationKey(service, "POST /pay")
    end = floor_to(now, MINUTE)
    start = end - 60 * MINUTE
    return _scenario(
        tenant_id, now, _steady(tenant_id, key, start, end, 10, failed=frozenset(range(540, 600))),
        _count_points(key, start, end, lambda _: 10.0), key=key, requests=600.0, bad=60.0,
    )


def collector_down_for_hours(now: datetime, tenant_id: str) -> Scenario:
    """``collector_down``, with the collector down for two hours: 10 requests a minute for an hour, then nothing of
    the next two hours, then 20 minutes of them again."""
    key = OperationKey("search-api", "GET /search")
    end = floor_to(now, MINUTE)
    back = end - 20 * MINUTE
    down = back - 120 * MINUTE
    start = down - 60 * MINUTE
    return _scenario(
        tenant_id, now,
        [*_steady(tenant_id, key, start, down, 10), *_steady(tenant_id, key, back, end, 10)],
        [*_count_points(key, start, down, lambda _: 10.0), *_count_points(key, back, end, lambda _: 10.0)],
        key=key, gap=(down, back),
    )


def so_far(builder: Builder, now: datetime, tenant_id: str, *, ends_in: int) -> Scenario:
    """The scenario as it was ``ends_in`` minutes before its end (or, below 0, after it), with that moment now.
    Its facts are the whole scenario's: the keys and times hold, the counts may not."""
    whole = builder(now + ends_in * MINUTE, tenant_id)
    return dataclasses.replace(
        whole, now=now, spans=tuple(span for span in whole.spans if span.end_time <= now),
        metric_points=tuple(point for point in whole.metric_points if point.timestamp <= now),
    )


async def play(
    store: TelemetryStore, scenario: Scenario, *, window_days: int = 30, slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
) -> None:
    """The scenario stored, and each of its operations known, with an SLO: 99.9% availability, unless it says.

    Each operation's first span is stored again 5 days back, with next to no weight: it changes no figure, and
    the SLO has the history its budget and every alert row wait for."""
    first = {(span.service_name, span.operation_name): span for span in reversed(scenario.spans)}
    long_ago = [
        span.model_copy(update={
            "trace_id": span.trace_id[::-1], "span_id": span.span_id[::-1], "sample_weight": 1e-6, "is_error": False,
            "status_code": 0, "start_time": span.start_time - LONG_AGO, "end_time": span.end_time - LONG_AGO,
        })
        for span in first.values()
    ]
    await write(store, dataclasses.replace(scenario, spans=(*long_ago, *scenario.spans)))
    for service, operation in first:
        await seed_operation(service, operation, history=False)
        slo = await save_slo(slo_type, target, service, operation)
        await storage.save_slo(slo.model_copy(update={"window_days": window_days}))
    assert set(first) <= {(slo.service_name, slo.operation_name) for slo in await storage.list_slos()}
