"""GET /api/audit/summary: what the agents and people did in a range, counted.

    one group per actor and action label ──▶ count = executed + failed + denied
                                              approvals: requests created in the range, by status now
    asking ──▶ counted from the approvals table only, so the agent loop (a pending row) and
               the action gate (no row) count the same
    decision rows ──▶ not counted, unless the approved action's run wrote no row of its own
                      (run_logged false, or the old "isn't running" sentence)
"""

from __future__ import annotations

import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest, ApprovalStatus
from agenttel_server.models.audit import AuditActivityCount, AuditEntry
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType
from agenttel_server.platform import actions, approval
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.audit_summary import summarize_activity
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.policy import PolicyDecision, policy_engine
from agenttel_server.platform.storage.repositories.audit import AuditRepository
from tests.test_report import BAD_RANGES

FREEZE = "enforce_deploy_freeze"


def _now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def agents(monkeypatch):
    """The SLO agent (running) and the Error Budget agent (stopped), registered in that order."""
    slo, budget = SloAgent(), ErrorBudgetAgent()
    slo.status = AgentStatus.RUNNING
    monkeypatch.setattr(agent_registry, "_agents", {slo.id: slo, budget.id: budget})
    return SimpleNamespace(slo=slo, budget=budget)


async def _summary(client: AsyncClient, **params) -> dict:
    response = await client.get("/api/audit/summary", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _groups(body: dict) -> list[tuple]:
    return [(g["actor"], g["action_label"], g["count"]) for g in body["data"]]


def _group(body: dict, actor: str, label: str) -> dict:
    return next(g for g in body["data"] if g["actor"] == actor and g["action_label"] == label)


async def _log(agent_id: str, action_type: str, status: str = "executed", *, service: str | None = None,
               operation: str | None = None, person: str | None = None) -> None:
    params = {k: v for k, v in (("service", service), ("operation", operation)) if v}
    await audit_logger.log_action(agent_id, action_type, f"{action_type} test", input_data=params,
                                  status=status, person=person)


# --- 17. groups, routine, order ------------------------------------------------------------------


async def test_actions_group_by_actor_and_label_in_page_order(client: AsyncClient, agents):
    for _ in range(2):
        await _log("slo-agent", "propose_slo", service="checkout", operation="POST /cart")
    await _log("slo-agent", "propose_slo", service="api", operation="GET /items")
    await _log("slo-agent", "propose_slo", "denied", service="api", operation="GET /x")
    await _log("slo-agent", "propose_slo", "pending_approval", service="api", operation="GET /y")  # not counted
    await _log("slo-agent", "burn_rate_alert", "failed", service="search", operation="GET /q")
    for _ in range(2):
        await _log("slo-agent", "generate_slo_report")  # routine
    for _ in range(2):
        await _log("error-budget-agent", "budget_warning", service="search")
    await _log("custom-checks", "custom_alert")  # an agent not registered here
    await _log("platform-telemetry", "cardinality_warning")
    await _log("user", "accept_slo_proposal", person="sam")
    await storage.save_audit_entry(AuditEntry(  # before the range
        id=str(ULID()), agent_id="slo-agent", action_type="propose_slo", description="old", status="executed",
        timestamp=_now() - timedelta(days=10),
    ))

    body = await _summary(client)

    assert _groups(body) == [
        ("slo-agent", "Proposed an SLO", 4),
        ("slo-agent", "Raised a burn-rate alert", 1),
        ("error-budget-agent", "Raised a budget warning", 2),
        ("custom-checks", "Raised an alert", 1),
        ("platform-telemetry", "Warned about too many operations", 1),
        ("sam", "Accepted an SLO proposal", 1),
    ]
    proposed = _group(body, "slo-agent", "Proposed an SLO")
    assert proposed["outcomes"] == {"executed": 3, "failed": 0, "denied": 1, "skipped": 0}
    assert proposed["approvals"] == {"asked": 0, "approved": 0, "rejected": 0, "waiting_now": 0, "closed": 0}
    assert proposed["subjects"] == [
        {"service": "checkout", "operation": "POST /cart"}, {"service": "api", "operation": "GET /items"},
        {"service": "api", "operation": "GET /x"},
    ]
    assert (proposed["subjects_total"], proposed["action_types"], proposed["routine"]) == (3, ["propose_slo"], False)
    assert _group(body, "slo-agent", "Raised a burn-rate alert")["outcomes"] == {"executed": 0, "failed": 1, "denied": 0, "skipped": 0}
    labels = {g["actor"]: g["actor_label"] for g in body["data"]}
    assert labels == {"slo-agent": "SLO agent", "error-budget-agent": "Error Budget agent",
                      "custom-checks": "Custom checks agent", "platform-telemetry": "AgentTel", "sam": "sam"}
    assert body["meta"]["routine_left_out"] == 2

    everything = await _summary(client, include_routine="true")
    assert _groups(everything)[:3] == [
        ("slo-agent", "Proposed an SLO", 4), ("slo-agent", "Wrote the SLO report", 2),
        ("slo-agent", "Raised a burn-rate alert", 1),
    ]
    assert _group(everything, "slo-agent", "Wrote the SLO report")["routine"] is True
    assert everything["meta"]["routine_left_out"] == 0


async def test_only_the_top_five_subjects_are_listed(client: AsyncClient, agents):
    for k in range(7):
        for _ in range(k + 1):
            await _log("slo-agent", "burn_rate_alert", service=f"svc-{k}")

    [group] = (await _summary(client))["data"]

    assert [s["service"] for s in group["subjects"]] == ["svc-6", "svc-5", "svc-4", "svc-3", "svc-2"]
    assert (group["subjects_total"], group["count"]) == (7, 28)


# --- 18-19. asking, approving, and the run ---------------------------------------------------------


class _QuietAgent(BaseAgent):
    """An executor with BaseAgent.execute: the gate's handler when one is registered, else a
    failure it doesn't log (audits_own_actions is False)."""

    def __init__(self) -> None:
        super().__init__(agent_id="slo-agent", name="Quiet", description="test", runtime=MagicMock())

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action


async def _freeze_handler(params: dict, context: ToolCallContext, service: str) -> dict:
    return {"success": True, "message": f"Recorded a freeze on {service}"}


async def _ask(path: str) -> ApprovalRequest:
    """Ask for a freeze on search the agent loop's way (SloAgent.act: a request and a pending
    row) or the gate's (execute_or_propose: a request only)."""
    if path == "loop":
        action = AgentAction(id=str(uuid.uuid4()), agent_id="slo-agent", action_type=FREEZE,
                             description="Freeze search", params={"service": "search"}, tenant_id=get_tenant_id())
        assert (await SloAgent().act(action)).status == "pending_approval"
    else:
        out = await actions.execute_or_propose(
            FREEZE, "slo-agent", {}, "Freeze search", "high",
            ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent"), service="search",
        )
        assert out["executed"] is False
    [request] = await storage.list_approvals(status="pending")
    return request


@pytest.fixture
def asking(monkeypatch):
    """Both paths ask for approval; no executor or handler until a test adds one."""
    monkeypatch.setattr(policy_engine, "evaluate", lambda *a, **k: PolicyDecision.REQUIRE_APPROVAL)
    monkeypatch.setattr(policy_engine, "evaluate_full", lambda *a, **k: SimpleNamespace(decision="require-approval"))
    monkeypatch.setattr(approval, "_EXECUTORS", {})
    monkeypatch.setattr(actions, "_HANDLERS", {})
    monkeypatch.setattr(agent_registry, "_agents", {})


_NONE = {"executed": 0, "failed": 0, "denied": 0, "skipped": 0}
_SEARCH = [{"service": "search", "operation": None}]


@pytest.mark.parametrize("path", ["loop", "gate"])
@pytest.mark.parametrize(("case", "count", "outcomes", "approvals", "subjects"), [
    ("waiting", 0, _NONE, {"asked": 1, "approved": 0, "rejected": 0, "waiting_now": 1, "closed": 0}, []),
    ("approved", 1, {**_NONE, "executed": 1}, {"asked": 1, "approved": 1, "rejected": 0, "waiting_now": 0, "closed": 0}, _SEARCH),
    ("no_executor", 1, {**_NONE, "failed": 1}, {"asked": 1, "approved": 1, "rejected": 0, "waiting_now": 0, "closed": 0}, _SEARCH),
    ("silent_failure", 1, {**_NONE, "failed": 1}, {"asked": 1, "approved": 1, "rejected": 0, "waiting_now": 0, "closed": 0},
     _SEARCH),
    ("rejected", 0, _NONE, {"asked": 1, "approved": 0, "rejected": 1, "waiting_now": 0, "closed": 0}, []),
])
async def test_both_approval_paths_count_the_same(
    client: AsyncClient, asking, path, case, count, outcomes, approvals, subjects,
):
    if case in ("approved", "silent_failure"):
        approval.register_executor("slo-agent", _QuietAgent().execute)
    if case == "approved":
        actions.register_action_handler(FREEZE, _freeze_handler)
    request = await _ask(path)
    if case != "waiting":
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=case != "rejected", decided_by="rohit"))

    [group] = (await _summary(client))["data"]

    assert group == {
        "actor_kind": "agent", "actor": "slo-agent", "actor_label": "Slo agent", "action_label": "Recorded a freeze",
        "action_types": [FREEZE], "latency_wait": False, "availability_wait": False, "routine": False, "count": count, "outcomes": outcomes, "approvals": approvals,
        "subjects": subjects, "subjects_total": len(subjects),
    }


