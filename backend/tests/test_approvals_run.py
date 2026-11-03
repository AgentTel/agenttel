"""Approving a request runs its action once; rejecting runs nothing.

    agent or action gate ──▶ approval request (holds the whole action)
    POST /api/approvals/{id} ──▶ pending → approved in one UPDATE ──▶ agent.execute
                                                                  └─▶ outcome on the request
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models import approval as approval_models
from agenttel_server.models.agent import AgentAction, AgentConfig
from agenttel_server.models.approval import ADMIN_APPROVED_ACTIONS, ApprovalDecision, ApprovalStatus
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.platform.approval import ApprovalAlreadyResolvedError, approval_workflow
from agenttel_server.platform.context import get_tenant_id


class _CountingAgent(BaseAgent):
    """Records every action it's asked to carry out."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id=agent_id, name="Counting", description="Test agent", runtime=MagicMock())
        self.ran: list[dict] = []
        self.outcome = "executed"

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action

    async def execute(self, action: AgentAction) -> AgentAction:
        if self.outcome == "raise":
            raise RuntimeError("deploy API unreachable")
        await asyncio.sleep(0.05)  # long enough for a second approval to overlap
        self.ran.append(dict(action.params))
        action.status = self.outcome
        action.result = "Freeze enforced on checkout" if self.outcome == "executed" else "Service not found"
        return action


@pytest.fixture
def counting_agent():
    agent = _CountingAgent(f"counting-{uuid.uuid4().hex[:6]}")
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)


@pytest.fixture
def registered():
    """Register real agents for a test, then restore whatever was there."""
    saved: dict[str, BaseAgent | None] = {}

    def register(agent: BaseAgent) -> BaseAgent:
        saved.setdefault(agent.id, agent_registry.get(agent.id))
        agent_registry.register(agent)
        return agent

    yield register
    for agent_id, previous in saved.items():
        agent_registry.unregister(agent_id)
        if previous is not None:
            agent_registry.register(previous)


async def _request(agent_id: str, params: dict | None = None):
    return await approval_workflow.create_request(
        agent_id=agent_id, action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description="Freeze checkout", reasoning="Budget exhausted", risk_level="high",
        params=params or {"service": "checkout"},
    )


async def _approve(client, request_id: str, **kwargs):
    return await client.post(f"/api/approvals/{request_id}", json={"approved": True}, **kwargs)


# --- approve runs it once ------------------------------------------------------------


async def test_approving_runs_the_action_once(client, counting_agent):
    request = await _request(counting_agent.id)

    resp = await _approve(client, request.id)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["status"] == "approved"
    assert data["execution_status"] == "executed"
    assert data["execution_result"] == "Freeze enforced on checkout"
    assert counting_agent.ran == [{"service": "checkout"}]

    again = await _approve(client, request.id)
    assert again.status_code == 409
    assert again.json()["detail"] == "Already approved"
    assert len(counting_agent.ran) == 1


async def test_two_approvals_at_once_run_it_once(counting_agent):
    request = await _request(counting_agent.id)
    decision = ApprovalDecision(approved=True, decided_by="a")

    results = await asyncio.gather(
        approval_workflow.resolve(request.id, decision),
        approval_workflow.resolve(request.id, decision),
        return_exceptions=True,
    )

    assert sum(isinstance(r, ApprovalAlreadyResolvedError) for r in results) == 1
    assert len(counting_agent.ran) == 1


async def test_rejecting_runs_nothing(client, counting_agent):
    request = await _request(counting_agent.id)
    resp = await client.post(f"/api/approvals/{request.id}", json={"approved": False, "comment": "not now"})
    data = resp.json()["data"]
    assert data["status"] == "rejected"
    assert data["execution_status"] is None
    assert counting_agent.ran == []


# --- failures are recorded, not hidden --------------------------------------------------


