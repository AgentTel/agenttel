"""The incident store's window and per-service queries."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, IncidentContext, Severity

NOW = datetime(2025, 6, 15, 12, 0, 0)


def _incident(name: str, *, service: str = "payment-service", detected_at: datetime = NOW) -> Incident:
    return Incident(
        id=f"{uuid.uuid4().hex[:8]}-{name}",
        title="High error rate",
        severity=Severity.HIGH,
        service_name=service,
        detected_at=detected_at,
        detected_by="test",
        context=IncidentContext(),
    )


async def test_incidents_in_window_are_the_ones_detected_inside_it():
    inside = _incident("inside")
    later = _incident("later", detected_at=NOW + timedelta(hours=2))
    await storage.save_incident(inside)
    await storage.save_incident(later)

    start = (NOW - timedelta(minutes=1)).isoformat()
    end = (NOW + timedelta(minutes=1)).isoformat()
    assert [i.id for i in await storage.get_incidents_in_window(start, end)] == [inside.id]


async def test_incidents_for_a_service_leave_other_services_out():
    mine = _incident("mine", service="svc-a")
    await storage.save_incident(mine)
    await storage.save_incident(_incident("theirs", service="svc-b"))

    assert [i.id for i in await storage.get_incidents_for_service("svc-a")] == [mine.id]