async def _logs_and_succeeds(action: AgentAction) -> AgentAction:
    await audit_logger.log_action(action.agent_id, action.action_type, "ran", input_data=action.params)
    action.status = "executed"
    return action


async def _succeeds_silently(action: AgentAction) -> AgentAction:
    action.status = "executed"
    return action


async def _fails_silently(action: AgentAction) -> AgentAction:
    action.status = "failed"
    return action


async def _raises(action: AgentAction) -> AgentAction:
    raise RuntimeError("deploy API unreachable")


@pytest.mark.parametrize(("executor", "outcomes"), [
    (None, {**_NONE, "failed": 1}),  # the decision row, by its execution_status
    (_raises, {**_NONE, "failed": 1}),
    (_fails_silently, {**_NONE, "failed": 1}),
    (_succeeds_silently, {**_NONE, "executed": 1}),
    (_logs_and_succeeds, {**_NONE, "executed": 1}),  # its own row only: counted once
])
async def test_a_decision_row_stands_in_only_for_a_run_that_wrote_nothing(
    client: AsyncClient, asking, executor, outcomes,
):
    if executor is not None:
        approval.register_executor("slo-agent", executor)
    request = await _ask("gate")
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="rohit"))

    [group] = (await _summary(client))["data"]

    assert (group["count"], group["outcomes"]) == (1, outcomes)


async def test_old_decision_rows_count_only_for_an_agent_that_wasnt_running(client: AsyncClient, asking):
    not_running = "slo-agent isn't running, so the action wasn't carried out"
    for result, status in ((not_running, "failed"), ("Freeze recorded", "executed")):
        await storage.save_audit_entry(AuditEntry(
            id=str(ULID()), agent_id="slo-agent", action_type=FREEZE, description="Approved by rohit: Freeze",
            input_data={"service": "search"}, status="approved",
            output_data={"approval_id": str(ULID()), "execution_status": status, "execution_result": result},
        ))

    [group] = (await _summary(client))["data"]

    assert (group["count"], group["outcomes"]) == (1, {**_NONE, "failed": 1})


# --- 20-22. people, synonyms, rows without facts ----------------------------------------------------


