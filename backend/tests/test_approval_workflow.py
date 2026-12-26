"""Approval workflow tests — create/approve/reject/not-found."""

from __future__ import annotations

import pytest

from agenttel_server.core.approval import approval_workflow
from agenttel_server.models.approval import ApprovalDecision, ApprovalStatus, AskedAbout
from agenttel_server.platform import approval as approval_module
from agenttel_server.platform.notifications import IN_APP, notification_service

# ---------------------------------------------------------------------------
# Create approval request
# ---------------------------------------------------------------------------


async def test_create_approval_request():
    request = await approval_workflow.create_request(
        agent_id="responder-agent",
        action_id="action-1",
        action_type="rotate_keys",
        description="Rotate payment-service's signing keys",
        reasoning="A signing key was exposed",
        risk_level="high",
    )

    assert request.id is not None
    assert request.agent_id == "responder-agent"
    assert request.action_type == "rotate_keys"
    assert request.status == ApprovalStatus.PENDING
    assert request.risk_level == "high"
    assert request.resolved_at is None
    assert request.resolved_by is None


@pytest.fixture
def notices(monkeypatch):
    """The notices approval requests send, (title, body) each, as the bell has them."""
    sent: list[tuple[str, str]] = []

    async def send_alert(alert, *, recipient, event_type, every_channel=False):
        notice = alert.owed(IN_APP)
        assert (recipient, event_type, every_channel, notice.link) == ("approvers", "approval", True, "/decisions")
        sent.append((notice.subject, notice.body))

    monkeypatch.setattr(notification_service, "send_alert", send_alert)
    return sent


@pytest.fixture
def built_in(monkeypatch):
    """The SLO and Error Budget agents registered, as at startup, under require-approval with no LLM."""
    from agenttel_server.agents.error_budget import agent as eb_module
    from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
    from agenttel_server.agents.registry import agent_registry
    from agenttel_server.agents.slo import agent as slo_module
    from agenttel_server.agents.slo.agent import SloAgent
    from agenttel_server.models.agent import AgentConfig, AgentStatus

    def no_llm(*_a, **_k):
        raise RuntimeError("no LLM here")

    monkeypatch.setattr(eb_module, "get_provider_for_scope", no_llm)
    monkeypatch.setattr(slo_module, "get_provider_for_scope", no_llm)
    agents = {"slo": SloAgent(), "error_budget": ErrorBudgetAgent()}
    before = {a.id: agent_registry.get(a.id) for a in agents.values()}
    for agent in agents.values():
        agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")
        agent_registry.register(agent)
    yield agents
    for agent_id, previous in before.items():
        agent_registry.unregister(agent_id)
        if previous is not None:
            agent_registry.register(previous)


def _action(agent, action_type: str, description: str):
    from agenttel_server.models.agent import AgentAction
    from agenttel_server.platform.context import get_tenant_id

    return AgentAction(
        id=f"action-{action_type}", agent_id=agent.id, action_type=action_type, description=description,
        params={"service": "checkout"}, tenant_id=get_tenant_id(),
    )


async def test_the_notice_is_the_requests_own_words_and_who_asks(built_in, notices):
    from agenttel_server.data.storage import storage

    await storage.start_deploy_freeze("checkout", reason="r", started_by="u-ops")  # an override asks only while one is on
    await built_in["error_budget"].act(_action(built_in["error_budget"], "override_deployment_freeze", "Override the freeze on checkout"))
    await built_in["slo"].act(_action(built_in["slo"], "create_slo", "Create an availability SLO for checkout POST /payments"))

    assert notices == [
        ("Override the freeze on checkout", "The Error Budget agent is asking for your approval. Risk: high."),
        ("Create an availability SLO for checkout POST /payments", "The SLO agent is asking for your approval. Risk: medium."),
    ]


