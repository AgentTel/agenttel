"""Every SLO chart says the plan it read, so a drill-down counts what the chart counted.

    GET /series ─────────▶ as_of, step_seconds, resolution_seconds, settle_seconds, slo_updated_at
    GET /budget-history ─▶ as_of (the last point's at), step_seconds, resolution_seconds
    GET /status-history ─▶ as_of, step_seconds, resolution_seconds

A pin taken from a response, as the panel takes it, passes ``parse_pin``, and a store read planned
with it counts the clicked bucket's requests.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.drill import SETTLE, parse_pin
from agenttel_server.platform.slo.reads import slo_key
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_traffic

SERVICE, OPERATION = "checkout", "POST /pay"


async def _slo(window_days: int = 30) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-availability", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def _counted(slo: SloDefinition, start: datetime, end: datetime, data: dict) -> tuple[float, float]:
    """What a store read planned with the chart's plan counts over [start, end): its one bucket."""
    pin = parse_pin(start.isoformat(), end.isoformat(), data["step_seconds"], data["resolution_seconds"], data["as_of"])
    [series] = (await telemetry_store.sli_series(
        get_tenant_id(), [slo_key(slo)], pin.start, pin.end, pin.step, now=pin.as_of, resolution=pin.resolution,
    )).values()
    [bucket] = series.buckets
    return bucket.total, bucket.errors


# --- GET /series -----------------------------------------------------------------------------


async def test_the_series_says_the_plan_it_read(client, memory_telemetry_store):
    slo = await _slo()

    before = _now()
    data = (await client.get(f"/api/slos/{slo.id}/series")).json()["data"]

    as_of = _time(data["as_of"])
    assert before <= as_of <= _now()
    assert (data["step_seconds"], data["resolution_seconds"]) == (60, 60)
    assert _time(data["to"]) == as_of  # the last bucket ends at the now the read planned against
    assert _time(data["slo_updated_at"]) == (await storage.get_slo(slo.id)).updated_at
    # How long a closed bucket can still take late spans: the drill-down's own, so the chart and a drill-down on a
    # bucket agree on which are settling
    assert data["settle_seconds"] == SETTLE.total_seconds() == 300


@pytest.mark.parametrize(("since", "step_seconds", "resolution_seconds"), [
    ("now-1h", 60, 60),
    ("now-24h", 900, 60),
    ("now-7d", 3600, 60),  # starts 7 days back from its own now: minutes, as a pin then reads
    ("now-30d", 21600, 3600),
    ("now-90d", 86400, 3600),
])
async def test_a_read_with_the_series_plan_counts_each_bucket(
    client, memory_telemetry_store, since, step_seconds, resolution_seconds,
):
    slo = await _slo()
    now = _now()
    for minutes in (3, 47, 200, 1500, 9000, 30000, 100000):  # some in every range
        await write_traffic(
            memory_telemetry_store, SERVICE, OPERATION, requests=100 + minutes, errors=minutes % 7,
            at=now - timedelta(minutes=minutes),
        )

    data = (await client.get(f"/api/slos/{slo.id}/series", params={"from": since})).json()["data"]

    assert (data["step_seconds"], data["resolution_seconds"]) == (step_seconds, resolution_seconds)
    step, to, buckets = timedelta(seconds=step_seconds), _time(data["to"]), data["buckets"]
    picked = {0, len(buckets) - 1, *(i for i, b in enumerate(buckets) if b["total"] > 0)}
    assert len(picked) > 3
    for i in sorted(picked):
        start = _time(buckets[i]["start"])
        # As the panel pins a click: the bucket, but never past the chart's to.
        total, errors = await _counted(slo, start, min(start + step, to), data)
        assert (total, errors) == (pytest.approx(buckets[i]["total"]), pytest.approx(buckets[i]["errors"]))


# --- GET /budget-history ---------------------------------------------------------------------


@pytest.mark.parametrize(("window_days", "step_seconds"), [(7, 3600), (30, 21600), (90, 86400)])
async def test_budget_history_says_the_plan_its_points_were_read_with(
    client, memory_telemetry_store, window_days, step_seconds,
):
    slo = await _slo(window_days)
    busy = _now() - timedelta(days=2, minutes=13)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=2, at=busy)

    before = _now()
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    as_of = _time(data["as_of"])
    assert before <= as_of <= _now()
    assert (data["step_seconds"], data["resolution_seconds"]) == (step_seconds, 3600)  # 2 windows back: hours
    points = [_time(p["at"]) for p in data["points"]]
    assert points[-1] == as_of  # the last point is as of the read's now
    step = timedelta(seconds=step_seconds)
    # A point drills into the step that ends at it; the last one from the point before it to as_of.
    pins = [(at - step, at) for at in points[:-1]] + [(points[-2], as_of)]
    assert all(
        parse_pin(start.isoformat(), end.isoformat(), step_seconds, 3600, data["as_of"]).start == start
        for start, end in pins
    )
    [(start, end)] = [(start, end) for start, end in pins[:-1] if start <= busy < end]
    assert await _counted(slo, start, end, data) == (1000.0, 2.0)


# --- GET /status-history ---------------------------------------------------------------------


@pytest.mark.parametrize(("params", "step_seconds", "resolution_seconds"), [
    ({"period": "7d"}, 3600, 3600),  # its read starts on the hour before 7 days back: hours
    ({"from": "now-30d"}, 3600, 3600),
    ({"from": "now-6h"}, 300, 60),
    ({"from": "now-6h", "to": "now-5h"}, 60, 60),  # no requests: still its plan
])
async def test_status_history_says_the_plan_its_slices_were_read_with(
    client, memory_telemetry_store, params, step_seconds, resolution_seconds,
):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=50, at=_now() - timedelta(minutes=30))

    before = _now()
    data = (await client.get(f"/api/slos/{slo.id}/status-history", params=params)).json()["data"]

    assert before <= _time(data["as_of"]) <= _now()
    assert (data["step_seconds"], data["resolution_seconds"]) == (step_seconds, resolution_seconds)
    assert data["segments"]