async def test_people_are_grouped_too_and_unnamed_ones_read_as_someone(client: AsyncClient, agents):
    for _ in range(2):
        await _log("user", "accept_slo_proposal", person="rohit", service="checkout", operation="POST /checkout")
    await _log("user", "slo_target_edited", person="rohit", service="checkout")
    await _log("user", "dismiss_slo_proposal")  # recorded before the API named the person

    body = await _summary(client)

    assert [(g["actor_kind"], g["actor_label"], g["action_label"], g["count"]) for g in body["data"]] == [
        ("person", "rohit", "Accepted an SLO proposal", 2),
        ("person", "rohit", "Changed an SLO target", 1),
        ("person", "Someone", "Dismissed an SLO proposal", 1),
    ]


async def test_synonym_types_merge_under_one_label(client: AsyncClient, agents):
    await _log("error-budget-agent", "enforce_deployment_freeze", service="search")
    for _ in range(2):
        await _log("error-budget-agent", "enforce_deploy_freeze", service="checkout")

    [group] = (await _summary(client))["data"]

    assert (group["action_label"], group["count"]) == ("Recorded a freeze", 3)
    assert group["action_types"] == ["enforce_deploy_freeze", "enforce_deployment_freeze"]
    assert group["subjects"] == [{"service": "checkout", "operation": None}, {"service": "search", "operation": None}]


