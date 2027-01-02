"""What one row of the audit log says happened, on rows the agents, the approval workflow and the
logger write (GET /api/audit, which the audit log page and an agent's Activity read):

    done ─────────────────────────▶ "Lifted a freeze"
    waiting on a person ──────────▶ "Asked to lift a freeze", for every action type
    a person's approval ──────────▶ "Approved a request to lift a freeze", the person's row (Who reads
                                    "priya"), outcome Done (the run's own row says what came of it); where
                                    the run wrote no row, Done, or the run's failure where it failed
    a person's rejection ─────────▶ "Rejected a request to lift a freeze", the person's row, "Rejected by priya"
    failed, or ran and did nothing ▶ "Tried to lift a freeze", outcome_detail says which
    refused by policy ────────────▶ "Tried to lift a freeze", "Denied by policy"
    only recorded (record-only) ──▶ "Would have lifted a freeze"
    no label ─────────────────────▶ "Tried to: scale service", as "Would have: scale service"

A person's approval stored as the agent's, before a decision row was the person's, reads its approver
as who acted, as it is stored; a rejection stored then stays the agent's.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.tools import (
    DeployFreezeInput,
    _tool_enforce_deploy_freeze,
    _tool_lift_deploy_freeze,
)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditEntry
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE, ToolCallContext
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.approval import (
    approval_workflow,
    register_executor,
    unregister_executor,
)
from agenttel_server.platform.audit_labels import (
    ACTION_LABELS,
    PLAIN_FORMS,
    action_label_for,
    entry_label,
)
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import PolicyDecision, policy_engine
from tests.test_freeze_request_closing import SERVICE, _agent, _cycle, _no_llm, _slo

AGENT = "error-budget-agent"
ENDED = f"Nothing lifted: the freeze on {SERVICE} had already ended."


@pytest.fixture
def agent(monkeypatch, memory_telemetry_store):
    """The Error Budget agent under require-approval with no LLM, registered so an approval runs through it."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    before = agent_registry.get(AGENT)
    agent = _agent()
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(AGENT)
    if before is not None:
        agent_registry.register(before)


async def _left(slo: SloDefinition, remaining: float, sli_set: SliSet) -> None:
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=remaining, burn_rate=0.5, bad=(1 - remaining) * 100, total=100_000.0,
        allowed_bad=100.0, sli_set=sli_set, entry_lookback_days=90,
    ))


async def _ask_to_lift(agent) -> tuple[SloDefinition, str]:
    """The agent's own ask to lift a freeze: frozen while its SLO counted what the service served, it now
    counts every span, so a person decides. Returns the SLO and the request's id."""
    slo = await _slo()
    await _left(slo, 0.9, SliSet.ALL)
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT, sli_sets={slo.id: "served"})
    await _cycle(agent)
    [ask] = [a for a in await storage.list_approvals() if a.action_type == "lift_deploy_freeze"]
    return slo, ask.id


async def _rows(client: AsyncClient, query: str) -> list[tuple]:
    """(who, what, outcome, outcome_detail) for each row, newest first."""
    resp = await client.get(f"/api/audit?{query}")
    assert resp.status_code == 200, resp.text
    return [(e["actor_label"], e["action_label"], e["outcome"], e["outcome_detail"]) for e in resp.json()["data"]]


