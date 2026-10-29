"""What Decisions → History shows about each SLO proposal.

    accept, accept-all, reject, snooze, dismiss ──▶ decided_by = the person's username,
        decided_at = now (UTC)
    the daily re-check bringing a snoozed proposal back ──▶ decided_by "agent"
    never decided ──▶ both null
    every proposal response (list, PATCH, snooze, dismiss, reject, restore) carries them

    POST .../restore (operator or admin): snoozed or dismissed ──▶ pending, snooze cleared,
        re-checked on the agent's next run; audited as the person's "Brought back an SLO
        proposal"; 409 when pending or accepted, 404 when unknown, 403 for a viewer

    slo_id: the SLO accept (or accept-all) created; null otherwise. Proposals accepted
        before it existed are linked once at start from their accept_slo_proposal audit
        entries (input_data.slo_id), within their own tenant
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.recheck import recheck_due
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from tests.test_slo_agent import _seed_service

SERVICE, OPERATION = "payment-service", "POST /api/payments"
DECISION_FIELDS = ("decided_by", "decided_at")


async def _proposal(
    slo_type: SloType = SloType.LATENCY, status: str = "pending", **fields: object,
) -> SloProposal:
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 250.0,
        reasoning="baseline + headroom", observed_baseline=0.998 if slo_type == SloType.AVAILABILITY else 200.0,
        headroom_pct=20.0, status=status, **fields,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


def _just_now(value: datetime | str | None) -> bool:
    """A time within the last minute, in UTC."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return (
        value is not None
        and value.utcoffset() == timedelta(0)
        and timedelta(0) <= datetime.now(timezone.utc) - value < timedelta(minutes=1)
    )


async def _listed(client, proposal_id: str) -> dict:
    [listed] = [p for p in (await client.get("/api/slos/proposals?status=all")).json()["data"] if p["id"] == proposal_id]
    return listed


# --- decided_by / decided_at ---------------------------------------------------------------------


async def test_a_proposal_nobody_decided_says_so(client):
    proposal = await _proposal()

    listed = await _listed(client, proposal.id)

    assert listed["decided_by"] is None and listed["decided_at"] is None
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.decided_by is None and stored.decided_at is None


async def test_accepting_records_who_and_when(client):
    await _seed_service()
    proposal = await _proposal()

    assert (await client.post(f"/api/slos/proposals/{proposal.id}/accept")).status_code == 200

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "approved"
    assert stored.decided_by == "admin"  # the signed-in user (auth is off in tests: admin)
    assert _just_now(stored.decided_at)
    listed = await _listed(client, proposal.id)
    assert listed["decided_by"] == "admin" and _just_now(listed["decided_at"])


async def test_accept_all_records_who_and_when_on_each_one(client):
    await _seed_service()
    first = await _proposal()
    duplicate = await _proposal()  # same service, operation and type: skipped, still approved
    other = await _proposal(SloType.AVAILABILITY)

    resp = await client.post("/api/slos/proposals/accept-all")

    assert resp.json()["data"] == {"created": 2, "skipped_duplicates": 1}
    for proposal in (first, duplicate, other):
        stored = await storage.get_slo_proposal(proposal.id)
        assert stored.status == "approved"
        assert stored.decided_by == "admin" and _just_now(stored.decided_at)


@pytest.mark.parametrize(("reason", "status"), [("snoozed_7d", "snoozed"), ("too strict", "rejected")])
async def test_rejecting_records_who_and_when(client, reason, status):
    proposal = await _proposal()

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": reason})

    data = resp.json()["data"]
    assert data["status"] == status
    assert data["decided_by"] == "admin" and _just_now(data["decided_at"])
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.decided_by == "admin" and stored.decided_at == datetime.fromisoformat(data["decided_at"])


@pytest.mark.parametrize("action", ["snooze", "dismiss"])
async def test_snooze_and_dismiss_record_who_and_when(client, action):
    proposal = await _proposal()

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/{action}")

    data = resp.json()["data"]
    assert data["decided_by"] == "admin" and _just_now(data["decided_at"])
    if action == "snooze":  # the snooze runs from the decision
        decided = datetime.fromisoformat(data["decided_at"])
        assert datetime.fromisoformat(data["snoozed_until"]) - decided == timedelta(days=7)


async def test_the_decider_is_the_signed_in_person(client, as_role):
    proposal = await _proposal()
    headers = await as_role(Role.OPERATOR)
    username = (await client.get("/api/auth/me", headers=headers)).json()["username"]

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/dismiss", headers=headers)

    assert resp.json()["data"]["decided_by"] == username != "admin"


async def test_the_recheck_bringing_a_snooze_back_is_the_agents_decision(client, heuristic_slo_agent):
    await _seed_service()
    proposal = await _proposal()
    await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={"days": 7})
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.decided_by == "admin"
    stored.snoozed_until = datetime.now(timezone.utc) - timedelta(minutes=1)
    await storage.save_slo_proposal(stored)

    await heuristic_slo_agent.run_cycle()

    back = await storage.get_slo_proposal(proposal.id)
    assert back.status == "pending"
    assert back.decided_by == "agent"
    assert _just_now(back.decided_at) and back.decided_at == back.rechecked_at
    listed = await _listed(client, proposal.id)
    assert listed["decided_by"] == "agent"