@pytest.mark.parametrize(("outcome", "message"), [
    ("failed", "Service not found"),
    ("raise", ACTION_FAILED_MESSAGE),
])
async def test_a_failed_run_is_recorded_on_the_request(client, counting_agent, outcome, message):
    counting_agent.outcome = outcome
    request = await _request(counting_agent.id)

    data = (await _approve(client, request.id)).json()["data"]
    assert data["status"] == "approved"
    assert data["execution_status"] == "failed"
    assert data["execution_result"] == message

    saved = await storage.get_approval(request.id)
    assert (saved.execution_status, saved.execution_result) == ("failed", message)
    assert saved.executed_at is not None


async def test_an_agent_that_isnt_running_fails_clearly(client):
    request = await _request("not-running-agent")
    data = (await _approve(client, request.id)).json()["data"]
    assert data["execution_status"] == "failed"
    assert data["execution_result"] == "not-running-agent isn't running, so the action wasn't carried out"


async def test_the_decision_is_audited(client, counting_agent):
    from agenttel_server.core.audit import audit_logger

    request = await _request(counting_agent.id)
    await _approve(client, request.id)
    entries = await audit_logger.list_entries(agent_id=counting_agent.id)
    decision = next(e for e in entries if e.status == "approved")
    assert decision.description == "Approved by admin: Freeze checkout"
    assert decision.output_data["execution_status"] == "executed"


# --- who may approve, and whose requests ----------------------------------------------------