async def _row_without_facts(agent_id: str, action_type: str, status: str, *, input_data: dict | None = None,
                             output_data: dict | None = None, description: str = "old row",
                             ago: timedelta = timedelta(), at: datetime | None = None) -> None:
    """A row written before the fact columns existed, not yet filled by the backfill, ``ago`` before now
    (or ``at``)."""
    await storage.db.execute(
        """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, description,
               input_data, output_data, status, timestamp)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(ULID()), get_tenant_id(), agent_id, action_type, description, json.dumps(input_data or {}),
         json.dumps(output_data or {}), status, (at or _now() - ago).isoformat()),
    )


async def test_rows_still_missing_their_facts_are_counted(client: AsyncClient, agents):
    await _row_without_facts("slo-agent", "burn_rate_alert", "executed", input_data={"service_name": "search"})
    await _row_without_facts("slo-agent", "burn_rate_alert", "failed", input_data={"service_name": "search"})
    await _row_without_facts("slo-agent", "burn_rate_alert", "pending_approval")  # asking: not counted
    await _row_without_facts("slo-agent", "burn_rate_alert", "approved",  # a decision: not counted
                             output_data={"approval_id": "a1", "execution_status": "executed"})
    await _row_without_facts("user", "accept_slo_proposal", "executed")
    await _log("slo-agent", "burn_rate_alert", service="search")  # one with facts, in the same group

    body = await _summary(client)

    group = _group(body, "slo-agent", "Raised a burn-rate alert")
    assert (group["count"], group["outcomes"]) == (3, {"executed": 2, "failed": 1, "denied": 0, "skipped": 0})
    assert group["subjects"] == [{"service": "search", "operation": None}]
    assert _group(body, "user", "Accepted an SLO proposal")["actor_label"] == "Someone"


async def test_latency_waits_are_counted_apart_from_the_skips(client: AsyncClient, agents):
    """A latency proposal waiting for hours with requests is a skip_slo_proposal row with the SLO agent's
    hourly_readings marker: it groups under its own label, and says so (latency_wait), rows still missing
    their facts too. A wait isn't gated by policy, so one only recorded (record-only) is in the same group,
    counted as only recorded (outcomes.skipped). A real skip (stopped serving, can't be met) keeps "Skipped
    proposing an SLO", and one only recorded keeps its "Would have …" group."""
    async def skip(operation: str, status: str = "executed", **marker: object) -> None:
        await audit_logger.log_action("slo-agent", "skip_slo_proposal", f"No latency SLO proposed for {operation}",
                                      input_data={"service": "accounts", "operation": operation, **marker}, status=status)

    await skip("GET /me", hourly_readings=0)
    await skip("POST /login", hourly_readings=3)
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed",
                             input_data={"service": "accounts", "operation": "GET /me", "hourly_readings": 1})
    await skip("POST /pay")  # stopped serving, or a target that can't be met
    await skip("GET /x", status="skipped", hourly_readings=2)
    await skip("POST /refund", status="skipped")

    body = await _summary(client)

    assert sorted((g["action_label"], g["count"], g["outcomes"]["skipped"], g["latency_wait"]) for g in body["data"]) == [
        ("Skipped proposing an SLO", 1, 0, False),
        ("Waiting to propose a latency SLO", 3, 1, True),
        ("Would have skipped proposing an SLO", 0, 1, False),
    ]
    waiting = _group(body, "slo-agent", "Waiting to propose a latency SLO")
    assert waiting["action_types"] == ["skip_slo_proposal"]
    assert (waiting["subjects"], waiting["subjects_total"]) == ([
        {"service": "accounts", "operation": "GET /me"}, {"service": "accounts", "operation": "GET /x"},
        {"service": "accounts", "operation": "POST /login"},
    ], 3)
    assert _group(body, "slo-agent", "Would have skipped proposing an SLO")["subjects"] == [
        {"service": "accounts", "operation": "POST /refund"},
    ]


async def test_an_operation_that_keeps_waiting_is_one_latency_slo(client: AsyncClient, agents):
    """The SLO agent says a wait again a week on while the operation still has too few hours with
    requests, so a range can hold several of its rows: the group counts the rows, and its subjects_total
    the operations, one latency SLO each, which the Report's wait sentence says."""
    wait = {"service": "admin", "operation": "GET /export", "slo_type": "latency", "hourly_readings": 1}
    await storage.save_audit_entry(AuditEntry(
        id=str(ULID()), agent_id="slo-agent", action_type="skip_slo_proposal", description="No latency SLO proposed",
        input_data=wait, status="executed", timestamp=_now() - timedelta(days=7),
    ))
    await audit_logger.log_action("slo-agent", "skip_slo_proposal", "No latency SLO proposed",
                                  input_data={**wait, "hourly_readings": 3})

    body = await _summary(client, **{"from": "now-30d"})

    waiting = _group(body, "slo-agent", "Waiting to propose a latency SLO")
    assert (waiting["count"], waiting["subjects_total"], waiting["latency_wait"]) == (2, 1, True)
    assert waiting["subjects"] == [{"service": "admin", "operation": "GET /export"}]


# The Report's wait line says its operations still wait ("until each has 5 hours with requests"), so the wait
# group counts an operation only while its last latency decision in the range is a wait. A latency proposal
# (propose_slo, input_data.slo_type "latency") or a skip that isn't a wait, of its latency SLO (slo_type
# "latency") or of an SLO of either type (slo_type null: it stopped serving with neither), ends the wait.

HOUR = timedelta(hours=1)


async def _decided(action_type: str, ago: timedelta = timedelta(), *, at: datetime | None = None,
                   operation: str = "GET /export", status: str = "executed", **input_data: object) -> None:
    """One of the SLO agent's decisions on an operation of admin, ``ago`` before now (or ``at``), as
    log_action writes it."""
    entry = audit_logger.entry("slo-agent", action_type, f"{action_type} test",
                               {"service": "admin", "operation": operation, **input_data}, status=status)
    await storage.save_audit_entry(entry.model_copy(update={"timestamp": at or _now() - ago}))


async def _wait(ago: timedelta, **kwargs: object) -> None:
    await _decided("skip_slo_proposal", ago, slo_type="latency", hourly_readings=1, **kwargs)


async def _still_waiting(client: AsyncClient, **params: str) -> tuple[int, int, list[str | None]] | None:
    """The wait group's count, subjects_total and subjects' operations; None when there is none."""
    group = next((g for g in (await _summary(client, **params))["data"] if g["latency_wait"]), None)
    return None if group is None else (group["count"], group["subjects_total"], [s["operation"] for s in group["subjects"]])


@pytest.mark.parametrize("facts", [True, False], ids=["with facts", "missing facts"])
@pytest.mark.parametrize(("action_type", "input_data", "ends"), [
    ("propose_slo", {"slo_type": "latency"}, True),
    ("propose_slo", {"slo_type": "availability"}, False),
    ("propose_slo", {}, False),  # the agent's default type: availability
    ("skip_slo_proposal", {"slo_type": "latency"}, True),  # the cap leaves nothing, or it stopped serving
    ("skip_slo_proposal", {"slo_type": None}, True),  # stopped serving with neither type: an SLO of any type
    ("skip_slo_proposal", {}, True),  # names no type: as null
    ("skip_slo_proposal", {"slo_type": "availability"}, False),
    ("skip_slo_proposal", {"slo_type": "latency", "hourly_readings": 4}, False),  # a wait
], ids=["latency proposal", "availability proposal", "untyped proposal", "latency skip", "null-typed skip",
        "untyped skip", "availability skip", "wait"])
async def test_how_a_row_says_it_ends_a_wait(client: AsyncClient, agents, facts, action_type, input_data, ends):
    """The rule on input_data, the same in the SQL for rows with facts and in Python for rows still
    missing them."""
    await _wait(2 * HOUR)
    if facts:
        await _decided(action_type, HOUR, **input_data)
    else:
        await _row_without_facts("slo-agent", action_type, "executed", ago=HOUR,
                                 input_data={"service": "admin", "operation": "GET /export", **input_data})

    expected = None if ends else (2 if input_data.get("hourly_readings") else 1, 1, ["GET /export"])
    assert await _still_waiting(client) == expected


@pytest.mark.parametrize("slo_type", ["latency", None], ids=["latency", "of an SLO"])
async def test_a_wait_then_a_real_skip_is_left_out(client: AsyncClient, agents, slo_type):
    """A target that can't be met (slo_type latency) or an operation that stopped serving with neither type
    (slo_type null): the skip ends the wait, so there's no wait group, and the skip counts as before."""
    await _wait(2 * HOUR)
    await _decided("skip_slo_proposal", HOUR, slo_type=slo_type)

    body = await _summary(client)

    assert [(g["action_label"], g["count"], g["latency_wait"]) for g in body["data"]] == [
        ("Skipped proposing an SLO", 1, False),
    ]


async def test_a_wait_then_a_latency_proposal_is_left_out(client: AsyncClient, agents):
    await _wait(2 * HOUR)
    await _decided("propose_slo", HOUR, slo_type="latency")

    assert _groups(await _summary(client)) == [("slo-agent", "Proposed an SLO", 1)]


@pytest.mark.parametrize("status", ["failed", "denied", "skipped"])
async def test_a_latency_proposal_ends_the_wait_however_it_ended(client: AsyncClient, agents, status):
    """Failed (its SLO was removed), refused by policy or only recorded (record-only): the agent no longer
    waits for hours with requests, it proposes."""
    await _wait(2 * HOUR)
    await _decided("propose_slo", HOUR, slo_type="latency", status=status)

    assert await _still_waiting(client) is None


async def test_under_record_only_a_wait_still_waits_and_a_would_have_latency_proposal_ends_it(
    client: AsyncClient, agents,
):
    """Under record-only the SLO agent only records what it decides (outcome skipped). A wait isn't gated by
    policy, so one only recorded counts in the wait group, as only recorded, never under "Would have skipped
    proposing an SLO". A latency proposal it would have made ends that wait as a proposal it made does."""
    await _wait(3 * HOUR, status="skipped")
    await _decided("propose_slo", 2 * HOUR, slo_type="latency", status="skipped")
    await _wait(HOUR, operation="GET /report", status="skipped")

    body = await _summary(client)

    assert sorted((g["action_label"], g["count"], g["outcomes"]["skipped"], g["latency_wait"]) for g in body["data"]) == [
        ("Waiting to propose a latency SLO", 0, 1, True),
        ("Would have proposed an SLO", 0, 1, False),
    ]
    assert await _still_waiting(client) == (0, 1, ["GET /report"])


async def test_a_wait_done_and_one_only_recorded_are_one_latency_slo(client: AsyncClient, agents):
    """An operation's wait said under one policy and again under record-only, a week on: one operation still
    waiting, one latency SLO, whatever the policy was."""
    await _wait(7 * 24 * HOUR)
    await _wait(HOUR, status="skipped")

    waiting = _group(await _summary(client, **{"from": "now-30d"}), "slo-agent", "Waiting to propose a latency SLO")

    assert (waiting["count"], waiting["outcomes"]["skipped"], waiting["subjects_total"]) == (1, 1, 1)


async def test_an_availability_decision_after_a_wait_doesnt_end_it(client: AsyncClient, agents):
    """Proposing availability, or skipping it alone (it stopped serving with only availability missing),
    says nothing of the latency SLO: it still waits. A propose_slo row naming no type is availability's."""
    await _wait(4 * HOUR)
    await _decided("propose_slo", 3 * HOUR, slo_type="availability")
    await _decided("propose_slo", 2 * HOUR)
    await _decided("skip_slo_proposal", HOUR, slo_type="availability")

    assert await _still_waiting(client) == (1, 1, ["GET /export"])


async def test_weekly_repeat_waits_still_waiting_are_counted_once(client: AsyncClient, agents):
    """The last decision counts: a wait said again a week on after a latency proposal (one a person
    dismissed, its hours since gone from the 14 days) waits again, as one operation."""
    await _wait(timedelta(days=14))
    await _decided("propose_slo", timedelta(days=10), slo_type="latency")
    await _wait(timedelta(days=7))
    await _wait(HOUR)

    assert await _still_waiting(client, **{"from": "now-30d"}) == (3, 1, ["GET /export"])


async def test_each_operation_waits_on_its_own_decisions(client: AsyncClient, agents):
    """A decision on another operation, of the same service or another, ends no wait."""
    for operation in ("GET /a", "GET /b"):
        await _wait(2 * HOUR, operation=operation)
    await _decided("propose_slo", HOUR, operation="GET /b", slo_type="latency")
    await _decided("propose_slo", HOUR, operation="GET /a", slo_type="latency", service="billing")

    assert await _still_waiting(client) == (1, 1, ["GET /a"])


async def test_still_waiting_at_the_end_of_the_range(client: AsyncClient, agents):
    """Only the range's decisions count: a latency proposal after its end doesn't end a wait in it, and
    one before its start doesn't stop a later wait in it counting."""
    await _decided("propose_slo", 6 * HOUR, operation="GET /a", slo_type="latency")
    for operation in ("GET /a", "GET /b"):
        await _wait(3 * HOUR, operation=operation)
    await _decided("propose_slo", HOUR, operation="GET /b", slo_type="latency")

    assert await _still_waiting(client, **{"from": "now-4h", "to": "now-2h"}) == (2, 2, ["GET /a", "GET /b"])
    assert await _still_waiting(client, **{"from": "now-4h"}) == (1, 1, ["GET /a"])


async def test_rows_still_missing_their_facts_end_a_wait_and_wait(client: AsyncClient, agents):
    """Before the start-up backfill reaches them: a skip without facts ends a wait with them, and a wait
    without facts is ended by a proposal with them."""
    await _wait(2 * HOUR, operation="GET /a")
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed",
                             input_data={"service": "admin", "operation": "GET /a", "slo_type": "latency"})
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed", ago=2 * HOUR,
                             input_data={"service": "admin", "operation": "GET /b", "slo_type": "latency",
                                         "hourly_readings": 2})
    await _decided("propose_slo", HOUR, operation="GET /b", slo_type="latency")
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed",
                             input_data={"service": "admin", "operation": "GET /c", "slo_type": "latency",
                                         "hourly_readings": 3})

    assert await _still_waiting(client) == (1, 1, ["GET /c"])


