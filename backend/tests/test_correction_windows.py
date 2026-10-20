"""Correction windows: creating one, and the input checks (SLO-UC-09, #108)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType


@pytest.fixture
async def slo():
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


def _window(start: datetime, hours: float = 1, fmt=lambda d: d.isoformat()) -> dict:
    return {"start": fmt(start), "end": fmt(start + timedelta(hours=hours)), "reason": "planned maintenance"}


async def test_a_window_with_timestamps_is_created_and_listed(client, slo):
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start))
    assert resp.status_code == 201, resp.text

    listed = (await client.get(f"/api/slos/{slo.id}/correction-windows")).json()["data"]
    assert [w["reason"] for w in listed] == ["planned maintenance"]


async def test_a_time_without_a_timezone_is_a_clear_422_not_a_500(client, slo):
    """What a datetime-local input sends: '2026-10-20T14:30'."""
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    resp = await client.post(
        f"/api/slos/{slo.id}/correction-windows",
        json=_window(start, fmt=lambda d: d.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M")),
    )
    assert resp.status_code == 422
    assert "timezone" in resp.text


@pytest.mark.parametrize(("hours", "detail"), [
    (-1, "end must be after start"),
    (0.001, "Duration must be at least 1 minute"),
    (24 * 8, "Duration must be at most 7 days"),
])
async def test_bad_ranges_are_rejected(client, slo, hours, detail):
    start = datetime.now(timezone.utc) - timedelta(days=1)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start, hours=hours))
    assert resp.status_code == 422
    assert resp.json()["detail"] == detail


async def test_overlapping_windows_are_rejected(client, slo):
    start = datetime.now(timezone.utc) - timedelta(hours=5)
    assert (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start, hours=2))).status_code == 201
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start + timedelta(hours=1)))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Overlaps with existing correction window"
