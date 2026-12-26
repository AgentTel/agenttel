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

    POST .../accept {"target"?: number}: the target is set as PATCH sets it (headroom,
        target_edited, backtest) and saved with the accept, or not at all: an invalid
        target is a 422 and a failed accept leaves the proposal as it was

    accept is all or nothing: one transaction claims the proposal (only while pending),
        saves the SLO and the audit entry; of two accepts at once one wins, the other
        is a 400. The budget is measured after the commit, and a failure there is "No
        data", never an error.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.handlers import execute_proposal_rechecks
from agenttel_server.agents.slo.recheck import recheck_due, recheck_update
from agenttel_server.api import slos as slos_api
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.slo.proposals import headroom_pct
from tests import sli_traffic
from tests.test_slo_agent import _seed_service

SERVICE, OPERATION = "payment-service", "POST /api/payments"
HISTORY_FIELDS = ("decided_by", "decided_at", "slo_id")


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

    assert resp.json()["data"] == {"created": 2, "skipped_duplicates": 1, "skipped_invalid": 0}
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


async def test_every_proposal_response_carries_the_history_fields(client):
    proposal = await _proposal()

    patched = (await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 300.0})).json()
    snoozed = (await client.post(f"/api/slos/proposals/{proposal.id}/snooze")).json()
    dismissed = (await client.post(f"/api/slos/proposals/{proposal.id}/dismiss")).json()
    for status in ("rejected", "all"):
        [listed] = (await client.get(f"/api/slos/proposals?status={status}")).json()["data"]
        for field in HISTORY_FIELDS:
            assert field in listed, (status, field)
    restored = (await client.post(f"/api/slos/proposals/{proposal.id}/restore")).json()

    for body in (patched, snoozed, dismissed, restored):
        for field in HISTORY_FIELDS:
            assert field in body["data"], field
    assert patched["data"]["decided_by"] is None  # a target edit isn't a decision
    assert dismissed["data"]["decided_by"] == restored["data"]["decided_by"] == "admin"
    assert restored["data"]["slo_id"] is None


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
    assert "rejection_note" not in restore["input_data"]  # dismissed without a reason
    assert restore["description"] == f"Brought back the proposed latency SLO for {SERVICE} {OPERATION}"


async def test_restore_keeps_the_rejection_reason_in_its_audit_entry(client, monkeypatch):
    """A reason typed before rejections were audited lives only in the reasoning: the
    restore that takes it off records it."""
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    proposal = await _proposal(status="rejected")
    proposal.reasoning += f"{slos_api.REJECTION_NOTE}too noisy for checkout"
    await storage.save_slo_proposal(proposal)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/restore")

    assert resp.json()["data"]["reasoning"] == "baseline + headroom"
    [restore] = (await client.get(f"/api/audit?actor=person&service={SERVICE}")).json()["data"]
    assert restore["action_type"] == "restore_slo_proposal"
    assert restore["input_data"]["rejection_note"] == "too noisy for checkout"


# --- a re-check computed before a restore -----------------------------------------------------------


async def test_a_stale_recheck_leaves_a_persons_restore_alone(client):
    """decide() reads a proposal whose snooze ended and plans to bring it back; a person
    brings it back first. Applying the plan refreshes the evidence, and the decision
    stays the person's."""
    proposal = await _proposal(status="snoozed", snoozed_until=datetime.now(timezone.utc) - timedelta(minutes=1))
    planned_at = datetime.now(timezone.utc)
    fresh = {"target": 260.0, "baseline": 210.0, "headroom_pct": 23.8, "reasoning": "today's p99 + headroom"}
    action = AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="recheck_slo_proposals",
        description="Re-checked 1 SLO proposal(s) against the latest data",
        params={"rechecks": [{
            "proposal_id": proposal.id, "from_target": proposal.proposed_target,
            "update": recheck_update(proposal, fresh, [], 48.0, False, planned_at),
        }]},
        tenant_id=get_tenant_id(),
    )
    assert action.params["rechecks"][0]["update"]["decided_by"] == "agent"  # the plan, as decide() made it
    restored = (await client.post(f"/api/slos/proposals/{proposal.id}/restore")).json()["data"]

    with in_the_gate("slo-agent"):
        await execute_proposal_rechecks("slo-agent", None, action)

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.snoozed_until is None
    assert stored.decided_by == "admin"
    assert stored.decided_at == datetime.fromisoformat(restored["decided_at"])
    assert stored.rechecked_at == planned_at and stored.proposed_target == 260.0  # the evidence is refreshed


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
            created_at=now - timedelta(days=3), rechecked_at=checked, observed_share=1.0, **fields,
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