async def test_one_ask_to_lift_a_freeze_three_ways(client: AsyncClient, agent):
    """Asked; approved once the freeze had ended, so the run lifted nothing; and rejected."""
    _, ask_id = await _ask_to_lift(agent)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    await approval_workflow.resolve(ask_id, ApprovalDecision(approved=True, decided_by="priya"))
    second = await approval_workflow.create_request(
        agent_id=AGENT, action_id=str(uuid.uuid4()), action_type="lift_deploy_freeze",
        description=f"Lift the deployment freeze on {SERVICE}?", reasoning="r", risk_level="high",
        params={"service": SERVICE, "freeze_id": "f2"},
    )
    await approval_workflow.resolve(second.id, ApprovalDecision(approved=False, decided_by="priya"))

    assert await _rows(client, "action=lift_deploy_freeze") == [
        ("priya", "Rejected a request to lift a freeze", "denied", "Rejected by priya"),
        ("priya", "Approved a request to lift a freeze", "executed", None),
        ("Error Budget agent", "Tried to lift a freeze", "failed", ENDED),
        ("Error Budget agent", "Asked to lift a freeze", "pending", "Waiting for approval"),
    ]
    # The person decided: their rows are theirs, found under the agent they answered, and still
    # say who approved. The activity counts read them as before: no group of the person's.
    decided = (await client.get(f"/api/audit?action=lift_deploy_freeze&agent={AGENT}&actor=person")).json()["data"]
    assert [(e["status"], e["actor_kind"], e["actor"]) for e in decided] == [
        ("rejected", "person", "priya"), ("approved", "person", "priya"),
    ]
    assert decided[1]["approved_by"] == "priya"
    summary = (await client.get("/api/audit/summary")).json()["data"]
    [lifts] = [g for g in summary if g["action_types"] == ["lift_deploy_freeze"]]
    assert (lifts["actor"], lifts["action_label"], lifts["count"], lifts["outcomes"]["failed"], lifts["approvals"]["asked"]) == (
        AGENT, "Lifted a freeze", 1, 1, 2,
    )
    assert not [g for g in summary if g["actor_kind"] == "person"]


async def test_an_approved_lift_that_lifted_reads_done_twice(client: AsyncClient, agent):
    slo, ask_id = await _ask_to_lift(agent)
    await _left(slo, 0.8, SliSet.SERVED)  # what it counts is back as it was: nothing stands against the person

    await approval_workflow.resolve(ask_id, ApprovalDecision(approved=True, decided_by="priya"))

    # The approver's name is on the approval's row, as who acted, and on the lift's.
    assert (await _rows(client, "action=lift_deploy_freeze"))[:2] == [
        ("priya", "Approved a request to lift a freeze", "executed", None),
        ("Error Budget agent", "Lifted a freeze", "executed", None),
    ]
    # The agent's own newest row is the lift, not the person's approval.
    [newest] = (await client.get(f"/api/audit?agent={AGENT}&actor=agent&limit=1")).json()["data"]
    assert (newest["action_label"], newest["service"], newest["approved_by"]) == ("Lifted a freeze", SERVICE, "priya")


async def test_a_lift_or_freeze_asked_for_through_the_tool_that_did_nothing_reads_tried(client: AsyncClient, agent):
    """priya asks through the Error Budget agent's tools; by the time sam approves, the freeze she asked to lift
    has ended, or one is on already. The run did nothing: "Tried to …", its own sentence saying why (the lift's,
    as the agent's own ask that lifted nothing says it), and the request reads as run and failed."""
    asking = ToolCallContext(tenant_id=get_tenant_id(), person="priya")
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT)
    await _tool_lift_deploy_freeze(DeployFreezeInput(service=SERVICE, reason="the release is out"), asking)
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    [lift] = await storage.list_approvals(status="pending")
    await approval_workflow.resolve(lift.id, ApprovalDecision(approved=True, decided_by="sam"))

    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="u-ops")
    await _tool_enforce_deploy_freeze(DeployFreezeInput(service=SERVICE, reason="budget gone"), asking)
    [freeze] = await storage.list_approvals(status="pending")
    await approval_workflow.resolve(freeze.id, ApprovalDecision(approved=True, decided_by="sam"))

    ended = agent_module.LIFT_ASK_FREEZE_ENDED.format(service=SERVICE)
    assert await _rows(client, "action=lift_deploy_freeze") == [
        ("sam", "Approved a request to lift a freeze", "executed", None),
        ("Error Budget agent", "Tried to lift a freeze", "failed", ended),
    ]
    assert await _rows(client, "action=enforce_deployment_freeze") == [
        ("sam", "Approved a request to record a freeze", "executed", None),
        ("Error Budget agent", "Tried to record a freeze", "failed", f"{SERVICE} was already frozen"),
    ]
    decided = [await storage.get_approval(lift.id), await storage.get_approval(freeze.id)]
    assert [(a.execution_status, a.execution_result) for a in decided] == [
        ("failed", ended), ("failed", f"{SERVICE} was already frozen"),
    ]