@pytest.mark.parametrize("description", [
    "Lift the deployment freeze on checkout?",
    "Freeze checkout now!",
    "Lift deploy freeze on checkout: the release is out.",
    "Rotate payment-service's signing keys",
])
async def test_the_title_is_the_description_as_it_ends(built_in, notices, description):
    """As the card in Decisions has it: no stop added, none taken away."""
    await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id="action-1", action_type="lift_deploy_freeze",
        description=description, reasoning="r", risk_level="high",
    )

    assert notices == [(description, "The Error Budget agent is asking for your approval. Risk: high.")]


@pytest.mark.parametrize("person,who", [("priya", "priya"), ("user", "Someone")])
async def test_a_persons_tool_request_says_they_ask(built_in, notices, isolated_test_tenant, person, who):
    """By the name the audit log's Who column gives them: a username, or "Someone" for the id the API
    wrote before it recorded who. No "The" before a person's name."""
    import agenttel_server.agents.slo.actions  # noqa: F401  (registers create_slo)
    from agenttel_server.models.capabilities import ToolCallContext
    from agenttel_server.platform import actions

    await actions.execute_or_propose(
        "create_slo", "slo-agent", {"slo_name": "checkout-availability", "slo_type": "availability", "target": 0.995},
        "Create SLO checkout-availability", "medium", ToolCallContext(tenant_id=isolated_test_tenant, person=person),
        service="checkout",
    )

    assert notices == [("Create SLO checkout-availability", f"{who} is asking for your approval. Risk: medium.")]


async def test_a_lift_a_person_asks_for_through_the_tool_says_they_ask(built_in, notices, isolated_test_tenant):
    """The Error Budget agent's lift tool, as the chat calls it for priya; the agent's own ask says the agent asks."""
    from agenttel_server.agents.error_budget.tools import (
        DeployFreezeInput,
        _tool_lift_deploy_freeze,
    )
    from agenttel_server.data.storage import storage
    from agenttel_server.models.capabilities import ToolCallContext

    for service in ("checkout", "search"):  # the tool asks only while a freeze is on
        await storage.start_deploy_freeze(service, reason="r", started_by="u-ops")
    await _tool_lift_deploy_freeze(
        DeployFreezeInput(service="checkout", reason="the release is out"), ToolCallContext(tenant_id=isolated_test_tenant, person="priya"),
    )
    await _tool_lift_deploy_freeze(
        DeployFreezeInput(service="search", reason="the release is out"),
        ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="error-budget-agent"),
    )

    assert notices == [
        ("Lift deploy freeze on checkout: the release is out", "priya is asking for your approval. Risk: medium."),
        ("Lift deploy freeze on search: the release is out", "The Error Budget agent is asking for your approval. Risk: medium."),
    ]


async def test_an_agent_that_isnt_registered_is_named_from_its_id(notices):
    await approval_workflow.create_request(
        agent_id="inventory-agent", action_id="action-1", action_type="reorder_stock",
        description="Reorder stock for inventory", reasoning="r", risk_level="low",
    )

    assert notices == [("Reorder stock for inventory", "The Inventory agent is asking for your approval. Risk: low.")]
    [(title, body)] = notices
    assert "reorder_stock" not in title + body and "[" not in title + body


@pytest.mark.parametrize("answer", ["raises", "no-slo-id", "a-bare-id"])
async def test_a_request_is_saved_keeping_no_slo_when_its_agents_ask_slo_fails(notices, caplog, answer):
    """What an agent says its ask is about (BaseAgent.ask_slo, registered with its executor) is read as it asks. A
    plugin's that raises, or gives anything but an AskedAbout, as a bare SLO id, keeps neither an SLO nor a freeze:
    the request is saved all the same, with its params as they were, the approvers are told, and the failure is
    logged."""
    from agenttel_server.data.storage import storage

    async def run(action):
        return action

    async def ask_slo(_action_type, _params):
        if answer == "raises":
            raise ConnectionError("postgres down")
        return 42 if answer == "no-slo-id" else "slo-1"

    approval_module.register_executor("inventory-agent", run, ask_slo=ask_slo)
    try:
        request = await approval_workflow.create_request(
            agent_id="inventory-agent", action_id="action-1", action_type="reorder_stock",
            description="Reorder stock for inventory", reasoning="r", risk_level="low", params={"service": "inventory"},
        )
    finally:
        approval_module.unregister_executor("inventory-agent")

    saved = await storage.get_approval(request.id)
    assert (saved.status, saved.params, saved.ask_slo_id, saved.ask_freeze_id) == (
        ApprovalStatus.PENDING, {"service": "inventory"}, None, None,
    )
    assert notices == [("Reorder stock for inventory", "The Inventory agent is asking for your approval. Risk: low.")]
    assert "(reorder_stock)" in caplog.text and "it keeps none" in caplog.text


