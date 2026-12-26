"""What a caller is told when an action fails, and who an action through MCP is recorded as.

    a handler raises ───────────────▶ a fixed sentence; the text stays in the log
    a handler says it failed ───────▶ its sentence, as an error: never executed:true
    a freeze already on ────────────▶ the same: it ran and did nothing ("pay was already frozen")
    a service too long for a key ───▶ refused before anything runs
    an approved action that raises ─▶ the same fixed sentence on the approval record
    a person calls a tool over MCP ─▶ their name on the audit row and the freeze, and the reason they
                                      gave on its input as their note, as a freeze by hand keeps it
"""

from __future__ import annotations

import json
import logging
import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE, ToolCallContext
from agenttel_server.platform import actions
from agenttel_server.platform.audit_labels import entry_label
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.plugins import build_agents

FREEZE = "error-budget-agent/enforce_deploy_freeze"
LIFT = "error-budget-agent/lift_deploy_freeze"
SECRET = "postgresql://svc:DBSECRET@db.internal:5432/agenttel"


@pytest.fixture
def freeze_tools():
    agents = AgentRegistry()
    build_agents(agents, None)
    agent = agents.get("error-budget-agent")
    capability_registry.register_tools(agent.id, agent.register_capabilities())
    yield
    capability_registry.unregister_tools(agent.id)


@pytest.fixture
async def mcp(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _operator() -> tuple[str, str, dict[str, str]]:
    """A new operator in a new tenant whose agent runs a freeze without asking: what happens when it runs."""
    name = f"u{uuid.uuid4().hex[:10]}"
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.OPERATOR, tenant_id=tenant,
    ))
    await storage.save_agent_settings(tenant, "error-budget-agent", AgentConfig(policy="auto-approve"), "test")
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.OPERATOR.value, tenant)
    return name, tenant, {"Authorization": f"Bearer {token}"}


async def _frozen(tenant: str, service: str) -> None:
    """A freeze a person started on ``service`` in ``tenant``: the lift tool asks only while one is on."""
    set_tenant_id(tenant)
    await storage.start_deploy_freeze(service, reason="r", started_by="u-ops")


def _call(tool: str, **arguments: object) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}


@pytest.fixture
def raising(monkeypatch):
    async def handler(_params: dict, _context: ToolCallContext, _service: str) -> dict:
        raise RuntimeError(f"could not reach {SECRET}")

    monkeypatch.setitem(actions._HANDLERS, "enforce_deployment_freeze", handler)


async def test_a_handler_that_raises_is_an_error_with_a_fixed_sentence(mcp, freeze_tools, raising, caplog):
    _, _, operator = await _operator()

    with caplog.at_level(logging.WARNING, logger="agenttel_server.platform.actions"):
        resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="r"), headers=operator)

    body = resp.json()
    assert body["error"]["message"] == ACTION_FAILED_MESSAGE
    assert "result" not in body
    assert "DBSECRET" not in resp.text
    assert "db.internal" not in resp.text
    assert "executed" not in resp.text
    assert "could not reach" in caplog.text


async def test_the_audit_row_of_a_failed_action_holds_the_fixed_sentence(mcp, freeze_tools, raising):
    _, tenant, operator = await _operator()

    await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="r"), headers=operator)

    set_tenant_id(tenant)
    [row] = [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"]
    assert row.status == "failed"
    assert "DBSECRET" not in json.dumps(row.output_data, default=str)


async def test_a_handler_that_says_it_failed_is_an_error_with_its_sentence(mcp, freeze_tools, monkeypatch):
    async def handler(_params: dict, _context: ToolCallContext, _service: str) -> dict:
        return {"success": False, "message": "That service can't be frozen"}

    monkeypatch.setitem(actions._HANDLERS, "enforce_deployment_freeze", handler)
    _, _, operator = await _operator()

    resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay"), headers=operator)

    assert resp.json()["error"]["message"] == "That service can't be frozen"
    assert "executed" not in resp.text


async def test_a_freeze_that_works_still_says_it_executed(mcp, freeze_tools):
    _, _, operator = await _operator()

    resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="r"), headers=operator)

    text = json.loads(resp.json()["result"]["content"][0]["text"])
    assert text["executed"] is True
    assert text["message"] == "Deploy freeze enforced on pay"