async def test_the_agents_own_freeze_approved_once_a_person_froze_reads_tried(client: AsyncClient, agent):
    """The agent asked on its budget; a person froze the service by hand before sam approved."""
    request = await approval_workflow.create_request(
        agent_id=AGENT, action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description=f"Record a deployment freeze on {SERVICE}?", reasoning="r", risk_level="high",
        params={"service": SERVICE, "budget_remaining": 0.05, "burn_rate": 5.0},
    )
    await storage.start_deploy_freeze(SERVICE, reason="Manual freeze", started_by="u-ops")

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert await _rows(client, "action=enforce_deployment_freeze") == [
        ("sam", "Approved a request to record a freeze", "executed", None),
        ("Error Budget agent", "Tried to record a freeze", "failed", f"{SERVICE} was already frozen"),
    ]
    assert (await storage.get_active_deploy_freeze(SERVICE)).started_by == "u-ops"


async def test_an_override_approved_once_the_freeze_ended_reads_tried(client: AsyncClient, agent, monkeypatch):
    """A person asks to override the freeze on checkout; it's lifted by hand before sam approves. Nothing
    is lifted, the row says so, as the agent's own ask that lifted nothing does, and nobody is told a freeze
    was lifted."""
    from agenttel_server.agents.error_budget import handlers

    await storage.start_deploy_freeze(SERVICE, reason="r", started_by=AGENT)
    await agent.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="override_deployment_freeze",
        description=f"Override freeze for {SERVICE}", params={"service": SERVICE}, tenant_id=get_tenant_id(),
    ))
    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    [request] = await storage.list_approvals(status="pending")
    told: list[str] = []

    async def send(**kwargs):
        told.append(kwargs["subject"])

    monkeypatch.setattr(handlers.notification_service, "send", send)  # from the approval on

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    ended = agent_module.LIFT_ASK_FREEZE_ENDED.format(service=SERVICE)
    assert await _rows(client, "action=lift_deployment_freeze") == [
        ("Error Budget agent", "Tried to lift a freeze", "failed", ended),
    ]
    assert (await _rows(client, "action=override_deployment_freeze"))[0] == (
        "sam", "Approved a request to override a freeze", "executed", None,
    )
    decided = await storage.get_approval(request.id)
    assert (decided.execution_status, decided.execution_result) == ("failed", ended)
    assert told == []


async def test_a_run_that_errored_reads_tried(client: AsyncClient, agent, monkeypatch):
    async def unreachable(*_a, **_k):
        raise RuntimeError("deploy API unreachable")

    monkeypatch.setattr(agent_module, "execute_lift_freeze", unreachable)
    request = await approval_workflow.create_request(
        agent_id=AGENT, action_id=str(uuid.uuid4()), action_type="lift_deployment_freeze",
        description=f"Lift the deployment freeze on {SERVICE}", reasoning="r", params={"service": SERVICE},
    )
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="priya"))

    assert await _rows(client, "action=lift_deployment_freeze") == [
        ("priya", "Approved a request to lift a freeze", "executed", None),
        ("Error Budget agent", "Tried to lift a freeze", "failed", ACTION_FAILED_MESSAGE),
    ]


async def test_an_approval_whose_run_wrote_no_row_says_how_the_run_failed(client: AsyncClient):
    """No executor: the person's row is the only record of the run, and gives the run's failure.
    The activity counts read it as the agent's run, as before."""
    request = await approval_workflow.create_request(
        agent_id="stopped-agent", action_id=str(uuid.uuid4()), action_type="create_slo",
        description="Create an SLO for checkout", reasoning="r", params={"service": SERVICE},
    )
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="priya"))

    assert await _rows(client, "action=create_slo") == [
        ("priya", "Approved a request to create an SLO", "failed", "stopped-agent isn't running, so the action wasn't carried out"),
    ]
    [group] = (await client.get("/api/audit/summary")).json()["data"]
    assert (group["actor_kind"], group["actor"], group["action_label"], group["outcomes"]["failed"]) == (
        "agent", "stopped-agent", "Created an SLO", 1,
    )