@pytest.mark.parametrize(("answer", "kept"), [
    (AskedAbout(slo_id="slo-1", freeze_id="freeze-1"), ("slo-1", "freeze-1")),
    (AskedAbout(slo_id="", freeze_id="freeze-1"), (None, "freeze-1")),
    (None, (None, None)),
])
async def test_a_request_keeps_what_its_agent_says_its_ask_is_about(answer, kept):
    """What an agent's ask_slo gives, read once as it asks: the request keeps the SLO and the freeze, both from that
    one read, beside its params, which stay as they were. A blank id is none."""
    from agenttel_server.data.storage import storage

    async def run(action):
        return action

    async def ask_slo(_action_type, _params):
        return answer

    approval_module.register_executor("inventory-agent", run, ask_slo=ask_slo)
    try:
        request = await approval_workflow.create_request(
            agent_id="inventory-agent", action_id="action-1", action_type="reorder_stock",
            description="Reorder stock for inventory", reasoning="r", risk_level="low", params={"service": "inventory"},
        )
    finally:
        approval_module.unregister_executor("inventory-agent")

    saved = await storage.get_approval(request.id)
    assert (saved.ask_slo_id, saved.ask_freeze_id, saved.params) == (*kept, {"service": "inventory"})


async def test_a_request_whose_params_name_an_slo_still_keeps_the_freeze_its_ask_is_about():
    """Params that name an SLO name the request's, so it keeps no other beside them; the freeze its ask is about is
    kept all the same, read once as it asks: what an approval lifts doesn't hang on how the ask was named."""
    from agenttel_server.data.storage import storage

    async def run(action):
        return action

    asked: list[dict[str, object]] = []

    async def ask_slo(_action_type, params):
        asked.append(dict(params))
        return AskedAbout(slo_id="slo-2", freeze_id="freeze-1")

    params = {"service": "inventory", "slo_id": "slo-1"}
    approval_module.register_executor("inventory-agent", run, ask_slo=ask_slo)
    try:
        request = await approval_workflow.create_request(
            agent_id="inventory-agent", action_id="action-1", action_type="override_deployment_freeze",
            description="Override freeze for inventory", reasoning="r", params=params,
        )
    finally:
        approval_module.unregister_executor("inventory-agent")

    saved = await storage.get_approval(request.id)
    assert (saved.ask_slo_id, saved.ask_freeze_id, saved.params, asked) == (None, "freeze-1", params, [params])


async def test_created_request_in_pending_list():
    request = await approval_workflow.create_request(
        agent_id="slo-agent",
        action_id="action-2",
        action_type="modify_config",
        description="Update SLO target",
        reasoning="Baseline shifted",
    )

    pending = await approval_workflow.list_pending()
    ids = [r.id for r in pending]
    assert request.id in ids


async def test_created_request_in_all_list():
    request = await approval_workflow.create_request(
        agent_id="slo-agent",
        action_id="action-3",
        action_type="reorder_stock",
        description="Reorder stock",
        reasoning="Capacity needed",
    )

    all_requests = await approval_workflow.list_all()
    ids = [r.id for r in all_requests]
    assert request.id in ids


# ---------------------------------------------------------------------------
# Resolve as approved
# ---------------------------------------------------------------------------


