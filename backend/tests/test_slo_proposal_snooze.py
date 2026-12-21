"""Turning down an SLO proposal, and the History listing.

    "Not now": POST .../snooze {"days": 7} (1-90, default 7), or the older
        POST .../reject {"reason": "snoozed_7d"} ──▶ status snoozed, snoozed_until = now + days
    "Never": POST .../dismiss, or reject with any other reason ──▶ status rejected
    agent: neither is proposed afresh; when a snooze ends the daily re-check brings
        that same proposal back as pending (re-checked), never a duplicate
    GET /api/slos/proposals?status=pending|approved|rejected|snoozed|all

Before, both just set status "rejected", and the agent re-proposed the same
SLO on its next run (only pending proposals were skipped).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from ulid import ULID

from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from tests.test_slo_agent import _seed_service

SERVICE, OPERATION = "payment-service", "POST /api/payments"


async def _proposal(slo_type: SloType, status: str = "pending") -> SloProposal:
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 250.0,
        reasoning="baseline + headroom", observed_baseline=0.998, headroom_pct=20.0, status=status,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


async def _proposed_types() -> set[str]:
    agent = SloAgent()
    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
        analysis = await agent.reason(await agent.observe())
    return {p["type"] for p in analysis["proposals"] if p["operation"] == OPERATION}


def _snoozed_for(proposal: SloProposal) -> timedelta:
    return proposal.snoozed_until - datetime.now(timezone.utc)


async def test_both_types_are_proposed_to_begin_with():
    await _seed_service()
    assert await _proposed_types() == {"availability", "latency"}


# --- "Not now" ---------------------------------------------------------------------------------


async def test_not_now_snoozes_for_a_week(client):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "snoozed_7d"})

    assert resp.json()["data"]["status"] == "snoozed"
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "snoozed"
    assert timedelta(days=6, hours=23) < _snoozed_for(stored) <= timedelta(days=7)
    assert stored.reasoning == "baseline + headroom"  # a snooze isn't a rejection note
    assert await _proposed_types() == {"availability"}  # only the snoozed type is held back


async def test_snooze_defaults_to_seven_days(client):
    proposal = await _proposal(SloType.LATENCY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/snooze")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["status"] == "snoozed" and data["snoozed_until"]
    assert timedelta(days=6, hours=23) < _snoozed_for(await storage.get_slo_proposal(proposal.id)) <= timedelta(days=7)


async def test_snooze_for_a_chosen_number_of_days(client):
    proposal = await _proposal(SloType.AVAILABILITY)

    await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={"days": 30})

    stored = await storage.get_slo_proposal(proposal.id)
    assert timedelta(days=29, hours=23) < _snoozed_for(stored) <= timedelta(days=30)
    # A snoozed proposal can be snoozed again (from History), for a new period.
    resp = await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={"days": 1})
    assert resp.status_code == 200
    assert _snoozed_for(await storage.get_slo_proposal(proposal.id)) <= timedelta(days=1)


@pytest.mark.parametrize("days", [0, 91])
async def test_snooze_days_are_one_to_ninety(client, days):
    proposal = await _proposal(SloType.LATENCY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={"days": days})

    assert resp.status_code == 422
    assert (await storage.get_slo_proposal(proposal.id)).status == "pending"


async def test_a_snooze_ends_and_the_same_proposal_comes_back(client, heuristic_slo_agent):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={"days": 7})
    stored = await storage.get_slo_proposal(proposal.id)
    stored.snoozed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    await storage.save_slo_proposal(stored)

    # Not proposed afresh: the re-check brings the snoozed one back instead.
    assert await _proposed_types() == {"availability"}
    await heuristic_slo_agent.run_cycle()

    back = await storage.get_slo_proposal(proposal.id)
    assert back.status == "pending"
    assert back.snoozed_until is None
    assert back.rechecked_at is not None
    pending_latency = [p.id for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.LATENCY]
    assert pending_latency == [proposal.id]


async def test_a_snooze_ends_on_an_operation_failing_ten_percent_or_more_and_the_card_comes_back(
    heuristic_slo_agent, memory_telemetry_store,
):
    """Its operation gets no target from today's metrics, but the card is re-checked as any other: it comes
    back with its target and says how bad it is now."""
    from tests.test_slo_proposal_recheck import FAILED, OF, failing_card

    snoozed = await failing_card(
        memory_telemetry_store, status="snoozed", snoozed_until=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    await heuristic_slo_agent.run_cycle()

    back = await storage.get_slo_proposal(snoozed.id)
    assert (back.status, back.snoozed_until, back.decided_by) == ("pending", None, "agent")
    assert back.decided_at is not None and back.rechecked_at is not None
    assert back.proposed_target == 0.9
    assert back.observed_share == pytest.approx(1 - FAILED / OF, abs=1e-4)


async def test_a_snooze_that_hasnt_ended_stays(heuristic_slo_agent):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY, status="snoozed")
    proposal.snoozed_until = datetime.now(timezone.utc) + timedelta(days=3)
    await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "snoozed" and stored.rechecked_at is None


# --- "Never" -----------------------------------------------------------------------------------


async def test_never_is_final(client):
    await _seed_service()
    proposal = await _proposal(SloType.AVAILABILITY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "permanent_skip"})

    assert resp.json()["data"]["status"] == "rejected"
    assert (await storage.get_slo_proposal(proposal.id)).snoozed_until is None
    assert await _proposed_types() == {"latency"}


async def test_dismiss_is_final(client):
    await _seed_service()
    proposal = await _proposal(SloType.AVAILABILITY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")

    assert resp.status_code == 200
    assert resp.json()["data"]["status"] == "rejected"
    assert await _proposed_types() == {"latency"}


async def test_a_snoozed_proposal_can_be_dismissed(client):
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/snooze")

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")

    assert resp.status_code == 200
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "rejected" and stored.snoozed_until is None


async def test_a_dismissed_proposal_is_never_rechecked_or_proposed_again(heuristic_slo_agent):
    await _seed_service()
    proposal = await _proposal(SloType.LATENCY, status="rejected")
    proposal.created_at = datetime.now(timezone.utc) - timedelta(days=5)
    await storage.save_slo_proposal(proposal)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "rejected" and stored.rechecked_at is None
    latency = [p for p in await storage.list_slo_proposals() if p.slo_type == SloType.LATENCY]
    assert [p.id for p in latency] == [proposal.id]  # nothing new for the dismissed type


async def test_a_snoozed_proposal_cant_be_rejected_again(client):
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "snoozed_7d"})

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "permanent_skip"})

    assert resp.status_code == 400


@pytest.mark.parametrize("action", ["snooze", "dismiss"])
async def test_an_accepted_proposal_cant_be_snoozed_or_dismissed(client, action):
    proposal = await _proposal(SloType.LATENCY, status="approved")

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/{action}")

    assert resp.status_code == 400


async def test_unknown_proposal_is_404(client):
    assert (await client.post(f"/api/slos/proposals/{ULID()}/snooze")).status_code == 404
    assert (await client.post(f"/api/slos/proposals/{ULID()}/dismiss")).status_code == 404


# --- History -----------------------------------------------------------------------------------


async def test_proposals_list_by_status(client):
    ids = {status: (await _proposal(SloType.LATENCY, status=status)).id
           for status in ("pending", "approved", "rejected", "snoozed")}

    for status, proposal_id in ids.items():
        resp = await client.get(f"/api/slos/proposals?status={status}")
        assert [p["id"] for p in resp.json()["data"]] == [proposal_id], status
    everything = await client.get("/api/slos/proposals?status=all")
    assert {p["id"] for p in everything.json()["data"]} == set(ids.values())
    assert everything.json()["meta"]["total"] == 4
    assert (await client.get("/api/slos/proposals?status=dismissed")).status_code == 400


async def test_every_proposal_response_carries_the_new_fields(client):
    proposal = await _proposal(SloType.LATENCY)
    await client.post(f"/api/slos/proposals/{proposal.id}/snooze")

    [listed] = (await client.get("/api/slos/proposals?status=snoozed")).json()["data"]

    assert listed["snoozed_until"]
    for field in ("provisional", "data_hours", "rechecked_at", "previous_target", "risk", "met_pct"):
        assert field in listed, field
    assert listed["risk"] in ("roomy", "tight", "risky")
