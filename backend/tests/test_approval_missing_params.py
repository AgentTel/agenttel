"""An approved action never runs without the params it needs.

    approval row ──▶ POST /api/approvals/{id} ──▶ resolve ──▶ the params its type needs?
                                                              ├─ there ──▶ its agent runs it, as ever
                                                              └─ not   ──▶ failed, not run: "The action failed",
                                                                           as an action that raises is; the
                                                                           decision row says which were missing

A request saved before requests carried params has none: the default the column was added with
({}), or a JSON null. Approved, it used to run with nothing, so a freeze went on a service with no
name. What a type needs is its agent's (BaseAgent.action_needs) and its gate handler's.
"""

from __future__ import annotations

import functools
import json
import uuid
from datetime import datetime, timezone

import pytest

import agenttel_server.agents.error_budget.actions  # noqa: F401  (the gate's freeze and lift)
import agenttel_server.agents.slo.actions  # noqa: F401  (the gate's create_slo and adjust_slo_target)
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget import agent as budget_agent_module
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.platform import actions
from agenttel_server.platform.context import get_tenant_id
from tests.test_freeze_request_closing import (
    SERVICE,
    _agent,
    _cycle,
    _left,
    _no_llm,
    _requests,
    _slo,
)
from tests.test_record_only_sweep import (
    _TOOLS,
    ERROR_BUDGET_ACTIONS,
    GATE_TOOLS,
    SLO_ACTIONS,
    _gate_calls,
)

BUDGET, SLO = "error-budget-agent", "slo-agent"
AGENT_CLASSES = {BUDGET: ErrorBudgetAgent, SLO: SloAgent}

# Every action type the built-in agents can be asked to approve, and what each can't run without.
NEEDS: dict[tuple[str, str], list[str]] = {
    (BUDGET, "enforce_deployment_freeze"): ["service"],
    (BUDGET, "enforce_deploy_freeze"): ["service"],
    (BUDGET, "lift_deployment_freeze"): ["service"],
    (BUDGET, "lift_deploy_freeze"): ["service"],
    (BUDGET, "override_deployment_freeze"): ["service"],
    (BUDGET, "budget_warning"): ["service"],
    (BUDGET, "recommend_budget_reallocation"): ["from_service", "to_service"],
    (BUDGET, "generate_budget_report"): ["summary"],
    (BUDGET, "close_freeze_request"): ["service", "closed_reason"],
    (BUDGET, "close_lift_request"): ["approval_id", "closed_reason"],
    (SLO, "propose_slo"): ["service", "slo_type", "target", "baseline", "headroom_pct"],
    (SLO, "skip_slo_proposal"): ["service"],
    (SLO, "burn_rate_alert"): ["service", "slo_id"],
    (SLO, "burn_rate_alert_cleared"): ["service", "slo_id"],
    (SLO, "recommend_target_adjustment"): ["slo_id", "service", "new_target"],
    (SLO, "slo_risk_warning"): ["slo_id", "service"],
    (SLO, "incident_budget_impact"): ["incident_id", "slo_id"],
    (SLO, "generate_slo_report"): ["report"],
    (SLO, "recheck_slo_proposals"): ["rechecks"],
    (SLO, "create_slo"): ["service", "slo_type", "target"],
    (SLO, "adjust_slo_target"): ["slo_id", "new_target"],
}

_COLUMNS = "id, tenant_id, agent_id, action_id, action_type, description, reasoning, risk_level, status, created_at"


@pytest.fixture
def agents():
    """The real SLO and Error Budget agents run what's approved, as at startup; what was registered
    before comes back after."""
    real = [SloAgent(), ErrorBudgetAgent()]
    before = {agent.id: agent_registry.get(agent.id) for agent in real}
    for agent in real:
        agent_registry.register(agent)
    yield
    for agent_id, previous in before.items():
        agent_registry.unregister(agent_id)
        if previous is not None:
            agent_registry.register(previous)


