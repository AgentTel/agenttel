"""The feed's incident cards link to the incident itself, /incidents/<id>.

The core names no incident page of its own: whatever serves incident pages serves that
path. A card for a critical or high incident and one for an incident resolved in the
look-back window both link there.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from httpx import AsyncClient
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, Severity


def _incident(severity: Severity, status: str = "active") -> Incident:
    detected = datetime.now(timezone.utc) - timedelta(minutes=10)
    return Incident(
        id=str(ULID()),
        title=f"{severity.value} error rate on checkout",
        severity=severity,
        status=status,
        service_name="checkout",
        detected_at=detected,
        resolved_at=None if status == "active" else detected + timedelta(minutes=5),
        detected_by="responder-agent",
    )


async def test_an_incident_card_links_to_the_incident(client: AsyncClient):
    critical = _incident(Severity.CRITICAL)
    high = _incident(Severity.HIGH)
    mitigated = _incident(Severity.HIGH, status="mitigated")
    for incident in (critical, high, mitigated):
        await storage.save_incident(incident)

    feed = (await client.get("/api/feed")).json()["data"]

    links = {
        card["id"]: card["link"]
        for card in feed["needsDecision"] + feed["worthReviewing"]
        if card["type"].startswith("incident")
    }
    assert links == {
        f"incident-{critical.id}": f"/incidents/{critical.id}",
        f"incident-{high.id}": f"/incidents/{high.id}",
        f"incident-mitigated-{mitigated.id}": f"/incidents/{mitigated.id}",
    }
