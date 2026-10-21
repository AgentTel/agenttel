"""Editing an SLO's target (PATCH /api/slos/{id}, #110).

The body's target is a fraction for availability and milliseconds for
latency; the endpoint checks the range for the SLO's type.
"""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType


async def _slo(slo_type: SloType, target: float) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"checkout-{slo_type.value}", service_name="checkout",
        operation_name="POST /pay", slo_type=slo_type, target=target,
    )
    await storage.save_slo(slo)
    return slo


async def test_a_latency_target_is_edited_in_milliseconds(client):
    slo = await _slo(SloType.LATENCY, 200.0)

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 300.0, "reason": "loosen for launch"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["previous_target"] == 200.0
    assert (await storage.get_slo(slo.id)).target == 300.0


async def test_an_availability_target_is_edited_as_a_fraction(client):
    slo = await _slo(SloType.AVAILABILITY, 0.999)

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.9995, "reason": "tighten for launch"})

    assert resp.status_code == 200, resp.text
    assert (await storage.get_slo(slo.id)).target == 0.9995


@pytest.mark.parametrize(("slo_type", "current", "bad"), [
    (SloType.AVAILABILITY, 0.999, 99.9),  # a percentage, not a fraction
    (SloType.AVAILABILITY, 0.999, 0.5),
    (SloType.LATENCY, 200.0, 0),
    (SloType.LATENCY, 200.0, -5),
])
async def test_out_of_range_targets_are_rejected(client, slo_type, current, bad):
    slo = await _slo(slo_type, current)

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": bad, "reason": "bad edit here"})

    assert resp.status_code == 422
    assert (await storage.get_slo(slo.id)).target == current