# A target change with what it needs to run (an approved one without it isn't run)
_TARGET_CHANGE = {"service": SERVICE, "slo_id": "slo-1", "new_target": 0.99}


async def test_an_approval_whose_run_ran_without_a_row_reads_done(client: AsyncClient):
    """An executor that carried it out and wrote nothing: the person's row stands for the run, and
    reads Done; who acted already names them."""
    async def quietly(action: AgentAction) -> AgentAction:
        action.status, action.result = "executed", "done"
        return action

    register_executor("quiet-agent", quietly)
    try:
        request = await approval_workflow.create_request(
            agent_id="quiet-agent", action_id=str(uuid.uuid4()), action_type="adjust_slo_target",
            description="Change the target", reasoning="r", params=_TARGET_CHANGE,
        )
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="priya"))
    finally:
        unregister_executor("quiet-agent")

    assert await _rows(client, "action=adjust_slo_target") == [
        ("priya", "Approved a request to change an SLO target", "executed", None),
    ]
    [decided] = (await client.get("/api/audit?action=adjust_slo_target")).json()["data"]
    assert (decided["approved_by"], decided["output_data"]["run_logged"]) == ("priya", False)
    [group] = (await client.get("/api/audit/summary")).json()["data"]
    assert (group["actor_kind"], group["actor"], group["action_label"], group["outcomes"]["executed"]) == (
        "agent", "quiet-agent", "Changed an SLO target", 1,
    )


async def test_an_approval_whose_run_raised_without_a_row_gives_the_runs_failure(client: AsyncClient):
    async def raises(action: AgentAction) -> AgentAction:
        raise RuntimeError("deploy API unreachable")

    register_executor("quiet-agent", raises)
    try:
        request = await approval_workflow.create_request(
            agent_id="quiet-agent", action_id=str(uuid.uuid4()), action_type="adjust_slo_target",
            description="Change the target", reasoning="r", params=_TARGET_CHANGE,
        )
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="priya"))
    finally:
        unregister_executor("quiet-agent")

    assert await _rows(client, "action=adjust_slo_target") == [
        ("priya", "Approved a request to change an SLO target", "failed", ACTION_FAILED_MESSAGE),
    ]


async def test_a_row_policy_refused_reads_tried(client: AsyncClient, agent, monkeypatch):
    """The Error Budget agent's lift, refused by an override; a type on the deny list, by the SLO agent."""
    from agenttel_server.agents.slo.agent import SloAgent

    monkeypatch.setitem(policy_engine._overrides, "lift_deploy_freeze", PolicyDecision.DENY)
    await agent.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="lift_deploy_freeze",
        description=f"Lift the deployment freeze on {SERVICE}?", params={"service": SERVICE}, tenant_id=get_tenant_id(),
    ))
    slo_agent, before = SloAgent(), agent_registry.get("slo-agent")
    agent_registry.register(slo_agent)
    try:
        await slo_agent.act(AgentAction(
            id=str(uuid.uuid4()), agent_id=slo_agent.id, action_type="delete_service",
            description=f"Delete {SERVICE}", params={"service": SERVICE}, tenant_id=get_tenant_id(),
        ))
        rows = await _rows(client, "outcome=denied")
    finally:
        agent_registry.unregister(slo_agent.id)
        if before is not None:
            agent_registry.register(before)

    assert rows == [
        ("SLO agent", "Tried to: delete service", "denied", "Denied by policy"),
        ("Error Budget agent", "Tried to lift a freeze", "denied", "Denied by policy"),
    ]
    # The summary keeps one label per action
    summary = (await client.get("/api/audit/summary")).json()["data"]
    assert {(g["action_label"], g["outcomes"]["denied"]) for g in summary} == {("Lifted a freeze", 1), ("Delete service", 1)}