async def _saved(agent_id: str, action_type: str, params: str | None, action_id: str | None = None) -> str:
    """A pending approval row as it was saved: ``params`` the column's JSON, or None for one saved
    before the column existed, which has the default the column was added with."""
    approval_id = str(uuid.uuid4())
    values: list[object] = [
        approval_id, get_tenant_id(), agent_id, action_id or str(uuid.uuid4()), action_type, f"{action_type} on {SERVICE}",
        "Asked a while ago", "high", "pending", datetime.now(timezone.utc).isoformat(),
    ]
    marks = ", ".join("?" * len(values))
    if params is None:
        sql = f"INSERT INTO approvals ({_COLUMNS}) VALUES ({marks})"
    else:
        sql = f"INSERT INTO approvals ({_COLUMNS}, params) VALUES ({marks}, ?::jsonb)"
        values.append(params)
    await storage.db.execute(sql, tuple(values))
    await storage.db.commit()
    return approval_id


async def _approve(client, approval_id: str) -> dict:
    resp = await client.post(f"/api/approvals/{approval_id}", json={"approved": True})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# --- a request saved without its params ------------------------------------------------------


@pytest.mark.parametrize("params", [None, "{}", "null"], ids=["saved-before-params", "empty", "null"])
async def test_an_old_freeze_request_freezes_nothing_when_approved(client, agents, params):
    approval_id = await _saved(BUDGET, "enforce_deployment_freeze", params)

    data = await _approve(client, approval_id)

    assert (data["status"], data["params"]) == ("approved", {})
    assert (data["execution_status"], data["execution_result"]) == ("failed", ACTION_FAILED_MESSAGE)
    assert await storage.list_active_deploy_freezes() == []
    saved = await storage.get_approval(approval_id)
    assert (saved.execution_status, saved.execution_result) == ("failed", ACTION_FAILED_MESSAGE)
    # Nothing ran, so the person's decision is the run's only record, as for an action that raised
    [row] = await audit_logger.list_entries(agent_id=BUDGET)
    assert row.status == "approved"
    assert (row.output_data["missing_params"], row.output_data["run_logged"]) == (["service"], False)
    assert (row.outcome, row.outcome_detail) == ("failed", ACTION_FAILED_MESSAGE)


@pytest.mark.parametrize(("agent_id", "action_type"), sorted(NEEDS), ids=[f"{a}/{t}" for a, t in sorted(NEEDS)])
async def test_no_approved_action_runs_without_what_it_needs(client, agents, agent_id, action_type):
    approval_id = await _saved(agent_id, action_type, "{}")

    data = await _approve(client, approval_id)

    assert (data["execution_status"], data["execution_result"]) == ("failed", ACTION_FAILED_MESSAGE)
    [row] = await audit_logger.list_entries(agent_id=agent_id)  # the decision: the run wrote nothing
    assert (row.output_data["missing_params"], row.output_data["run_logged"]) == (NEEDS[(agent_id, action_type)], False)
    assert await storage.list_active_deploy_freezes() == []
    assert await storage.list_slos() == []


async def test_the_approvals_list_reads_a_request_saved_with_null_params(client):
    approval_id = await _saved(BUDGET, "enforce_deployment_freeze", "null")

    resp = await client.get("/api/approvals")

    assert resp.status_code == 200, resp.text
    [row] = [r for r in resp.json()["data"] if r["id"] == approval_id]
    assert row["params"] == {}


async def test_approving_a_request_saved_with_null_params_from_chat_runs_nothing(agents):
    """Chat and MCP find the request by its action id, so a row nothing could read stayed pending."""
    action_id = str(uuid.uuid4())
    approval_id = await _saved(BUDGET, "enforce_deployment_freeze", "null", action_id=action_id)

    out = await actions.approve_and_execute(action_id, user_id="priya")

    assert (out["result"]["success"], out["result"]["message"]) == (False, ACTION_FAILED_MESSAGE)
    saved = await storage.get_approval(approval_id)
    assert (saved.status.value, saved.execution_status) == ("approved", "failed")
    assert await storage.list_active_deploy_freezes() == []


async def test_rejecting_a_request_saved_with_null_params_records_the_decision(client, agents):
    """It used to be saved as rejected with a 500 and no decision row."""
    approval_id = await _saved(BUDGET, "enforce_deployment_freeze", "null")

    resp = await client.post(f"/api/approvals/{approval_id}", json={"approved": False})

    assert resp.status_code == 200, resp.text
    assert (resp.json()["data"]["status"], resp.json()["data"]["execution_status"]) == ("rejected", None)
    [row] = await audit_logger.list_entries(agent_id=BUDGET)
    assert (row.status, row.outcome_detail) == ("rejected", "Rejected by admin")