async def test_a_routine_recheck_of_a_pending_proposal_decides_nothing(heuristic_slo_agent):
    await _seed_service()
    proposal = await _proposal(created_at=datetime.now(timezone.utc) - timedelta(days=3))

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.rechecked_at is not None
    assert stored.decided_by is None and stored.decided_at is None


async def test_every_proposal_response_carries_the_decision_fields(client):
    proposal = await _proposal()

    patched = (await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 300.0})).json()
    snoozed = (await client.post(f"/api/slos/proposals/{proposal.id}/snooze")).json()
    dismissed = (await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")).json()
    for status in ("rejected", "all"):
        [listed] = (await client.get(f"/api/slos/proposals?status={status}")).json()["data"]
        for field in DECISION_FIELDS:
            assert field in listed, (status, field)

    for body in (patched, snoozed, dismissed):
        for field in DECISION_FIELDS:
            assert field in body["data"], field
    assert patched["data"]["decided_by"] is None  # a target edit isn't a decision
    assert dismissed["data"]["decided_by"] == "admin"


# --- POST .../restore ----------------------------------------------------------------------------


@pytest.mark.parametrize("turned_down", ["snooze", "dismiss"])
async def test_restore_brings_a_turned_down_proposal_back(client, turned_down):
    proposal = await _proposal()
    await client.post(f"/api/slos/proposals/{proposal.id}/{turned_down}")

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/restore")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["id"] == proposal.id
    assert data["status"] == "pending" and data["snoozed_until"] is None
    assert data["decided_by"] == "admin" and _just_now(data["decided_at"])
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.snoozed_until is None
    assert [p.id for p in await storage.list_slo_proposals("pending")] == [proposal.id]


async def test_restore_takes_the_rejection_note_off_a_rejected_proposal(client):
    proposal = await _proposal()
    await client.post(f"/api/slos/proposals/{proposal.id}/reject", json={"reason": "too strict"})
    assert "[REJECTED] too strict" in (await storage.get_slo_proposal(proposal.id)).reasoning

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/restore")

    assert resp.json()["data"]["reasoning"] == "baseline + headroom"


@pytest.mark.parametrize("status", ["pending", "approved"])
async def test_restore_is_409_when_there_is_nothing_to_bring_back(client, status):
    proposal = await _proposal(status=status)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/restore")

    assert resp.status_code == 409
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == status and stored.decided_by is None


async def test_restore_of_an_unknown_proposal_is_404(client):
    assert (await client.post(f"/api/slos/proposals/{ULID()}/restore")).status_code == 404


async def test_restore_is_for_operators_and_admins(client, as_role):
    proposal = await _proposal(status="rejected")

    viewer = await client.post(f"/api/slos/proposals/{proposal.id}/restore", headers=await as_role(Role.VIEWER))

    assert viewer.status_code == 403
    assert (await storage.get_slo_proposal(proposal.id)).status == "rejected"
    for role in (Role.OPERATOR, Role.ADMIN):
        proposal = await _proposal(status="snoozed", snoozed_until=datetime.now(timezone.utc) + timedelta(days=3))
        resp = await client.post(f"/api/slos/proposals/{proposal.id}/restore", headers=await as_role(role))
        assert resp.status_code == 200, role


async def test_restore_is_audited_as_the_persons(client, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    proposal = await _proposal()
    await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")

    await client.post(f"/api/slos/proposals/{proposal.id}/restore")

    entries = (await client.get(f"/api/audit?actor=person&service={SERVICE}")).json()["data"]
    restore = entries[0]
    assert restore["action_type"] == "restore_slo_proposal"
    assert restore["action_label"] == "Brought back an SLO proposal"
    assert (restore["actor"], restore["operation"]) == ("admin", OPERATION)
    assert restore["input_data"]["proposal_id"] == proposal.id
    assert restore["input_data"]["previous_status"] == "rejected"
    assert restore["description"] == f"Brought back the proposed latency SLO for {SERVICE} {OPERATION}"


async def test_a_restored_proposal_is_rechecked_on_the_agents_next_run(client, heuristic_slo_agent):
    await _seed_service()
    # Checked an hour ago, then dismissed: a day isn't up, but the restore makes it due.
    proposal = await _proposal(
        created_at=datetime.now(timezone.utc) - timedelta(days=3),
        rechecked_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")
    await client.post(f"/api/slos/proposals/{proposal.id}/restore")
    restored = await storage.get_slo_proposal(proposal.id)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending"
    assert stored.rechecked_at > restored.decided_at  # re-checked after the restore
    assert stored.decided_by == "admin"  # still the person's: the re-check changed no status
    latency = [p for p in await storage.list_slo_proposals() if p.slo_type == SloType.LATENCY]
    assert [p.id for p in latency] == [proposal.id]  # no fresh duplicate

    # Once re-checked, it waits a day like any other pending proposal.
    await heuristic_slo_agent.run_cycle()
    assert (await storage.get_slo_proposal(proposal.id)).rechecked_at == stored.rechecked_at


def test_recheck_due_after_a_restore():
    now = datetime.now(timezone.utc)
    checked = now - timedelta(hours=2)

    def pending(**fields) -> SloProposal:
        return SloProposal(
            id="p", agent_id="slo-agent", service_name="s", operation_name="o", slo_type=SloType.LATENCY,
            proposed_target=1.0, reasoning="r", observed_baseline=0.0, headroom_pct=0.0,
            created_at=now - timedelta(days=3), rechecked_at=checked, **fields,
        )

    assert not recheck_due(pending(), now)
    assert recheck_due(pending(decided_by="alice", decided_at=checked + timedelta(minutes=5)), now)
    # The re-check that brought a snooze back set both at once: not due again.
    assert not recheck_due(pending(decided_by="agent", decided_at=checked), now)


# --- slo_id ----------------------------------------------------------------------------------------


async def test_accept_links_the_proposal_to_the_slo_it_created(client):
    await _seed_service()
    proposal = await _proposal()

    slo = (await client.post(f"/api/slos/proposals/{proposal.id}/accept")).json()["data"]

    assert (await storage.get_slo_proposal(proposal.id)).slo_id == slo["id"]
    assert (await _listed(client, proposal.id))["slo_id"] == slo["id"]
    assert (await storage.get_slo(slo["id"])).target == 250.0


async def test_accept_all_links_each_proposal_to_its_slo(client):
    await _seed_service()
    latency = await _proposal()
    duplicate = await _proposal()
    availability = await _proposal(SloType.AVAILABILITY)

    await client.post("/api/slos/proposals/accept-all")

    slos = {slo.slo_type: slo.id for slo in await storage.list_slos()}
    assert len(slos) == 2
    linked = {p.id: (await storage.get_slo_proposal(p.id)).slo_id for p in (latency, duplicate, availability)}
    assert linked[availability.id] == slos[SloType.AVAILABILITY]
    # The duplicate created no SLO of its own: it links to the one made for the same SLO.
    assert linked[latency.id] == linked[duplicate.id] == slos[SloType.LATENCY]


@pytest.mark.parametrize("status", ["pending", "snoozed", "rejected"])
async def test_a_proposal_that_wasnt_accepted_has_no_slo(client, status):
    proposal = await _proposal(status=status)

    assert (await _listed(client, proposal.id))["slo_id"] is None


async def _older_accept(proposal_id: str, slo_id: object) -> None:
    """The audit entry an accept wrote before proposals recorded slo_id."""
    await audit_logger.log_action(
        agent_id="slo-agent", action_type="accept_slo_proposal", description="Accepted the proposed SLO",
        input_data={"proposal_id": proposal_id, "service": SERVICE, "slo_id": slo_id}, person="alice",
    )


async def test_older_accepted_proposals_are_linked_once_from_the_audit_log(_pg_storage):
    long_ago = datetime.now(timezone.utc) - timedelta(days=10)
    accepted = await _proposal(status="approved", created_at=long_ago)
    unaudited = await _proposal(status="approved", created_at=long_ago)  # an accept-all duplicate
    no_slo_id = await _proposal(status="approved", created_at=long_ago)
    linked = await _proposal(status="approved", created_at=long_ago, slo_id="slo-already")
    waiting = await _proposal(created_at=long_ago)
    await _older_accept(accepted.id, "slo-1")
    await _older_accept(no_slo_id.id, None)  # an entry without slo_id fills nothing
    await _older_accept(linked.id, "slo-other")  # never overwrites a link
    await _older_accept(waiting.id, "slo-2")  # only approved proposals are linked
    before = await storage.count_audit_entries(), await storage.count_slo_proposals()

    assert await _pg_storage._slos.backfill_proposal_slo_ids(_pg_storage.db) >= 1

    after = {p.id: (await storage.get_slo_proposal(p.id)).slo_id for p in (accepted, unaudited, no_slo_id, linked, waiting)}
    assert after == {
        accepted.id: "slo-1", unaudited.id: None, no_slo_id.id: None, linked.id: "slo-already", waiting.id: None,
    }
    # Idempotent, and nothing is deleted.
    assert await _pg_storage._slos.backfill_proposal_slo_ids(_pg_storage.db) == 0
    await _pg_storage.backfill_proposal_slo_ids()  # as at start: logs, never raises
    assert (await storage.get_slo_proposal(accepted.id)).slo_id == "slo-1"
    assert (await storage.count_audit_entries(), await storage.count_slo_proposals()) == before


async def test_the_link_comes_from_the_proposals_own_tenant(_pg_storage):
    proposal = await _proposal(status="approved", created_at=datetime.now(timezone.utc) - timedelta(days=1))
    tenant = get_tenant_id()
    set_tenant_id(f"{tenant}_other")
    try:
        await _older_accept(proposal.id, "someone-elses-slo")
    finally:
        set_tenant_id(tenant)

    await _pg_storage._slos.backfill_proposal_slo_ids(_pg_storage.db)

    assert (await storage.get_slo_proposal(proposal.id)).slo_id is None