def _agent_slo(slo_type: SloType = SloType.LATENCY, created_by: str = "slo-agent") -> SloDefinition:
    return SloDefinition(
        id=str(ULID()), name=f"{SERVICE}-{slo_type.value}", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, target=250.0 if slo_type == SloType.LATENCY else 0.999, created_by=created_by,
    )


async def test_an_unaudited_accept_is_linked_through_its_one_slo(_pg_storage):
    """An accept-all duplicate, or an accept from before accepts were audited: linked to
    the one SLO the agent's proposal could have become, and to none when there are two."""
    long_ago = datetime.now(timezone.utc) - timedelta(days=10)
    duplicate = await _proposal(status="approved", created_at=long_ago)
    twice = await _proposal(SloType.AVAILABILITY, status="approved", created_at=long_ago)
    made = _agent_slo()
    for slo in (made, _agent_slo(created_by="alice"), _agent_slo(SloType.AVAILABILITY), _agent_slo(SloType.AVAILABILITY)):
        await storage.save_slo(slo)  # alice's own SLO isn't one an accept made

    assert await _pg_storage._slos.backfill_proposal_slo_ids(_pg_storage.db) >= 1

    assert (await storage.get_slo_proposal(duplicate.id)).slo_id == made.id
    assert (await storage.get_slo_proposal(twice.id)).slo_id is None


class _SqlSpy:
    """The storage connection, noting each statement it runs."""

    def __init__(self, db) -> None:
        self._db = db
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(sql)
        return self._db.execute(sql, params)

    async def executemany(self, sql, params_seq) -> None:
        self.sql.append(sql)
        await self._db.executemany(sql, params_seq)


async def test_a_second_start_reads_no_audit_rows(_pg_storage, client):
    long_ago = datetime.now(timezone.utc) - timedelta(days=10)
    accepted = await _proposal(status="approved", created_at=long_ago)
    unlinkable = await _proposal(SloType.AVAILABILITY, status="approved", created_at=long_ago)
    await _older_accept(accepted.id, "slo-1")
    await _pg_storage._slos.backfill_proposal_slo_ids(_pg_storage.db)  # the first start

    spy = _SqlSpy(_pg_storage.db)
    assert await _pg_storage._slos.backfill_proposal_slo_ids(spy) == 0

    assert [sql for sql in spy.sql if "audit_entries" in sql] == []
    assert (await storage.get_slo_proposal(accepted.id)).slo_id == "slo-1"
    # Checked and marked, and still null wherever it is read.
    assert (await storage.get_slo_proposal(unlinkable.id)).slo_id is None
    assert (await _listed(client, unlinkable.id))["slo_id"] is None


async def test_the_accept_read_has_its_own_index(_pg_storage):
    async with _pg_storage.db.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_audit_accept_proposal'"
    ) as cur:
        [row] = await cur.fetchall()
    assert "(tenant_id, \"timestamp\")" in row["indexdef"]
    assert "WHERE (action_type = 'accept_slo_proposal'::text)" in row["indexdef"]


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


# --- accept with a target ----------------------------------------------------------------------------

EDIT_FIELDS = ("proposed_target", "target_edited", "headroom_pct", "met_pct", "risk")


async def test_accept_with_an_availability_target_takes_a_fraction(client):
    proposal = await _proposal(SloType.AVAILABILITY)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 0.995})

    assert resp.status_code == 200
    slo = resp.json()["data"]
    assert slo["target"] == 0.995 and (await storage.get_slo(slo["id"])).target == 0.995
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "approved" and stored.slo_id == slo["id"]
    assert stored.proposed_target == 0.995 and stored.target_edited is True
    assert stored.headroom_pct == headroom_pct(SloType.AVAILABILITY, 0.998, 0.995)
    assert stored.decided_by == "admin"


