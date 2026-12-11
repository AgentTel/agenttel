"""How often the agent re-checks a waiting proposal, as the API says it.

    recheck.recheck_every(proposal) ──▶ recheck_cadence(proposal) ──▶ "recheck_every": "hourly" | "daily"
        availability, under 24 h of data, the agent's target ──▶ hourly
        anything else (latency, a day of data or more, a target a person set) ──▶ daily
    GET /api/slos/proposals, the insights' proposals, snooze, dismiss, restore and PATCH: one field, one name

Before, the API didn't say, and the Decisions card said "daily" for a first-day availability proposal
the agent re-checks every hour.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.prompts import SLO_ANALYSIS_SYSTEM
from agenttel_server.agents.slo.recheck import RECHECK_EVERY, SAMPLE_RECHECK_EVERY, recheck_every
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from tests.sli_traffic import OPERATION, SERVICE

# (type, hours of data, target edited by a person) ──▶ what the API says
CASES = [
    (SloType.AVAILABILITY, 0.05, False, "hourly"),  # a fresh install's first card, made minutes in
    (SloType.AVAILABILITY, 3.0, False, "hourly"),
    (SloType.AVAILABILITY, 23.9, False, "hourly"),
    (SloType.AVAILABILITY, 24.0, False, "daily"),  # a full day: the daily check
    (SloType.AVAILABILITY, 30.0, False, "daily"),
    (SloType.AVAILABILITY, 3.0, True, "daily"),  # a person's target: the re-check keeps it
    (SloType.LATENCY, 6.0, False, "daily"),
    (SloType.LATENCY, 30.0, False, "daily"),
    (SloType.LATENCY, 6.0, True, "daily"),
]
each_case = pytest.mark.parametrize(("slo_type", "data_hours", "edited", "said"), CASES)


def _proposal(slo_type: SloType, data_hours: float, edited: bool = False, **fields: object) -> SloProposal:
    return SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type,
        proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 300.0, reasoning="r",
        observed_baseline=0.9995 if slo_type == SloType.AVAILABILITY else 200.0, headroom_pct=10.0,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=5), data_hours=data_hours,
        provisional=data_hours < 24, target_edited=edited, **fields,
    )


def _as_recheck_every_says(proposal: SloProposal) -> str:
    """What the agent's own rule gives, in the field's two words."""
    every = recheck_every(proposal)
    assert every in (SAMPLE_RECHECK_EVERY, RECHECK_EVERY)
    return "hourly" if every == SAMPLE_RECHECK_EVERY else "daily"


@each_case
def test_the_cadence_is_the_agents_own_rule(slo_type, data_hours, edited, said):
    from agenttel_server.agents.slo.recheck import recheck_cadence
    from agenttel_server.models.slo import RecheckCadence

    proposal = _proposal(slo_type, data_hours, edited)

    assert recheck_cadence(proposal) == RecheckCadence(said)
    assert said == _as_recheck_every_says(proposal)


@each_case
async def test_the_list_says_how_often_each_proposal_is_rechecked(client, memory_telemetry_store, slo_type, data_hours, edited, said):
    proposal = _proposal(slo_type, data_hours, edited)
    await storage.save_slo_proposal(proposal)

    resp = await client.get("/api/slos/proposals", params={"status": "pending", "limit": 200})

    assert resp.status_code == 200, resp.text
    [row] = resp.json()["data"]
    assert row["recheck_every"] == said == _as_recheck_every_says(proposal)


async def test_every_route_that_returns_a_proposal_says_it_by_one_name(client, memory_telemetry_store, all_agents):
    first_day = _proposal(SloType.AVAILABILITY, 3.0)
    latency = _proposal(SloType.LATENCY, 6.0)
    for proposal in (first_day, latency):
        await storage.save_slo_proposal(proposal)

    listed = {p["id"]: p["recheck_every"] for p in (await client.get("/api/slos/proposals")).json()["data"]}
    assert listed == {first_day.id: "hourly", latency.id: "daily"}

    insights = (await client.get("/api/agents/slo-agent/insights")).json()["data"]["proposals"]
    assert {p["id"]: p["recheck_every"] for p in insights} == {first_day.id: "hourly", latency.id: "daily"}

    snoozed = await client.post(f"/api/slos/proposals/{first_day.id}/snooze", json={})
    assert snoozed.status_code == 200, snoozed.text
    assert snoozed.json()["data"]["recheck_every"] == "hourly"
    restored = await client.post(f"/api/slos/proposals/{first_day.id}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["data"]["recheck_every"] == "hourly"

    # A person's target: the re-check keeps it, and comes daily
    edited = await client.patch(f"/api/slos/proposals/{first_day.id}", json={"proposed_target": 0.995})
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"]["recheck_every"] == "daily"

    dismissed = await client.post(f"/api/slos/proposals/{latency.id}/dismiss")
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["data"]["recheck_every"] == "daily"


async def test_the_list_says_it_for_every_status(client, memory_telemetry_store):
    """The field is there whatever the status, so every proposal the API returns has one shape."""
    for status in ("pending", "snoozed", "rejected", "approved"):
        await storage.save_slo_proposal(_proposal(SloType.AVAILABILITY, 3.0, status=status))

    rows = (await client.get("/api/slos/proposals", params={"status": "all"})).json()["data"]

    assert sorted(row["status"] for row in rows) == ["approved", "pending", "rejected", "snoozed"]
    assert {row["recheck_every"] for row in rows} == {"hourly"}


def test_the_response_model_requires_it():
    """A route that left it out would fail its response model, not send a card without it."""
    from agenttel_server.api.schemas import SloProposalResponse

    assert SloProposalResponse.model_fields["recheck_every"].is_required()


def test_the_prompt_says_the_cadence_the_agent_keeps():
    """The LLM can repeat it in reasoning that shows on cards."""
    assert (
        "Don't write that the target is provisional: the proposal carries that as a flag, and the agent re-checks it: "
        "hourly for availability, daily for latency."
    ) in " ".join(SLO_ANALYSIS_SYSTEM.split())