async def test_approving_an_old_freeze_request_leaves_the_agent_asking_once(client, agents, memory_telemetry_store, monkeypatch):
    """Its failure doesn't stand for the service, and a request of the agent's own does: one ask, not one a run."""
    monkeypatch.setattr(budget_agent_module, "get_provider_for_scope", _no_llm)
    await _left(await _slo(), 0.05)  # red
    old = await _saved(BUDGET, "enforce_deployment_freeze", "{}")
    assert (await _approve(client, old))["execution_status"] == "failed"
    assert await storage.list_active_deploy_freezes() == []

    agent = _agent()
    for _ in range(6):
        await _cycle(agent)

    [asked] = [r for r in await _requests() if r.id != old]
    assert (asked.status.value, asked.params["service"]) == ("pending", SERVICE)
    assert (await _approve(client, asked.id))["execution_status"] == "executed"
    assert [f.service_name for f in await storage.list_active_deploy_freezes()] == [SERVICE]


# --- a request with its params ---------------------------------------------------------------


async def test_a_well_formed_request_still_runs_when_approved(client, agents):
    approval_id = await _saved(BUDGET, "enforce_deployment_freeze", json.dumps(
        {"service": SERVICE, "zone": "red", "budget_remaining": 0.05, "burn_rate": 5.0},
    ))

    data = await _approve(client, approval_id)

    assert (data["execution_status"], data["execution_result"]) == ("executed", f"Deployment freeze enforced on {SERVICE}")
    assert await storage.get_active_deploy_freeze(SERVICE) is not None
    decision = next(e for e in await audit_logger.list_entries(agent_id=BUDGET) if e.status == "approved")
    assert "missing_params" not in decision.output_data


# --- what each type needs ----------------------------------------------------------------------


def _missing(agent_id: str, action_type: str, params: dict) -> list[str]:
    return actions.missing_params(action_type, params, also=AGENT_CLASSES[agent_id].action_needs.get(action_type, ()))


@functools.cache
def _tool_types() -> dict[tuple[str, str], str]:
    """The action type each write tool sends through the gate, read from the source once."""
    calls = _gate_calls()
    found: dict[tuple[str, str], str] = {}
    for agent_id, tool_name in GATE_TOOLS:
        tool = next(t for t in _TOOLS[agent_id]() if t.name == tool_name)
        [(_, action_type)] = calls[tool.handler.__name__]
        found[(agent_id, tool_name)] = action_type
    return found


def test_every_action_type_the_agents_produce_says_what_it_needs():
    """The record-only sweep holds every action type the built-in agents produce, and each tool's."""
    produced = (
        {(SLO, t) for t in SLO_ACTIONS} | {(BUDGET, t) for t in ERROR_BUDGET_ACTIONS}
        | {(agent_id, action_type) for (agent_id, _), action_type in _tool_types().items()}
    )
    assert produced == set(NEEDS)
    for (agent_id, action_type), needs in NEEDS.items():
        assert _missing(agent_id, action_type, {}) == needs, action_type


def test_what_the_agents_ask_with_has_what_it_needs():
    for agent_id, table in ((SLO, SLO_ACTIONS), (BUDGET, ERROR_BUDGET_ACTIONS)):
        for action_type, params in table.items():
            assert _missing(agent_id, action_type, params) == [], action_type
    for (agent_id, tool), tool_input in GATE_TOOLS.items():
        assert _missing(agent_id, _tool_types()[(agent_id, tool)], tool_input) == [], tool


@pytest.mark.parametrize(("value", "missing"), [
    (None, True), ("", True), ("  ", True), ([], True), ({}, True),
    ("checkout", False), (0, False), (0.0, False), (False, False), (["a"], False),
])
def test_what_counts_as_missing(value, missing):
    assert actions.missing_params("enforce_deployment_freeze", {"service": value}) == (["service"] if missing else [])