async def test_accept_with_a_target_edits_it_as_patch_does(client, memory_telemetry_store):
    """Twin proposals: PATCH then accept, and accept with the target, end up alike."""
    await sli_traffic.seed_operation()
    for hour in range(48):  # ~100 ms p99 every hour: a 90 ms target misses each one
        await sli_traffic.write_traffic(
            memory_telemetry_store, sli_traffic.SERVICE, sli_traffic.OPERATION, requests=600,
            latency_ms=100.0, at=datetime.now(timezone.utc) - timedelta(hours=hour, minutes=1),
        )
    twins = []
    for _ in range(2):
        twin = SloProposal(
            id=str(ULID()), agent_id="slo-agent", service_name=sli_traffic.SERVICE,
            operation_name=sli_traffic.OPERATION, slo_type=SloType.LATENCY, proposed_target=120.0,
            reasoning="r", observed_baseline=100.0, headroom_pct=20.0, met_pct=100.0,
        )
        await storage.save_slo_proposal(twin)
        twins.append(twin)
    patched, accepted = twins

    await client.patch(f"/api/slos/proposals/{patched.id}", json={"proposed_target": 90.0})
    await client.post(f"/api/slos/proposals/{patched.id}/accept")
    resp = await client.post(f"/api/slos/proposals/{accepted.id}/accept", json={"target": 90.0})

    assert resp.json()["data"]["target"] == 90.0
    via_patch, in_one = [await storage.get_slo_proposal(p.id) for p in twins]
    assert in_one.met_pct == 0.0 and in_one.risk == "risky"  # backtested against 90 ms
    for field in EDIT_FIELDS:
        assert getattr(in_one, field) == getattr(via_patch, field), field


async def test_an_invalid_target_changes_nothing(client):
    proposal = await _proposal()

    for body in ({"target": "tight"}, {"target": [250]}, {"proposed_target": 300.0}):
        resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json=body)
        assert resp.status_code == 422, body

    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.decided_by is None and stored.slo_id is None
    assert stored.proposed_target == 250.0 and stored.target_edited is False
    assert await storage.list_slos() == []
    assert await storage.count_audit_entries() == 0


@pytest.mark.parametrize(("status", "code"), [("approved", 400), ("rejected", 400), ("snoozed", 400)])
async def test_accept_with_a_target_keeps_the_status_rules(client, status, code):
    proposal = await _proposal(status=status)

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 300.0})

    assert resp.status_code == code
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.proposed_target == 250.0 and stored.target_edited is False
    unknown = await client.post(f"/api/slos/proposals/{ULID()}/accept", json={"target": 300.0})
    assert unknown.status_code == 404


@pytest.mark.parametrize("body", [None, {}, {"target": None}, {"target": 250.0}])
async def test_accept_without_a_new_target_is_as_before(client, body):
    proposal = await _proposal()

    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", **({} if body is None else {"json": body}))

    assert resp.status_code == 200
    assert resp.json()["data"]["target"] == 250.0
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "approved" and stored.slo_id == resp.json()["data"]["id"]
    assert stored.target_edited is False and stored.headroom_pct == 20.0


async def test_accept_with_a_target_audits_the_accept_as_patch_would(client, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    edited, accepted = await _proposal(), await _proposal(SloType.AVAILABILITY)

    # PATCH records no entry of its own; neither does the edit made with an accept.
    await client.patch(f"/api/slos/proposals/{edited.id}", json={"proposed_target": 300.0})
    assert (await client.get("/api/audit?actor=person")).json()["data"] == []
    slo = (await client.post(f"/api/slos/proposals/{accepted.id}/accept", json={"target": 0.99})).json()["data"]

    [entry] = (await client.get("/api/audit?actor=person")).json()["data"]
    assert entry["action_type"] == "accept_slo_proposal" and entry["actor"] == "admin"
    assert entry["input_data"]["target"] == 0.99 and entry["input_data"]["slo_id"] == slo["id"]


# --- accept: all or nothing -------------------------------------------------------------------------


async def test_a_failure_inside_the_accept_saves_nothing(client, monkeypatch, _pg_storage):
    """The SLO row is written, then the transaction fails: no SLO, no audit entry, and the
    proposal is still pending at its own target."""
    proposal = await _proposal()
    save_slo = _pg_storage._slos.save_slo

    async def saved_then_failed(db, tenant_id, slo):
        await save_slo(db, tenant_id, slo)
        raise RuntimeError("connection lost")

    monkeypatch.setattr(_pg_storage._slos, "save_slo", saved_then_failed)
    with pytest.raises(RuntimeError):
        await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 300.0})
    monkeypatch.undo()

    assert await storage.list_slos() == []
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.decided_by is None and stored.slo_id is None
    assert stored.proposed_target == 250.0 and stored.target_edited is False and stored.headroom_pct == 20.0
    assert await storage.count_audit_entries() == 0


@pytest.mark.parametrize("failing", ["measure", "save"])
async def test_a_budget_failure_after_the_accept_is_no_data_not_an_error(client, monkeypatch, failing):
    proposal = await _proposal()

    async def broken(*args, **kwargs):
        raise RuntimeError("telemetry query failed")

    monkeypatch.setattr(*((slos_api, "measure_slos") if failing == "measure" else (storage, "save_slo_budget")), broken)
    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 300.0})
    monkeypatch.undo()

    assert resp.status_code == 200
    [slo] = await storage.list_slos()
    assert slo.id == resp.json()["data"]["id"] and slo.target == 300.0
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "approved" and stored.slo_id == slo.id
    assert stored.proposed_target == 300.0 and stored.target_edited is True
    budget = await storage.get_slo_budget(slo.id)
    if failing == "measure":  # saved as "No data": the SLO agent's next run measures it
        assert budget is not None and budget.has_data is False
    else:
        assert budget is None