async def test_approve_request():
    request = await approval_workflow.create_request(
        agent_id="responder-agent",
        action_id="action-approve",
        action_type="rotate_keys",
        description="Rotate keys",
        reasoning="Critical",
    )

    resolved = await approval_workflow.resolve(
        request.id,
        ApprovalDecision(approved=True, decided_by="admin", comment="LGTM"),
    )

    assert resolved is not None
    assert resolved.status == ApprovalStatus.APPROVED
    assert resolved.resolved_by == "admin"
    assert resolved.resolved_at is not None


async def test_approved_removed_from_pending():
    request = await approval_workflow.create_request(
        agent_id="slo-agent",
        action_id="action-pend-1",
        action_type="modify_config",
        description="Test",
        reasoning="Test",
    )

    await approval_workflow.resolve(
        request.id,
        ApprovalDecision(approved=True, decided_by="user"),
    )

    pending = await approval_workflow.list_pending()
    ids = [r.id for r in pending]
    assert request.id not in ids


async def test_approved_still_in_all_list():
    request = await approval_workflow.create_request(
        agent_id="slo-agent",
        action_id="action-all-1",
        action_type="modify_config",
        description="Test",
        reasoning="Test",
    )

    await approval_workflow.resolve(
        request.id,
        ApprovalDecision(approved=True, decided_by="user"),
    )

    all_requests = await approval_workflow.list_all()
    ids = [r.id for r in all_requests]
    assert request.id in ids


# ---------------------------------------------------------------------------
# Resolve as rejected
# ---------------------------------------------------------------------------


async def test_reject_request():
    request = await approval_workflow.create_request(
        agent_id="responder-agent",
        action_id="action-reject",
        action_type="rotate_keys",
        description="Rotate keys",
        reasoning="Maybe needed",
    )

    resolved = await approval_workflow.resolve(
        request.id,
        ApprovalDecision(approved=False, decided_by="reviewer", comment="Not now"),
    )

    assert resolved is not None
    assert resolved.status == ApprovalStatus.REJECTED
    assert resolved.resolved_by == "reviewer"
    assert resolved.resolved_at is not None


async def test_rejected_removed_from_pending():
    request = await approval_workflow.create_request(
        agent_id="slo-agent",
        action_id="action-pend-2",
        action_type="reorder_stock",
        description="Reorder",
        reasoning="Needed",
    )

    await approval_workflow.resolve(
        request.id,
        ApprovalDecision(approved=False, decided_by="user"),
    )

    pending = await approval_workflow.list_pending()
    ids = [r.id for r in pending]
    assert request.id not in ids


# ---------------------------------------------------------------------------
# Non-existent approval
# ---------------------------------------------------------------------------


async def test_resolve_nonexistent_returns_none():
    result = await approval_workflow.resolve(
        "nonexistent-id",
        ApprovalDecision(approved=True, decided_by="user"),
    )
    assert result is None


# ---------------------------------------------------------------------------
# Multiple pending requests
# ---------------------------------------------------------------------------


async def test_multiple_pending_requests():
    req1 = await approval_workflow.create_request(
        agent_id="agent-1",
        action_id="a1",
        action_type="rotate_keys",
        description="Rotate keys for svc A",
        reasoning="Exposed",
    )
    req2 = await approval_workflow.create_request(
        agent_id="agent-2",
        action_id="a2",
        action_type="reorder_stock",
        description="Reorder stock for svc B",
        reasoning="Load",
    )

    pending = await approval_workflow.list_pending()
    ids = [r.id for r in pending]
    assert req1.id in ids
    assert req2.id in ids

    # Approve one
    await approval_workflow.resolve(
        req1.id,
        ApprovalDecision(approved=True, decided_by="admin"),
    )

    pending_after = await approval_workflow.list_pending()
    ids_after = [r.id for r in pending_after]
    assert req1.id not in ids_after
    assert req2.id in ids_after