@pytest.mark.parametrize("end_first", [False, True], ids=["wait written first", "proposal written first"])
@pytest.mark.parametrize(("wait_facts", "end_facts"), [(True, True), (False, False), (True, False), (False, True)],
                         ids=["both with facts", "both missing facts", "only the wait with facts",
                              "only the proposal with facts"])
async def test_a_wait_and_a_latency_proposal_at_the_same_time_the_proposal_is_last(
    client: AsyncClient, agents, end_first, wait_facts, end_facts,
):
    """A wait and a latency proposal stored at the same time: the proposal is taken as last, so the
    operation isn't named as waiting, whichever was written first and whether or not they have facts."""
    at = _now() - HOUR

    async def write(action_type: str, facts: bool, **input_data: object) -> None:
        if facts:
            await _decided(action_type, at=at, **input_data)
        else:
            await _row_without_facts("slo-agent", action_type, "executed", at=at,
                                     input_data={"service": "admin", "operation": "GET /export", **input_data})

    wait = write("skip_slo_proposal", wait_facts, slo_type="latency", hourly_readings=1)
    end = write("propose_slo", end_facts, slo_type="latency")
    for step in (end, wait) if end_first else (wait, end):
        await step

    assert await _still_waiting(client) is None


async def test_the_newest_of_several_latency_decisions_that_end_a_wait_counts(client: AsyncClient, agents):
    """An operation's latency skip, its failed latency proposal and its done one are counted in three
    groups: the newest, after the wait, ends it, though the skip before the wait doesn't."""
    await _decided("skip_slo_proposal", 4 * HOUR, slo_type="latency")
    await _wait(3 * HOUR)
    await _decided("propose_slo", 2 * HOUR, slo_type="latency", status="failed")
    await _decided("propose_slo", HOUR, slo_type="latency")

    assert await _still_waiting(client) is None