async def test_a_freeze_on_a_service_already_frozen_is_an_error_with_its_sentence(mcp, freeze_tools):
    """It ran and did nothing: not executed, and its row reads "Tried to record a freeze", saying why."""
    _, tenant, operator = await _operator()
    await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="r"), headers=operator)

    resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="again"), headers=operator)

    assert resp.json()["error"]["message"] == "pay was already frozen"
    assert "executed" not in resp.text
    set_tenant_id(tenant)
    again, first = [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"]
    assert (again.status, again.outcome, again.outcome_detail, entry_label(again)) == (
        "failed", "failed", "pay was already frozen", "Tried to record a freeze",
    )
    assert (first.status, entry_label(first)) == ("executed", "Recorded a freeze")


async def test_an_action_waiting_for_approval_still_says_it_didnt_execute(mcp, freeze_tools):
    _, tenant, operator = await _operator()
    await _frozen(tenant, "pay")

    resp = await mcp.post("/mcp", json=_call(LIFT, service="pay"), headers=operator)

    text = json.loads(resp.json()["result"]["content"][0]["text"])
    assert text["executed"] is False
    assert text["proposal"]["action_type"] == "lift_deploy_freeze"


@pytest.mark.parametrize("field", ["service", "reason"])
async def test_a_value_too_long_to_hold_is_refused_before_anything_runs(mcp, freeze_tools, field):
    name, tenant, operator = await _operator()
    arguments = {"service": "pay", "reason": "r", field: "x" * 300_000}

    resp = await mcp.post("/mcp", json=_call(FREEZE, **arguments), headers=operator)

    assert "uq_deploy_freezes_active" not in resp.text
    assert "btree" not in resp.text
    assert resp.json()["error"]["code"] == -32000
    assert "Input validation failed" in resp.json()["error"]["message"]
    assert "xxxx" not in resp.text
    set_tenant_id(tenant)
    assert [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"] == []


async def test_the_longest_service_allowed_fits_the_freeze_table(mcp, freeze_tools):
    _, _, operator = await _operator()

    # Random text, so compression can't make it look smaller than it is.
    service = (uuid.uuid4().hex * 8)[:255]
    resp = await mcp.post("/mcp", json=_call(FREEZE, service=service), headers=operator)

    assert "error" not in resp.json(), resp.text


@pytest.mark.parametrize(("module", "function", "params"), [
    ("agenttel_server.agents.slo.actions", "create_slo", {"slo_name": "s", "slo_type": "availability", "target": 0.9}),
    ("agenttel_server.agents.slo.actions", "adjust_slo_target", {"slo_id": "x", "new_target": 0.9}),
])
async def test_a_slo_action_that_fails_says_a_fixed_sentence(monkeypatch, module, function, params):
    import importlib

    mod = importlib.import_module(module)

    async def fails(*_a, **_k):
        raise RuntimeError(SECRET)

    for name in ("save_slo", "get_slo"):
        monkeypatch.setattr(storage, name, fails)

    with in_the_gate("slo-agent"):  # the gate runs a handler
        out = await getattr(mod, function)(params, ToolCallContext(tenant_id="t"), "svc")

    assert out["success"] is False
    assert "DBSECRET" not in out["message"]


# --- who did it ------------------------------------------------------------------------------


async def test_a_freeze_over_mcp_names_the_person(mcp, freeze_tools):
    name, tenant, operator = await _operator()

    resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="r"), headers=operator)
    assert "error" not in resp.json(), resp.text

    set_tenant_id(tenant)
    [row] = [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"]
    assert (row.actor_kind, row.actor) == ("person", name)
    active = await storage.get_active_deploy_freeze("pay")
    assert active.started_by == name


async def test_an_action_over_mcp_that_needs_approval_says_who_asked(mcp, freeze_tools):
    name, tenant, operator = await _operator()
    await _frozen(tenant, "pay")

    resp = await mcp.post("/mcp", json=_call(LIFT, service="pay"), headers=operator)
    assert "error" not in resp.json(), resp.text

    set_tenant_id(tenant)
    [request] = await storage.list_approvals(status="pending")
    assert name in request.reasoning


async def test_an_agents_own_action_stays_the_agents(freeze_tools, isolated_test_tenant):
    await storage.save_agent_settings(isolated_test_tenant, "error-budget-agent", AgentConfig(policy="auto-approve"), "test")
    result = await actions.execute_or_propose(
        action_type="enforce_deployment_freeze", agent_id="error-budget-agent",
        params={"service": "agents-own", "reason": "r"}, description="d", risk_level="high",
        context=ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="error-budget-agent"),
        service="agents-own",
    )

    assert result["executed"] is True
    [row] = [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"]
    assert (row.actor_kind, row.actor) == ("agent", "error-budget-agent")


# --- their words ------------------------------------------------------------------------------
# A person's freeze or lift through the tool keeps the reason they gave on its rows' input as their note, the key a
# freeze by hand keeps theirs under (api/error_budget.py): an SLO's drill-down reads it there, never from the
# description. The tool's own reason, standing in when they gave none, isn't theirs, and the agent has none.


async def _freeze_row(tenant: str):
    set_tenant_id(tenant)
    [row] = [e for e in await storage.list_audit_entries(limit=5) if e.action_type == "enforce_deployment_freeze"]
    return row


async def test_a_persons_freeze_over_mcp_keeps_the_reason_they_gave_as_their_note(mcp, freeze_tools):
    name, tenant, operator = await _operator()

    resp = await mcp.post("/mcp", json=_call(FREEZE, service="pay", reason="holding for the release"), headers=operator)
    assert "error" not in resp.json(), resp.text

    row = await _freeze_row(tenant)
    assert (row.status, row.actor_kind, row.actor) == ("executed", "person", name)
    assert row.input_data["note"] == "holding for the release"
    # The action's own reason and description, unchanged
    assert row.input_data["reason"] == "holding for the release"
    assert row.description == "Enforce deploy freeze on pay: holding for the release"


@pytest.mark.parametrize("reason", [None, "", "   "], ids=["none", "empty", "spaces"])
async def test_a_persons_freeze_over_mcp_with_no_reason_has_no_note(mcp, freeze_tools, reason):
    _, tenant, operator = await _operator()
    arguments = {"service": "pay"} if reason is None else {"service": "pay", "reason": reason}

    resp = await mcp.post("/mcp", json=_call(FREEZE, **arguments), headers=operator)
    assert "error" not in resp.json(), resp.text

    row = await _freeze_row(tenant)
    assert row.status == "executed"
    assert "note" not in row.input_data
    # The tool's own reason stands in where none was given, as before
    assert row.input_data["reason"] == (reason or "Budget critical")


async def test_a_persons_lift_over_mcp_asks_with_the_reason_they_gave_as_their_note(mcp, freeze_tools):
    _, tenant, operator = await _operator()
    await _frozen(tenant, "pay")

    resp = await mcp.post("/mcp", json=_call(LIFT, service="pay", reason="release is out"), headers=operator)
    assert "error" not in resp.json(), resp.text

    set_tenant_id(tenant)
    [request] = await storage.list_approvals(status="pending")
    assert (request.params["note"], request.params["reason"]) == ("release is out", "release is out")


async def test_a_persons_lift_over_mcp_with_no_reason_asks_with_no_note(mcp, freeze_tools):
    _, tenant, operator = await _operator()
    await _frozen(tenant, "pay")

    resp = await mcp.post("/mcp", json=_call(LIFT, service="pay"), headers=operator)
    assert "error" not in resp.json(), resp.text

    set_tenant_id(tenant)
    [request] = await storage.list_approvals(status="pending")
    assert "note" not in request.params
    assert request.params["reason"] == "Budget recovered"


async def test_the_agent_calling_the_freeze_tool_writes_no_note(freeze_tools, isolated_test_tenant):
    from agenttel_server.agents.error_budget.tools import (
        DeployFreezeInput,
        _tool_enforce_deploy_freeze,
    )

    await storage.save_agent_settings(isolated_test_tenant, "error-budget-agent", AgentConfig(policy="auto-approve"), "test")
    out = await _tool_enforce_deploy_freeze(
        DeployFreezeInput(service="agents-own", reason="budget at 4%"),
        ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="error-budget-agent"),
    )

    assert out.executed is True
    row = await _freeze_row(isolated_test_tenant)
    assert row.actor_kind == "agent"
    assert "note" not in row.input_data
    assert row.input_data["reason"] == "budget at 4%"
