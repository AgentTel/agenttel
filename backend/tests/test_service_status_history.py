"""A service's status bar says which SLOs put each slice at its status, the store's bucket each slice
is, and the plan the history was read with.

    slice ───▶ status, the worst of its SLOs' ──▶ slo_ids: the SLOs at it, fastest burn first
          ───▶ start, end: clipped to the range ──▶ bucket_start, bucket_end: the store's bucket
    history ─▶ as_of, step_seconds, resolution_seconds
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.sli_traffic import OPERATION, write_history, write_traffic

SLICE = timedelta(minutes=30)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


async def _service() -> str:
    name = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=name, tier="critical", first_seen=_now() - timedelta(days=30), last_seen=_now()))
    return name


async def _slo(service: str, target: float, created_at: datetime) -> str:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{target}", service_name=service, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=target, created_at=created_at,
    )
    await storage.save_slo(slo)
    return slo.id


async def _history(client: AsyncClient, service: str, params: dict[str, object]) -> dict:
    response = await client.get(f"/api/services/{service}/status-history", params=params)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


async def test_a_slices_slos_are_those_at_its_status_fastest_burn_first(client: AsyncClient, memory_telemetry_store):
    """Three SLOs on one operation, created in the order 99.8 %, 99 %, 99.9 %: each slice's failed
    share burns them at different rates, and the worst status names only the SLOs at it."""
    to = floor_to(_now(), SLICE)
    start = to - 12 * SLICE
    service = await _service()
    created = start + timedelta(minutes=40)  # inside slice 1: slice 0 is before any SLO
    s998 = await _slo(service, 0.998, created)
    s99 = await _slo(service, 0.99, created + timedelta(seconds=1))
    s999 = await _slo(service, 0.999, created + timedelta(seconds=2))
    traffic = {
        1: 50,  # 5 % failed: 25x and 50x are breached, 5x at risk
        2: 0,  # healthy, every burn 0: the order they were created
        3: 8,  # 0.8 %: 4x and 8x at risk, 0.8x healthy
    }
    await write_history(memory_telemetry_store, service)  # past warming up, which counts from its first request
    for k, errors in traffic.items():
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=errors,
                            at=start + k * SLICE + timedelta(minutes=15))

    segments = (await _history(client, service, {"from": _iso(start), "to": _iso(to), "slices": 12}))["segments"]

    assert [(s["status"], s["slo_ids"]) for s in segments[:5]] == [
        ("no_slo", []),
        ("breached", [s999, s998]),
        ("healthy", [s998, s99, s999]),
        ("at_risk", [s999, s998]),
        ("no_data", [s998, s99, s999]),  # no burn: the order they were created
    ]


async def test_each_slice_says_its_bucket_and_the_history_its_plan(client: AsyncClient, memory_telemetry_store):
    """An unaligned hour in 60 slices: minute buckets, the first and last clipped to the range."""
    service = await _service()
    end = _now() - timedelta(seconds=7)
    start = end - timedelta(hours=1)
    for with_slo in (False, True):
        if with_slo:
            await _slo(service, 0.999, start - timedelta(days=1))
        before = _now()
        data = await _history(client, service, {"from": _iso(start), "to": _iso(end), "slices": 60})

        assert before <= _time(data["as_of"]) <= _now()
        assert (data["step_seconds"], data["resolution_seconds"]) == (60, 60)
        first, *middle, last = data["segments"]
        assert _time(first["bucket_start"]) == floor_to(start, MINUTE) and _time(first["start"]) == start
        assert _time(last["end"]) == end and _time(last["bucket_end"]) == floor_to(end, MINUTE) + MINUTE
        for s in data["segments"]:
            assert _time(s["bucket_end"]) - _time(s["bucket_start"]) == MINUTE
        assert all(s["start"] == s["bucket_start"] and s["end"] == s["bucket_end"] for s in middle)
        assert {s["slo_ids"] == [] for s in data["segments"]} == {not with_slo}


async def test_a_week_in_60_slices_is_168_minute_buckets(client: AsyncClient, memory_telemetry_store):
    """7 days back from its own now reads minutes, and 7 days over 60 is a step of 168 of them."""
    service = await _service()
    await _slo(service, 0.999, _now() - timedelta(days=10))

    data = await _history(client, service, {"from": "now-7d", "slices": 60})

    assert (data["step_seconds"], data["resolution_seconds"]) == (168 * 60, 60)
    step = timedelta(minutes=168)
    assert all(_time(s["bucket_end"]) - _time(s["bucket_start"]) == step for s in data["segments"])
    assert _time(data["segments"][0]["bucket_start"]) == floor_to(_time(data["from"]), step)