async def test_rows_missing_facts_in_one_group_are_as_new_as_the_newest(client: AsyncClient, agents):
    """Two waits still missing their facts, the newer written first, either side of a latency proposal:
    the newer wait is the last decision, so the operation still waits."""
    wait = {"service": "admin", "operation": "GET /export", "slo_type": "latency", "hourly_readings": 1}
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed", ago=HOUR, input_data=wait)
    await _row_without_facts("slo-agent", "skip_slo_proposal", "executed", ago=3 * HOUR, input_data=wait)
    await _decided("propose_slo", 2 * HOUR, slo_type="latency")

    waiting = await _still_waiting(client)

    assert waiting is not None and waiting[1:] == (1, ["GET /export"])


def _counted(at: datetime, action_type: str, *, wait: bool = False, end: bool = False,
             outcome: str = "executed") -> AuditActivityCount:
    """One of audit_activity's groups: the SLO agent's rows of a type on admin's GET /export."""
    return AuditActivityCount(
        actor_kind="agent", actor="slo-agent", action_type=action_type, outcome=outcome, service="admin",
        operation="GET /export", latency_wait=wait, ends_latency_wait=end, count=1, last_at=at,
    )


def test_the_rule_compares_the_newest_wait_and_end_whatever_the_order_of_the_groups():
    """audit_activity's groups come in no set order, and an operation's waits, or the decisions that end
    them, can be in several groups. The rule compares the newest of each, in every order."""
    t = datetime(2026, 12, 1, tzinfo=timezone.utc)
    ended = [
        _counted(t + HOUR, "skip_slo_proposal", end=True),  # a latency skip
        _counted(t + 2 * HOUR, "skip_slo_proposal", wait=True),
        _counted(t + 3 * HOUR, "propose_slo", end=True, outcome="failed"),
        _counted(t + 4 * HOUR, "propose_slo", end=True),
    ]
    still_waiting = [
        _counted(t + HOUR, "skip_slo_proposal", wait=True, outcome="skipped"),  # only recorded (record-only)
        _counted(t + 2 * HOUR, "propose_slo", end=True),
        _counted(t + 3 * HOUR, "skip_slo_proposal", wait=True),
    ]

    for order in itertools.permutations(ended):
        groups, _ = summarize_activity(order, [], [], {})
        assert not [g for g in groups if g.latency_wait], order
    for order in itertools.permutations(still_waiting):
        groups, _ = summarize_activity(order, [], [], {})
        assert [(g.count, g.subjects_total) for g in groups if g.latency_wait] == [(1, 1)], order


class _Read:
    """What audit_activity reads from ``db.execute``: ``async with`` it, then ``fetchall()``."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    async def __aenter__(self) -> _Read:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def fetchall(self) -> list[dict]:
        return self.rows


class _Reads:
    """A db whose reads answer, in turn, with the rows given."""

    def __init__(self, *answers: list[dict]) -> None:
        self.answers = list(answers)

    def execute(self, sql: str, params: object) -> _Read:
        return _Read(self.answers.pop(0))


@pytest.mark.parametrize("newest_first", [True, False], ids=["newest read first", "oldest read first"])
async def test_a_group_of_rows_missing_facts_has_its_newest_rows_time(newest_first):
    """The read of rows still missing their facts has no set order: a group's time is its newest row's,
    in either order."""
    t = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = [
        {"agent_id": "slo-agent", "action_type": "skip_slo_proposal", "description": "old row", "status": "executed",
         "input_data": json.dumps({"service": "admin", "operation": "GET /export", "slo_type": "latency",
                                   "hourly_readings": 1}),
         "output_data": "{}", "timestamp": at.isoformat()}
        for at in (t + 3 * HOUR, t + HOUR)
    ]
    db = _Reads([], rows if newest_first else rows[::-1])

    [group] = await AuditRepository().audit_activity(db, "tenant", t, t + 24 * HOUR)

    assert (group.service, group.operation, group.latency_wait, group.count) == ("admin", "GET /export", True, 2)
    assert group.last_at == t + 3 * HOUR


# Anything that means the operation no longer waits for hours ends a wait, beyond the agent's own rows: a
# latency SLO made on it in the range, by a person (POST /api/slos, which writes no audit row) or by accepting
# a proposal, a request to propose one under a policy that asks a person first (its row is pending, which
# isn't counted), and a request to create one while it waits for a person. An operation that has a latency
# SLO at the range's end isn't waiting to be proposed one, whenever it was made. One removed by then, or one
# of availability, ends nothing by being there.


async def _slo(client: AsyncClient, slo_type: str = "latency", operation: str = "GET /export") -> str:
    """A person's SLO on an operation of admin, made now through POST /api/slos; its id."""
    response = await client.post("/api/slos", json={
        "name": f"admin {operation} {slo_type}", "service_name": "admin", "operation_name": operation,
        "slo_type": slo_type, "target": 300.0 if slo_type == "latency" else 0.999,
    })
    assert response.status_code == 200, response.text
    return response.json()["data"]["id"]


@pytest.mark.parametrize("removed", [False, True], ids=["kept", "removed since"])
async def test_a_latency_slo_a_person_creates_after_a_wait_ends_it(
    client: AsyncClient, agents, memory_telemetry_store, removed,
):
    """Made after the wait, it ends it, also once removed: the agent never proposes a removed SLO again,
    so the operation isn't waiting for hours either way."""
    await _wait(HOUR)
    slo_id = await _slo(client)
    if removed:
        assert (await client.delete(f"/api/slos/{slo_id}")).status_code == 200

    assert await _still_waiting(client) is None


