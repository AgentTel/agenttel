"""Turning down an SLO proposal (#57).

    "Not now" (reason snoozed_7d) ──▶ status snoozed, snoozed_until = now + 7 days
    "Never" (permanent_skip) or any other reason ──▶ status rejected
    agent reason(): neither is proposed again; a snooze ends after its week

Before, both just set status "rejected", and the agent re-proposed the same
SLO on its next run (only pending proposals were skipped).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from ulid import ULID

from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from tests.test_slo_agent import _seed_service

SERVICE, OPERATION = "payment-service", "POST /api/payments"


async def _proposal(slo_type: SloType) -> SloProposal:
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 250.0,
        reasoning="baseline + headroom", observed_baseline=0.998, headroom_pct=20.0,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


async def _proposed_types() -> set[str]:
    agent = SloAgent()
    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
        analysis = await agent.reason(await agent.observe())
    return {p["type"] for p in analysis["proposals"] if p["operation"] == OPERATION}


async def test_both_types_are_proposed_to_begin_with():
    await _seed_service()
    assert await _proposed_types() == {"availability", "latency"}


async def test_not_now_snoozes_for_a_week(client):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "snoozed_7d"})

    assert resp.json()["data"]["status"] == "snoozed"
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "snoozed"
    assert timedelta(days=6, hours=23) < stored.snoozed_until - datetime.now(timezone.utc) <= timedelta(days=7)
    assert await _proposed_types() == {"availability"}  # only the snoozed type is held back


async def test_a_snooze_ends(client):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "snoozed_7d"})
    stored = await storage.get_slo_proposal(proposal.id)
    stored.snoozed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    await storage.save_slo_proposal(stored)

    assert await _proposed_types() == {"availability", "latency"}


async def test_never_is_final(client):
    await _seed_service()
    proposal = await _proposal(SloType.AVAILABILITY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "permanent_skip"})

    assert resp.json()["data"]["status"] == "rejected"
    assert (await storage.get_slo_proposal(proposal.id)).snoozed_until is None
    assert await _proposed_types() == {"latency"}


async def test_a_snoozed_proposal_cant_be_rejected_again(client):
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "snoozed_7d"})

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "permanent_skip"})

    assert resp.status_code == 400