async def test_two_accepts_at_once_create_one_slo(client, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    proposal = await _proposal()

    first, second = await asyncio.gather(
        client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 300.0}),
        client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": 280.0}),
    )

    assert sorted([first.status_code, second.status_code]) == [200, 400]
    won, lost = (first, second) if first.status_code == 200 else (second, first)
    assert lost.json()["detail"] == "Proposal is approved"
    [slo] = await storage.list_slos()
    assert slo.id == won.json()["data"]["id"]
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.slo_id == slo.id and stored.proposed_target == slo.target
    [entry] = (await client.get("/api/audit?actor=person")).json()["data"]
    assert entry["action_type"] == "accept_slo_proposal" and entry["input_data"]["slo_id"] == slo.id


async def test_accept_all_and_an_accept_at_once_create_one_slo(client):
    proposal = await _proposal()

    accept_all, accept = await asyncio.gather(
        client.post("/api/slos/proposals/accept-all"),
        client.post(f"/api/slos/proposals/{proposal.id}/accept"),
    )

    [slo] = await storage.list_slos()
    assert accept_all.json()["data"]["created"] + (accept.status_code == 200) == 1
    assert (await storage.get_slo_proposal(proposal.id)).slo_id == slo.id


# --- the target's range -----------------------------------------------------------------------------


@pytest.mark.parametrize(("slo_type", "target"), [
    (SloType.AVAILABILITY, 0.0),
    (SloType.AVAILABILITY, 1.0),
    (SloType.AVAILABILITY, 99.9),  # a percentage, not a fraction
    (SloType.AVAILABILITY, -0.5),
    (SloType.AVAILABILITY, float("nan")),
    (SloType.LATENCY, 0.0),
    (SloType.LATENCY, -250.0),
    (SloType.LATENCY, float("inf")),
    (SloType.LATENCY, float("nan")),
])
async def test_a_target_out_of_range_is_a_422_on_patch_and_accept(client, slo_type, target):
    proposal = await _proposal(slo_type)
    original = proposal.proposed_target

    def post(method: str, url: str, body: dict):
        # json.dumps writes NaN and Infinity, which Python's JSON parser accepts.
        return client.request(method, url, content=json.dumps(body), headers={"content-type": "application/json"})

    patched = await post("PATCH", f"/api/slos/proposals/{proposal.id}", {"proposed_target": target})
    accepted = await post("POST", f"/api/slos/proposals/{proposal.id}/accept", {"target": target})

    for resp in (patched, accepted):
        assert resp.status_code == 422, resp.text
        assert isinstance(resp.json()["detail"], str) and resp.json()["detail"]  # one plain sentence
    stored = await storage.get_slo_proposal(proposal.id)
    assert stored.status == "pending" and stored.proposed_target == original and stored.target_edited is False
    assert await storage.list_slos() == []


@pytest.mark.parametrize(("slo_type", "target"), [(SloType.AVAILABILITY, 0.9), (SloType.LATENCY, 0.5)])
async def test_a_target_in_range_is_taken(client, slo_type, target):
    proposal = await _proposal(slo_type)

    assert (await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": target})).status_code == 200
    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept", json={"target": target})

    assert resp.status_code == 200 and resp.json()["data"]["target"] == target


# --- History's order --------------------------------------------------------------------------------


async def test_proposals_sort_by_when_they_were_decided(client):
    now = datetime.now(timezone.utc)
    older = await _proposal(status="rejected", decided_by="alice", decided_at=now - timedelta(days=2),
                            created_at=now - timedelta(hours=1))
    newer = await _proposal(status="approved", decided_by="bob", decided_at=now - timedelta(hours=3),
                            created_at=now - timedelta(days=5))
    never = await _proposal(created_at=now - timedelta(days=1))

    def ids(order: str):
        return client.get(f"/api/slos/proposals?status=all&sort_by=decided_at&sort_order={order}")

    newest_first = [p["id"] for p in (await ids("desc")).json()["data"]]
    oldest_first = [p["id"] for p in (await ids("asc")).json()["data"]]

    assert newest_first == [newer.id, older.id, never.id]  # never decided: last either way
    assert oldest_first == [older.id, newer.id, never.id]