async def _stored_before(**row) -> str:
    """A decision row as approval.resolve stored it before it was the person's own: under the agent,
    with the facts audit_facts gave it then (actor_kind None: from before the facts were stored)."""
    entry_id = str(uuid.uuid4())
    facts = {k: row.pop(k, None) for k in ("actor_kind", "actor", "outcome", "outcome_detail", "approved_by")}
    await storage.db.execute(
        """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, description, input_data, output_data,
               status, timestamp, actor_kind, actor, service, outcome, outcome_detail, approved_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (entry_id, get_tenant_id(), row["agent_id"], row["action_type"], row["description"],
         json.dumps({"service": SERVICE}), json.dumps(row["output_data"]), row["status"],
         datetime.now(timezone.utc).isoformat(), facts["actor_kind"], facts["actor"],
         SERVICE if facts["actor_kind"] else None, facts["outcome"], facts["outcome_detail"], facts["approved_by"]),
    )
    return entry_id


async def test_an_approval_stored_as_the_agents_names_its_approver(client: AsyncClient, agent, _pg_storage):
    """Rows as they were stored before this change, read now: who acted is the approver, at read time, and
    the actor filter finds them so; the row and its outcome stay as stored."""
    await audit_logger.log_action(
        AGENT, "lift_deploy_freeze", f"Lifted the deployment freeze on {SERVICE}: approved by priya.",
        input_data={"service": SERVICE}, approved_by="priya",
    )
    stored_lift = await _stored_before(
        agent_id=AGENT, action_type="lift_deploy_freeze", description=f"Approved by priya: Lift the deployment freeze on {SERVICE}?",
        output_data={"approval_id": "a1", "comment": "", "run_logged": True, "execution_status": "executed", "execution_result": "lifted"},
        status="approved", actor_kind="agent", actor=AGENT, outcome="executed", outcome_detail="Approved by priya", approved_by="priya",
    )
    await _stored_before(
        agent_id=AGENT, action_type="lift_deploy_freeze", description=f"Rejected by priya: Lift the deployment freeze on {SERVICE}?",
        output_data={"approval_id": "a2", "comment": "", "execution_status": None, "execution_result": None},
        status="rejected", actor_kind="agent", actor=AGENT, outcome="denied", outcome_detail="Rejected by priya",
    )
    await _stored_before(
        agent_id="stopped-agent", action_type="create_slo", description="Approved by sam: Create an SLO for checkout",
        output_data={"approval_id": "a3", "comment": "", "run_logged": False, "execution_status": "failed",
                     "execution_result": "stopped-agent isn't running, so the action wasn't carried out"},
        status="approved", actor_kind="agent", actor="stopped-agent", outcome="failed",
        outcome_detail="stopped-agent isn't running, so the action wasn't carried out", approved_by="sam",
    )
    # From before the facts were stored at all: read from its description
    await _stored_before(
        agent_id=AGENT, action_type="enforce_deployment_freeze", description=f"Approved by kim: Freeze {SERVICE}",
        output_data={"approval_id": "a4", "comment": "", "execution_status": "executed", "execution_result": "frozen"},
        status="approved",
    )

    entries = (await client.get("/api/audit")).json()["data"]
    assert [(e["actor_kind"], e["actor"], e["actor_label"], e["action_label"], e["outcome_detail"]) for e in entries] == [
        ("person", "kim", "kim", "Approved a request to record a freeze", None),  # no stored outcome: read as now
        ("person", "sam", "sam", "Approved a request to create an SLO", "stopped-agent isn't running, so the action wasn't carried out"),
        ("agent", AGENT, "Error Budget agent", "Rejected a request to lift a freeze", "Rejected by priya"),
        ("person", "priya", "priya", "Approved a request to lift a freeze", "Approved by priya"),
        ("agent", AGENT, "Error Budget agent", "Lifted a freeze", None),
    ]
    # The filters read the stored facts, which the start-up bootstrap fills for a row from before them
    await _pg_storage.backfill_audit_facts()
    people = (await client.get("/api/audit?actor=person")).json()
    assert ([e["actor"] for e in people["data"]], people["meta"]["total"]) == (["kim", "sam", "priya"], 3)
    # So an agent's card on Home (its newest row as who acted) never shows an approval stored as its own;
    # a rejection stored then stays the agent's
    agents = (await client.get(f"/api/audit?agent={AGENT}&actor=agent")).json()
    assert ([e["action_label"] for e in agents["data"]], agents["meta"]["total"]) == (
        ["Rejected a request to lift a freeze", "Lifted a freeze"], 2,
    )
    async with storage.db.execute("SELECT actor_kind, actor FROM audit_entries WHERE id = ?", (stored_lift,)) as cur:
        assert tuple(await cur.fetchone()) == ("agent", AGENT)
    # The counts read them as before: the stand-in as its agent's run, no group of a person's
    summary = (await client.get("/api/audit/summary")).json()["data"]
    assert {(g["actor_kind"], g["actor"], g["action_label"]) for g in summary} == {
        ("agent", AGENT, "Lifted a freeze"), ("agent", "stopped-agent", "Created an SLO"),
    }


async def test_waiting_on_a_person_reads_asked_for_every_type(client: AsyncClient, agent):
    """Not only the types that had it: the Error Budget agent's ask to override a freeze too."""
    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="u-ops")  # an override asks only while one is on
    await agent.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="override_deployment_freeze",
        description=f"Override the freeze on {SERVICE}", params={"service": SERVICE}, tenant_id=get_tenant_id(),
    ))

    assert await _rows(client, "action=override_deployment_freeze") == [
        ("Error Budget agent", "Asked to override a freeze", "pending", "Waiting for approval"),
    ]