async def test_a_latency_slo_accepted_after_a_wait_ends_it(client: AsyncClient, agents, memory_telemetry_store):
    """Accepting writes the person's row, which isn't a proposal: the SLO it makes ends the wait."""
    proposal = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name="admin", operation_name="GET /export",
        slo_type=SloType.LATENCY, proposed_target=300.0, reasoning="baseline + headroom",
        observed_baseline=250.0, headroom_pct=20.0,
    )
    await storage.save_slo_proposal(proposal)
    await _wait(HOUR)

    assert (await client.post(f"/api/slos/proposals/{proposal.id}/accept")).status_code == 200

    body = await _summary(client)
    assert not [g for g in body["data"] if g["latency_wait"]]
    assert _group(body, "admin", "Accepted an SLO proposal")["count"] == 1


@pytest.mark.parametrize(("slo_type", "rejected", "waiting"), [
    ("latency", False, None),
    ("latency", True, None),  # the agent decided; a person said no after
    ("availability", False, (1, 1, ["GET /export"])),
], ids=["latency, waiting for a person", "latency, rejected", "availability"])
async def test_a_request_to_propose_a_latency_slo_ends_a_wait(
    client: AsyncClient, agents, monkeypatch, slo_type, rejected, waiting,
):
    """Under a policy that asks a person before every action, the agent's proposal is a request (an
    approvals row, and a pending audit row the counts leave out). It ends the wait as a proposal does: the
    agent has decided, and waits for a person now, not for hours. A range that ends before the request
    still ends with the operation waiting."""
    monkeypatch.setattr(policy_engine, "evaluate", lambda *a, **k: PolicyDecision.REQUIRE_APPROVAL)
    await _wait(10 * HOUR)
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_type="propose_slo",
        description=f"Propose {slo_type} SLO for GET /export on admin", tenant_id=get_tenant_id(),
        params={"service": "admin", "operation": "GET /export", "slo_type": slo_type, "target": 300.0},
    )
    assert (await SloAgent().act(action)).status == "pending_approval"
    if rejected:
        [request] = await storage.list_approvals(status="pending")
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="rohit"))

    body = await _summary(client)

    asked = _group(body, "slo-agent", "Proposed an SLO")
    assert (asked["count"], asked["approvals"]["asked"]) == (0, 1)
    assert await _still_waiting(client) == waiting
    assert await _still_waiting(client, **{"from": "now-1d", "to": "now-5h"}) == (1, 1, ["GET /export"])


async def _asked_to_create_a_latency_slo() -> ApprovalRequest:
    """create_slo (a tool, through the action gate) always asks a person first, and the gate writes no
    pending audit row: the request is in the approvals table only, with the operation as operation_name."""
    out = await actions.execute_or_propose(
        "create_slo", "slo-agent",
        {"slo_name": "admin-latency", "slo_type": "latency", "target": 300.0, "operation_name": "GET /export"},
        "Create SLO: admin-latency on admin GET /export", "medium",
        ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent"), service="admin",
    )
    assert out["executed"] is False
    [request] = await storage.list_approvals(status="pending")
    return request


@pytest.mark.parametrize(("approved", "waiting"), [
    (None, None),
    (False, (1, 1, ["GET /export"])),
    (True, None),
], ids=["waiting for a person", "rejected", "approved"])
async def test_a_request_to_create_a_latency_slo_ends_a_wait_while_it_waits_for_a_person(
    client: AsyncClient, agents, memory_telemetry_store, monkeypatch, approved, waiting,
):
    """A person may ask for one before the operation has its hours, so only waiting for a person ends the
    wait: rejected (or closed), the agent goes on waiting for hours, and approved, the SLO it makes ends it."""
    monkeypatch.setitem(approval._EXECUTORS, agents.slo.id, agents.slo.execute)  # as the running agent has it
    await _wait(HOUR)
    request = await _asked_to_create_a_latency_slo()
    if approved is not None:
        await approval_workflow.resolve(request.id, ApprovalDecision(approved=approved, decided_by="rohit"))

    assert await _still_waiting(client) == waiting
    assert [s.operation_name for s in await storage.list_slos()] == (["GET /export"] if approved else [])


async def test_a_request_to_create_a_latency_slo_rejected_after_a_ranges_end_ended_its_wait_in_it(
    client: AsyncClient, agents,
):
    """Asked 8 hours ago and rejected 2 hours ago: it waited for a person at the end of a range to 5 hours
    ago, so that range ends with the operation no longer waiting; a range to now ends with it waiting."""
    await _wait(10 * HOUR)
    request = await _asked_to_create_a_latency_slo()
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="rohit"))
    await storage.db.execute(
        "UPDATE approvals SET created_at = ?, resolved_at = ? WHERE id = ? AND tenant_id = ?",
        ((_now() - 8 * HOUR).isoformat(), (_now() - 2 * HOUR).isoformat(), request.id, get_tenant_id()),
    )
    await storage.db.commit()

    assert await _still_waiting(client, **{"from": "now-1d", "to": "now-5h"}) is None
    assert await _still_waiting(client, **{"from": "now-1d", "to": "now-9h"}) == (1, 1, ["GET /export"])
    assert await _still_waiting(client) == (1, 1, ["GET /export"])


async def test_an_operation_with_a_latency_slo_from_before_the_range_isnt_waiting(client: AsyncClient, agents):
    """A latency SLO made before the range that is still there: the operation isn't waiting to be proposed
    one. One made after the range's end ends no wait in it."""
    await storage.save_slo(SloDefinition(
        id=str(ULID()), name="admin latency", service_name="admin", operation_name="GET /export",
        slo_type=SloType.LATENCY, target=300.0, created_at=_now() - timedelta(days=2),
    ))
    await _wait(HOUR)
    await _wait(timedelta(days=3), operation="GET /a")
    await storage.save_slo(SloDefinition(
        id=str(ULID()), name="admin latency a", service_name="admin", operation_name="GET /a",
        slo_type=SloType.LATENCY, target=300.0, created_at=_now() - timedelta(days=2),
    ))

    assert await _still_waiting(client, **{"from": "now-1d"}) is None
    assert await _still_waiting(client, **{"from": "now-4d"}) is None
    assert await _still_waiting(client, **{"from": "now-4d", "to": "now-60h"}) == (1, 1, ["GET /a"])