async def test_viewers_cannot_approve_and_the_approver_is_the_signed_in_user(client, counting_agent, as_role):
    request = await _request(counting_agent.id)

    viewer = await as_role(Role.VIEWER)
    assert (await _approve(client, request.id, headers=viewer)).status_code == 403
    assert counting_agent.ran == []

    operator = await as_role(Role.OPERATOR)
    resp = await client.post(
        f"/api/approvals/{request.id}", json={"approved": True, "decided_by": "someone-else"}, headers=operator,
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["resolved_by"].startswith("u")  # the operator's username
    assert resp.json()["data"]["resolved_by"] != "someone-else"


@pytest.mark.parametrize("action_type", sorted(ADMIN_APPROVED_ACTIONS))
async def test_an_operator_cant_approve_what_only_an_admin_can_do(client, counting_agent, as_role, action_type):
    request = await approval_workflow.create_request(
        agent_id=counting_agent.id, action_id=str(uuid.uuid4()), action_type=action_type,
        description="A change", reasoning="Because", params={"service": "checkout"},
    )

    resp = await _approve(client, request.id, headers=await as_role(Role.OPERATOR))

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "forbidden_role"
    assert counting_agent.ran == []
    assert (await storage.get_approval(request.id)).status == ApprovalStatus.PENDING


async def test_an_admin_can_approve_it_and_an_operator_can_reject_it(client, counting_agent, as_role):
    async def alert_rule():
        return await approval_workflow.create_request(
            agent_id=counting_agent.id, action_id=str(uuid.uuid4()), action_type="add_notification_channel",
            description="A rule", reasoning="Because", params={"service": "checkout"},
        )

    approved = await alert_rule()
    resp = await _approve(client, approved.id, headers=await as_role(Role.ADMIN))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["approver_role"] == "admin"
    assert len(counting_agent.ran) == 1

    rejected = await alert_rule()
    resp = await client.post(f"/api/approvals/{rejected.id}", json={"approved": False}, headers=await as_role(Role.OPERATOR))
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "rejected"
    assert len(counting_agent.ran) == 1


async def test_the_listing_says_who_can_approve_each(client, counting_agent):
    await _request(counting_agent.id)
    await approval_workflow.create_request(
        agent_id=counting_agent.id, action_id=str(uuid.uuid4()), action_type="add_notification_channel", description="A rule", reasoning="Because",
    )

    rows = (await client.get("/api/approvals")).json()["data"]

    assert sorted((row["action_type"], row["approver_role"]) for row in rows) == [
        ("add_notification_channel", "admin"), ("enforce_deployment_freeze", "operator"),
    ]


async def test_another_tenant_cannot_resolve_the_request(client, counting_agent):
    request = await _request(counting_agent.id)
    other = {"X-Test-Tenant": f"test_{uuid.uuid4().hex[:8]}"}
    assert (await _approve(client, request.id, headers=other)).status_code == 404
    assert (await storage.get_approval(request.id)).status.value == "pending"
    assert counting_agent.ran == []


# --- the real agents -----------------------------------------------------------------------


async def test_error_budget_freeze_needing_approval_happens_once_approved(client, registered):
    from agenttel_server.agents.error_budget import ErrorBudgetAgent

    agent = registered(ErrorBudgetAgent())
    agent.config = AgentConfig(policy="require-approval")
    proposed = await agent.act(AgentAction(
        id=str(uuid.uuid4()), agent_id=agent.id, action_type="enforce_deployment_freeze",
        description="Freeze checkout: budget exhausted", params={"service": "checkout", "zone": "red"},
                                                         tenant_id=get_tenant_id(),
    ))
    assert proposed.status == "pending_approval"
    assert await storage.get_active_deploy_freeze("checkout") is None

    request = await storage.get_approval_by_action_id(proposed.id)
    assert request.params == {"service": "checkout", "zone": "red"}
    data = (await _approve(client, request.id)).json()["data"]

    assert data["execution_status"] == "executed", data
    assert await storage.get_active_deploy_freeze("checkout") is not None


async def test_a_tool_proposal_survives_in_the_database_and_runs_when_approved(client, registered, isolated_test_tenant):
    import agenttel_server.agents.slo.actions  # noqa: F401  (registers create_slo)
    from agenttel_server.agents.slo import SloAgent
    from agenttel_server.models.capabilities import ToolCallContext
    from agenttel_server.platform import actions

    registered(SloAgent())
    name = f"checkout-availability-{uuid.uuid4().hex[:6]}"
    proposed = await actions.execute_or_propose(
        "create_slo", "slo-agent",
        {"slo_name": name, "slo_type": "availability", "target": 0.995},
        f"Create SLO {name}", "medium", ToolCallContext(tenant_id=isolated_test_tenant), service="checkout",
    )
    assert proposed["executed"] is False
    assert name not in [s.name for s in await storage.list_slos()]

    out = await actions.approve_and_execute(proposed["action_id"], user_id="u1")
    assert out["success"] is True and out["result"]["success"] is True, out
    assert name in [s.name for s in await storage.list_slos(service_name="checkout")]

    request = await storage.get_approval_by_action_id(proposed["action_id"])
    assert (await _approve(client, request.id)).status_code == 409  # already approved through the gate
    assert (await actions.approve_and_execute(proposed["action_id"]))["success"] is False


async def test_rejecting_a_tool_proposal_runs_nothing(isolated_test_tenant):
    import agenttel_server.agents.slo.actions  # noqa: F401
    from agenttel_server.models.capabilities import ToolCallContext
    from agenttel_server.platform import actions

    name = f"never-{uuid.uuid4().hex[:6]}"
    proposed = await actions.execute_or_propose(
        "create_slo", "slo-agent", {"slo_name": name, "slo_type": "availability", "target": 0.99},
        "Create SLO", "medium", ToolCallContext(tenant_id=isolated_test_tenant), service="checkout",
    )
    out = await actions.reject_action(proposed["action_id"], reason="not now")
    assert out["success"] is True
    assert (await storage.get_approval_by_action_id(proposed["action_id"])).status.value == "rejected"
    assert name not in [s.name for s in await storage.list_slos()]


async def test_a_plugin_says_which_of_its_actions_only_an_admin_approves(client, counting_agent, monkeypatch):
    monkeypatch.setattr(approval_models, "_plugin_admin_approved", set())
    request = await approval_workflow.create_request(
        agent_id=counting_agent.id, action_id=str(uuid.uuid4()), action_type="open_ticket", description="A ticket", reasoning="Because",
    )
    assert request.approver_role == "operator"

    approval_models.register_admin_approved_actions(["open_ticket"])

    assert request.approver_role == "admin"