async def test_only_recorded_still_reads_would_have(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    recording = _agent("record-only")
    await recording.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="lift_deploy_freeze",
        description=f"Lift the deployment freeze on {SERVICE}?", params={"service": SERVICE}, tenant_id=get_tenant_id(),
    ))

    assert [row[1:3] for row in await _rows(client, "action=lift_deploy_freeze")] == [
        ("Would have lifted a freeze", "skipped"),
    ]


async def test_an_action_nobody_labelled_reads_its_own_words(client: AsyncClient):
    for status in ("executed", "failed", "pending_approval", "skipped"):
        await audit_logger.log_action("quiet-agent", "rotate_keys", f"Rotate checkout's keys ({status})", status=status)
    request = await approval_workflow.create_request(
        agent_id="stopped-agent", action_id=str(uuid.uuid4()), action_type="rotate_keys",
        description="Rotate checkout's keys", reasoning="r", params={"service": SERVICE},
    )
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="priya"))

    assert sorted(row[1] for row in await _rows(client, "action=rotate_keys")) == [
        "Asked to: rotate keys",
        "Rejected a request to: rotate keys",
        "Rotate keys",
        "Tried to: rotate keys",
        "Would have: rotate keys",
    ]


# Every label's failed form, as agreed.
TRIED = {
    "Proposed an SLO": "Tried to propose an SLO",
    "Skipped proposing an SLO": "Tried to skip proposing an SLO",
    "Closed a freeze request": "Tried to close a freeze request",
    "Created an SLO": "Tried to create an SLO",
    "Changed an SLO target": "Tried to change an SLO target",
    "Raised a burn-rate alert": "Tried to raise a burn-rate alert",
    "Cleared a burn-rate alert": "Tried to clear a burn-rate alert",
    "Warned that an SLO is at risk": "Tried to warn that an SLO is at risk",
    "Recommended a new SLO target": "Tried to recommend a new SLO target",
    "Wrote the SLO report": "Tried to write the SLO report",
    "Re-checked SLO proposals": "Tried to re-check SLO proposals",
    "Raised a budget warning": "Tried to raise a budget warning",
    "Recorded a freeze": "Tried to record a freeze",
    "Lifted a freeze": "Tried to lift a freeze",
    "Overrode a freeze": "Tried to override a freeze",
    "Recommended moving error budget": "Tried to recommend moving error budget",
    "Wrote the budget report": "Tried to write the budget report",
    "Raised an alert": "Tried to raise an alert",
    "Alerted on-call": "Tried to alert on-call",
    "Called an external tool": "Tried to call an external tool",
    "Closed a request to call an external tool": "Tried to close a request to call an external tool",
    "Removed an SLO": "Tried to remove an SLO",
    "Added a correction window": "Tried to add a correction window",
    "Removed a correction": "Tried to remove a correction",
    "Accepted an SLO proposal": "Tried to accept an SLO proposal",
    "Dismissed an SLO proposal": "Tried to dismiss an SLO proposal",
    "Snoozed an SLO proposal": "Tried to snooze an SLO proposal",
    "Brought back an SLO proposal": "Tried to bring back an SLO proposal",
    "Changed an agent's settings": "Tried to change an agent's settings",
    "Added a notification channel": "Tried to add a notification channel",
    "Changed a notification channel": "Tried to change a notification channel",
    "Removed a notification channel": "Tried to remove a notification channel",
    "Tested a notification channel": "Tried to test a notification channel",
    "Warned about too many operations": "Tried to warn about too many operations",
    "Closed a request to lift a freeze": "Tried to close a request to lift a freeze",
    "Measured an incident's budget impact": "Tried to measure an incident's budget impact",
    "Marked an approved action's outcome unknown": "Tried to mark an approved action's outcome unknown",
}


