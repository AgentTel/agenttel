"""A deployment freeze gets the same answer however it's raised.

    the agent's loop ──────────┐
                               ├─▶ enforce_deployment_freeze ─▶ PolicyEngine ─▶ the agent's policy
    the tool (/mcp, chat) ─────┘                                                  │
                                                  ask ─▶ one kind of approval card ─▶ a freeze once approved

    the agent's loop ─▶ lift_deployment_freeze ─▶ runs: it measured the budget recover
    the tool (/mcp, chat) ─▶ lift_deploy_freeze ─▶ always asks: nothing was measured
"""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget import handlers as budget_handlers
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.models.agent import AgentAction, AgentConfig
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id

AGENT = "error-budget-agent"


@pytest.fixture
def budget_agent():
    """The real agent: its tools, and what runs a request a person approves."""
    agent = ErrorBudgetAgent()
    before = agent_registry.get(agent.id)
    tools_before = capability_registry.get_tools(agent_id=agent.id)
    agent_registry.register(agent)
    capability_registry.register_tools(agent.id, agent.register_capabilities())
    yield agent
    capability_registry.unregister_tools(agent.id)
    agent_registry.unregister(agent.id)
    if before is not None:
        agent_registry.register(before)
    if tools_before:
        capability_registry.register_tools(agent.id, tools_before)


@pytest.fixture
async def mcp():
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture
def freeze_notices(monkeypatch) -> list[str]:
    """The body of every "Deployment freeze recorded" notice sent."""
    sent: list[str] = []

    async def send(**kwargs) -> None:
        if kwargs["subject"] == "Deployment freeze recorded on checkout":
            sent.append(kwargs["body"])

    monkeypatch.setattr(budget_handlers.notification_service, "send", send)
    return sent


async def _set_policy(agent: ErrorBudgetAgent, policy: str) -> None:
    agent.config = AgentConfig(policy=policy)
    await storage.save_agent_settings(get_tenant_id(), agent.id, agent.config, "test")


def _mcp_call(tool: str, **arguments: object) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"{AGENT}/{tool}", "arguments": arguments}}


async def _tool_answer(tool: str, service: str) -> str:
    """What the tool's answer says happened, called the way chat and plans call it."""
    response = await capability_registry.call_tool(
        AGENT, tool, {"service": service, "reason": "Release train"},
        ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="chat"),
    )
    assert response.success, response.error
    return "ran" if response.data.executed else "recorded" if response.data.recorded_only else "asked"


async def _loop_answer(agent: ErrorBudgetAgent, action_type: str, service: str) -> str:
    action = await agent.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type=action_type, description=f"{action_type} on {service}",
        params={"service": service, "zone": "red", "budget_remaining": 0.03, "burn_rate": 5.0},
        tenant_id=get_tenant_id(),
    ))
    return {"executed": "ran", "pending_approval": "asked", "skipped": "recorded"}[action.status]


async def test_a_freeze_through_mcp_asks_and_a_person_can_act_on_the_card(mcp, client, budget_agent, as_role):
    operator = await as_role(Role.OPERATOR)
    await _set_policy(budget_agent, "require-approval")

    resp = await mcp.post("/mcp", json=_mcp_call("enforce_deploy_freeze", service="checkout", reason="Release train"), headers=operator)

    answer = json.loads(resp.json()["result"]["content"][0]["text"])
    assert answer["executed"] is False
    assert answer["message"] == "Approval required to freeze checkout"
    assert await storage.get_active_deploy_freeze("checkout") is None

    # What the agent's page matches its Record freeze buttons on: the type and the service
    [card] = (await client.get("/api/approvals", headers=operator)).json()["data"]
    assert (card["action_type"], card["params"]["service"]) == ("enforce_deployment_freeze", "checkout")
    assert (card["risk_level"], card["approver_role"]) == ("high", "operator")

    decided = await client.post(f"/api/approvals/{card['id']}", json={"approved": True}, headers=operator)

    assert decided.json()["data"]["execution_status"] == "executed", decided.text
    freeze = await storage.get_active_deploy_freeze("checkout")
    assert freeze is not None and "Release train" in freeze.reason


@pytest.mark.parametrize(("policy", "answer"), [
    ("require-approval", "asked"),
    ("auto-approve", "ran"),
    ("record-only", "recorded"),
])
async def test_the_tool_and_the_loop_get_the_same_answer_on_a_freeze(budget_agent, policy, answer):
    await _set_policy(budget_agent, policy)

    assert await _loop_answer(budget_agent, "enforce_deployment_freeze", "via-loop") == answer
    assert await _tool_answer("enforce_deploy_freeze", "via-tool") == answer

    frozen = {f.service_name for f in await storage.list_active_deploy_freezes()}
    assert frozen == ({"via-loop", "via-tool"} if answer == "ran" else set())


async def test_the_loop_doesnt_ask_again_about_a_freeze_the_tool_raised(budget_agent):
    await _set_policy(budget_agent, "require-approval")

    assert await _tool_answer("enforce_deploy_freeze", "checkout") == "asked"

    assert await budget_agent._freeze_already_requested("checkout") is True


async def test_a_request_saved_under_the_old_name_still_runs_when_approved(budget_agent):
    await _set_policy(budget_agent, "require-approval")
    request = await approval_workflow.create_request(
        agent_id=AGENT, action_id=str(uuid.uuid4()), action_type="enforce_deploy_freeze",
        description="Enforce deploy freeze on checkout", reasoning="Saved before the rename", risk_level="high",
        params={"service": "checkout", "reason": "Budget critical"},
    )

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await storage.get_active_deploy_freeze("checkout") is not None


async def test_a_freeze_asked_for_through_the_tool_names_no_budget_it_never_read(client, budget_agent, freeze_notices):
    await _set_policy(budget_agent, "require-approval")
    assert await _tool_answer("enforce_deploy_freeze", "checkout") == "asked"
    [request] = await approval_workflow.list_pending()

    assert (await client.post(f"/api/approvals/{request.id}", json={"approved": True})).status_code == 200

    assert freeze_notices == ["Reason given: Release train"]


async def test_a_freeze_the_agent_decided_still_says_its_budget(budget_agent, freeze_notices):
    await _set_policy(budget_agent, "auto-approve")

    assert await _loop_answer(budget_agent, "enforce_deployment_freeze", "checkout") == "ran"

    # It lifts at the agent's own threshold, not the red line
    assert freeze_notices == ["Its budget is down to 3.0% left, burning at 5× over the last hour. No deploys until it's back above 15%."]


# --- lifting: two names on purpose -----------------------------------------------------------


@pytest.mark.parametrize("policy", ["require-approval", "auto-approve"])
async def test_a_lift_through_the_tool_always_asks(budget_agent, policy):
    await _set_policy(budget_agent, policy)
    await storage.start_deploy_freeze("checkout", reason="r", started_by="ops")

    assert await _tool_answer("lift_deploy_freeze", "checkout") == "asked"

    assert await storage.get_active_deploy_freeze("checkout") is not None
    [request] = await approval_workflow.list_pending()
    assert (request.action_type, request.approver_role) == ("lift_deploy_freeze", "operator")


async def test_a_lift_the_loop_decided_runs_under_ask_me_first(budget_agent):
    await _set_policy(budget_agent, "require-approval")
    await storage.start_deploy_freeze("checkout", reason="r", started_by="ops")

    assert await _loop_answer(budget_agent, "lift_deployment_freeze", "checkout") == "ran"

    assert await storage.get_active_deploy_freeze("checkout") is None