async def test_an_availability_slo_or_another_operations_created_after_a_wait_doesnt_end_it(
    client: AsyncClient, agents, memory_telemetry_store,
):
    await _wait(HOUR)
    await _slo(client, "availability")
    await _slo(client, operation="GET /other")
    await storage.save_slo(SloDefinition(  # a service-wide latency SLO made before (none can be made now)
        id=str(ULID()), name="admin latency", service_name="admin", slo_type=SloType.LATENCY, target=300.0,
        created_at=_now() - 2 * HOUR,
    ))

    assert await _still_waiting(client) == (1, 1, ["GET /export"])


async def test_a_removed_latency_slo_doesnt_end_a_later_wait(client: AsyncClient, agents, memory_telemetry_store):
    """Made, then removed, before the wait: the operation has no latency SLO when it waits, whether the SLO
    was made in the range or before it, and removed in it or before it."""
    slo_id = await _slo(client)
    assert (await client.delete(f"/api/slos/{slo_id}")).status_code == 200
    await storage.db.execute(  # made 10 hours ago, removed 8 hours ago
        "UPDATE slos SET created_at = ?::timestamptz, removed_at = ?::timestamptz WHERE id = ? AND tenant_id = ?",
        (_now() - 10 * HOUR, _now() - 8 * HOUR, slo_id, get_tenant_id()),
    )
    await storage.db.commit()
    await _wait(HOUR)

    for since in ("now-7d", "now-9h", "now-7h"):
        assert await _still_waiting(client, **{"from": since}) == (1, 1, ["GET /export"]), since


async def test_another_tenants_latency_slo_or_request_ends_no_wait(client: AsyncClient, agents, isolated_test_tenant):
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    try:
        await storage.save_slo(SloDefinition(
            id=str(ULID()), name="admin latency", service_name="admin", operation_name="GET /export",
            slo_type=SloType.LATENCY, target=300.0, created_at=_now() - 2 * HOUR,
        ))
        await storage.save_approval(ApprovalRequest(
            id=str(uuid.uuid4()), agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="propose_slo",
            description="Propose", reasoning="r", status=ApprovalStatus.PENDING,
            params={"service": "admin", "operation": "GET /export", "slo_type": "latency"},
        ))
    finally:
        set_tenant_id(isolated_test_tenant)
    await _wait(HOUR)

    assert await _still_waiting(client) == (1, 1, ["GET /export"])


# --- 23-24. agents, tenants -----------------------------------------------------------------------


async def test_meta_lists_every_registered_agent_and_whether_it_runs(client: AsyncClient, agents):
    body = await _summary(client)

    assert body["data"] == [] and body["meta"]["routine_left_out"] == 0
    assert body["meta"]["agents"] == [
        {"actor": "slo-agent", "actor_label": "SLO agent", "running": True},
        {"actor": "error-budget-agent", "actor_label": "Error Budget agent", "running": False},
    ]
    assert set(body["meta"]) >= {"from", "to", "routine_left_out", "agents"}


async def test_another_tenants_actions_and_approvals_are_not_counted(client: AsyncClient, agents, isolated_test_tenant):
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    try:
        await _log("slo-agent", "propose_slo", service="checkout")
        await storage.save_approval(ApprovalRequest(
            id=str(uuid.uuid4()), agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type=FREEZE,
            description="Freeze", reasoning="r", status=ApprovalStatus.PENDING,
        ))
    finally:
        set_tenant_id(isolated_test_tenant)
    await _log("slo-agent", "burn_rate_alert")

    assert _groups(await _summary(client)) == [("slo-agent", "Raised a burn-rate alert", 1)]
    seen_by_other = await client.get("/api/audit/summary", headers={"X-Test-Tenant": other})
    assert [(g["action_label"], g["count"], g["approvals"]["waiting_now"]) for g in seen_by_other.json()["data"]] == [
        ("Proposed an SLO", 1, 0), ("Recorded a freeze", 0, 1),
    ]


async def test_approvals_count_by_when_they_were_asked(client: AsyncClient, agents):
    for created, status in ((_now() - timedelta(days=10), ApprovalStatus.APPROVED),
                            (_now() - timedelta(days=1), ApprovalStatus.REJECTED),
                            (_now() - timedelta(hours=1), ApprovalStatus.PENDING)):
        await storage.save_approval(ApprovalRequest(
            id=str(uuid.uuid4()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()),
            action_type=FREEZE, description="Freeze", reasoning="r", status=status, created_at=created,
        ))

    [group] = (await _summary(client))["data"]

    assert group["approvals"] == {"asked": 2, "approved": 0, "rejected": 1, "waiting_now": 1, "closed": 0}
    assert group["count"] == 0


# --- 25. the range --------------------------------------------------------------------------------


@pytest.mark.parametrize("params", BAD_RANGES)
async def test_bad_ranges_are_the_same_422s_as_the_reports(client: AsyncClient, params: dict):
    assert (await client.get("/api/audit/summary", params=params)).status_code == 422


async def test_the_default_range_is_the_reports(client: AsyncClient):
    meta = (await _summary(client))["meta"]
    start, end = datetime.fromisoformat(meta["from"]), datetime.fromisoformat(meta["to"])
    assert end - start == timedelta(days=7) and _now() - end < timedelta(minutes=1)
    to = (_now() - timedelta(days=1)).replace(microsecond=0)
    meta = (await _summary(client, to=to.isoformat()))["meta"]
    assert (datetime.fromisoformat(meta["from"]), datetime.fromisoformat(meta["to"])) == (to - timedelta(days=7), to)