def _row(action_type: str, status: str, outcome: str, output_data: dict | None = None) -> AuditEntry:
    return AuditEntry(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_type=action_type, description="d", status=status,
        outcome=outcome, output_data=output_data or {}, timestamp=datetime.now(timezone.utc),
    )


def test_a_latency_wait_reads_as_a_wait_done_or_only_recorded():
    """A skipped latency proposal with the SLO agent's hourly_readings marker waits for hours with
    requests: done, or only recorded under record-only (a wait isn't gated by policy), it reads
    "Waiting to propose a latency SLO". Failed, it reads as the skip's, and so does a skip without
    the marker, done or only recorded."""
    def wait(status: str, outcome: str) -> AuditEntry:
        return _row("skip_slo_proposal", status, outcome).model_copy(update={"input_data": {"hourly_readings": 0}})

    assert entry_label(wait("executed", "executed")) == "Waiting to propose a latency SLO"
    assert entry_label(wait(RECORDED_ONLY_STATUS, "skipped")) == "Waiting to propose a latency SLO"
    assert entry_label(_row("skip_slo_proposal", "executed", "executed")) == "Skipped proposing an SLO"
    assert entry_label(_row("skip_slo_proposal", RECORDED_ONLY_STATUS, "skipped")) == "Would have skipped proposing an SLO"
    assert entry_label(wait("failed", "failed")) == "Tried to skip proposing an SLO"


@pytest.mark.parametrize(("latency_wait", "outcome", "label"), [
    (True, "executed", "Waiting to propose a latency SLO"),
    (True, "skipped", "Waiting to propose a latency SLO"),  # only recorded: a wait isn't gated by policy
    (False, "executed", "Skipped proposing an SLO"),
    (False, "skipped", "Would have skipped proposing an SLO"),
])
def test_the_summarys_label_for_a_wait_is_the_same_done_or_only_recorded(latency_wait, outcome, label):
    """GET /api/audit/summary's label for a group of skipped latency proposals (action_label_for)."""
    assert action_label_for("skip_slo_proposal", outcome, latency_wait=latency_wait) == label


@pytest.mark.parametrize("action_type", sorted(ACTION_LABELS))
def test_every_label_reads_each_outcome(action_type: str):
    done, plain = ACTION_LABELS[action_type], PLAIN_FORMS[action_type]
    decided = {"approval_id": "a1", "run_logged": True}
    assert entry_label(_row(action_type, "executed", "executed")) == done
    assert entry_label(_row(action_type, "failed", "failed")) == TRIED[done]
    assert entry_label(_row(action_type, "denied", "denied")) == TRIED[done]
    assert entry_label(_row(action_type, "pending_approval", "pending")) == f"Asked to {plain}"
    assert entry_label(_row(action_type, "approved", "executed", decided)) == f"Approved a request to {plain}"
    assert entry_label(_row(action_type, "rejected", "denied", {"approval_id": "a1"})) == f"Rejected a request to {plain}"
    assert entry_label(_row(action_type, "skipped", "skipped")).startswith("Would have ")
