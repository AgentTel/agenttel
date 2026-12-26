"""A freeze request is raised on a red zone alone, closes past the margin lifting uses, and says so.

    budgets' zone red, for the sustained cycles ─▶ a request, whatever an LLM said about other zones
    zone not red and over freeze_lift_threshold ─▶ close_freeze_request ─▶ expired, "budget recovered"
    a person's edit, or the agent's adjust       ─▶ expired, "SLO changed"

Each closing writes one row, and the row that said it was asked stays.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.coordinator import AgentMessage
from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.slo.actions import adjust_slo_target
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.audit_labels import action_label
from agenttel_server.platform.gate_scope import in_the_gate

SERVICE = "checkout"


def _no_llm(*_a, **_k):
    raise RuntimeError("no LLM here")


def _agent(policy: str = "require-approval") -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy=policy)
    return agent


async def _slo() -> SloDefinition:
    slo = SloDefinition(id=str(uuid.uuid4()), name=f"{SERVICE} availability", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    return slo


async def _left(slo: SloDefinition, remaining: float) -> None:
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=0.5, bad=(1 - remaining) * 100, total=100_000.0, allowed_bad=100.0))


async def _freeze_request(service: str = SERVICE, **params) -> str:
    approval = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description="d", reasoning="r", params={"service": service, "budget_remaining": 0.05, "burn_rate": 5.0, **params}, risk_level="high",
    )
    await storage.save_approval(approval)
    return approval.id


async def _rows() -> list:
    return (await storage.query_audit_entries(AuditQuery(action_types=("close_freeze_request",)), limit=20)).entries


async def _requests(status: str | None = None) -> list[ApprovalRequest]:
    found = await storage.list_approvals(status=status) if status else await storage.list_approvals()
    return [a for a in found if a.action_type == "enforce_deployment_freeze"]


async def _cycle(agent: ErrorBudgetAgent) -> None:
    agent._last_fingerprint_by_tenant.clear()
    await agent.run_cycle()


@pytest.fixture
def needs_freeze_llm(monkeypatch):
    """An LLM that wants a freeze, whatever the zone: the prompt allows for tightening at yellow."""
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(content=json.dumps({"service_assessments": [{
        "service": SERVICE, "zone": "orange", "avg_budget_remaining": 0.25, "min_budget_remaining": 0.25, "avg_burn_rate": 0.5, "max_burn_rate": 0.5,
        "needs_freeze": True, "can_lift_freeze": False, "deployment_recommendation": "tighten", "reasoning": "looks bad",
    }]}), model="m", usage={"input_tokens": 1, "output_tokens": 1}))
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    return llm


async def test_an_llm_wanting_a_freeze_off_red_raises_nothing(needs_freeze_llm, memory_telemetry_store):
    slo = await _slo()
    await _left(slo, 0.25)
    agent = _agent()

    for _ in range(10):
        await _cycle(agent)

    assert needs_freeze_llm.analyze.called  # it was asked, and it did say so
    assert await _requests() == []
    assert await _rows() == []


async def test_an_llm_wanting_one_on_red_still_gets_it(needs_freeze_llm, memory_telemetry_store):
    slo = await _slo()
    await _left(slo, 0.05)
    agent = _agent()

    for _ in range(4):
        await _cycle(agent)

    assert len(await _requests("pending")) == 1


async def test_a_budget_hovering_around_the_red_line_asks_once(memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    agent = _agent()

    for left in [0.095, 0.095, 0.105, 0.095, 0.105, 0.095, 0.095, 0.105, 0.095, 0.105, 0.095, 0.105]:
        await _left(slo, left)
        await _cycle(agent)

    [request] = await _requests()
    assert request.status.value == "pending"
    assert await _rows() == []


@pytest.mark.parametrize(("left", "closes"), [(0.15, False), (0.1501, True), (0.5, True)])
async def test_recovery_closes_only_past_the_lift_threshold(left, closes, memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    await _left(slo, left)
    request = await _freeze_request()

    await _cycle(_agent())

    assert (await storage.get_approval(request)).status.value == ("expired" if closes else "pending")
    assert len(await _rows()) == (1 if closes else 0)


async def test_recovery_writes_its_row_and_leaves_the_asked_row(memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    await _left(slo, 0.05)
    agent = _agent()
    await _cycle(agent)
    await _cycle(agent)
    [request] = await _requests("pending")
    asked = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=5)).entries
    assert [row.status for row in asked] == ["pending_approval"]

    await _left(slo, 0.5)
    await _cycle(agent)
    await _cycle(agent)  # nothing more to close: no second row

    [row] = await _rows()
    assert (row.status, row.agent_id, row.service) == ("executed", "error-budget-agent", SERVICE)
    assert row.input_data == {"service": SERVICE, "approval_id": request.id, "slo_id": slo.id}  # the request's SLO
    assert row.output_data == {"approval_id": request.id, "closed_reason": "budget recovered"}
    assert row.description == f"Closed the freeze request on {SERVICE}: budget recovered"
    assert action_label("close_freeze_request") == "Closed a freeze request"
    again = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=5)).entries
    assert [(a.id, a.status) for a in again] == [(a.id, a.status) for a in asked]


async def test_a_persons_edit_writes_its_row_as_theirs(client, memory_telemetry_store):
    slo = await _slo()
    await _left(slo, 0.05)
    request = await _freeze_request()
    other = await _freeze_request("another")

    assert (await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "too tight for now"})).status_code == 200

    [row] = await _rows()
    assert (row.status, row.service, row.agent_id) == ("executed", SERVICE, "error-budget-agent")
    assert row.output_data == {"approval_id": request, "closed_reason": "SLO changed"}
    assert row.actor_kind == "person"
    assert (await storage.get_approval(other)).status.value == "pending"


async def test_the_agents_adjust_writes_its_row(memory_telemetry_store):
    slo = await _slo()
    request = await _freeze_request()

    with in_the_gate("slo-agent"):
        answer = await adjust_slo_target(
            {"slo_id": slo.id, "new_target": 0.99}, ToolCallContext(tenant_id="ignored", caller_agent_id="slo-agent"), SERVICE,
        )

    assert answer["success"] is True
    [row] = await _rows()
    assert (row.status, row.service) == ("executed", SERVICE)
    assert row.output_data == {"approval_id": request, "closed_reason": "SLO changed"}


async def test_an_edit_with_nothing_waiting_writes_no_row(client, memory_telemetry_store):
    slo = await _slo()
    await _left(slo, 0.5)
    await _freeze_request(budget_remaining=None)  # a person's own request, resting on no budget

    assert (await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "too tight for now"})).status_code == 200

    assert await _rows() == []


async def test_under_record_only_nothing_closes_and_it_says_it_would_have_once(memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    await _left(slo, 0.5)
    request = await _freeze_request()
    agent = _agent("record-only")

    for _ in range(3):
        await _cycle(agent)

    assert (await storage.get_approval(request)).status.value == "pending"
    [row] = await _rows()
    assert row.status == "skipped"
    assert row.input_data["approval_id"] == request and row.input_data["closed_reason"] == "budget recovered"


async def test_an_llm_with_no_assessments_counts_as_no_answer(memory_telemetry_store, monkeypatch):
    """A red service gets its freeze from the heuristics."""
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(
        content=json.dumps({"service_assessments": [], "overall_summary": "nothing to add"}), model="m", usage={"input_tokens": 1, "output_tokens": 1},
    ))
    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    slo = await _slo()
    await _left(slo, 0.05)
    agent = _agent()

    for _ in range(3):
        await _cycle(agent)

    assert llm.analyze.called
    assert len(await _requests("pending")) == 1


async def test_a_real_regression_gets_its_warning_with_no_assessments_at_all(memory_telemetry_store):
    actions = await _agent().decide({
        "service_assessments": [],
        "service_zones": {SERVICE: {"zone": "orange", "budget_remaining": 0.2}},
        "deploy_correlations": [{
            "is_likely_cause": True, "deploy_service": SERVICE, "deploy_version": "2", "deployed_at": "t",
            "correlation_confidence": 0.9, "burn_rate_change": 4.0, "burn_rate_before": 1.0, "burn_rate_after": 5.0,
        }],
    })

    [warning] = [a for a in actions if a.action_type == "budget_warning"]
    assert (warning.params["service"], warning.params["zone"], warning.params["budget_remaining"]) == (SERVICE, "orange", 0.2)


@pytest.mark.parametrize(("hours", "reason"), [
    (43.2, "Budget at 86.9%. checkout availability: Runs out in 1.8 days at the current burn"),
    (480.0, "Budget healthy at 86.9% -- deploy freely"),
])
async def test_the_deploy_check_doesnt_say_deploy_freely_while_its_forecast_is_critical(hours, reason, memory_telemetry_store):
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.869, burn_rate=15.0, exhaustion_hours=hours, bad=13.1, total=100_000.0, allowed_bad=100.0,
        firing_alert={"severity": "critical", "long_burn_rate": 15.0},
    ))
    agent = _agent()

    answer = await agent._handle_can_deploy(AgentMessage(from_agent="t", to_agent=agent.id, query="can_deploy", params={"service": SERVICE}))

    assert (answer["reason"], answer["can_deploy"], answer["zone"]) == (reason, True, "green")


async def test_under_record_only_a_hovering_budget_says_it_would_have_frozen_once(memory_telemetry_store, monkeypatch):
    """What acting would do: 1 request. It wrote 4, so the record read as four times what would happen."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    agent = _agent("record-only")

    for left in [0.095, 0.095, 0.105] * 4:
        await _left(slo, left)
        await _cycle(agent)

    rows = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=20)).entries
    assert [row.status for row in rows] == ["skipped"]


async def test_under_record_only_a_real_recovery_starts_a_new_episode(memory_telemetry_store, monkeypatch):
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    agent = _agent("record-only")

    for left in [0.05, 0.05, 0.5, 0.05, 0.05]:
        await _left(slo, left)
        await _cycle(agent)

    rows = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=20)).entries
    assert len(rows) == 2


async def test_an_ask_that_closes_still_counts_as_asked_in_the_audit_summary(client, memory_telemetry_store, monkeypatch):
    """It read as if the agent had never asked, while GET /api/audit showed both rows."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    slo = await _slo()
    await _left(slo, 0.05)
    agent = _agent()
    await _cycle(agent)
    await _cycle(agent)

    async def asked() -> dict:
        groups = (await client.get("/api/audit/summary")).json()["data"]
        [group] = [g for g in groups if "enforce_deployment_freeze" in g["action_types"]]
        return group["approvals"]

    assert await asked() == {"asked": 1, "approved": 0, "rejected": 0, "waiting_now": 1, "closed": 0}

    await _left(slo, 0.5)
    await _cycle(agent)

    assert await asked() == {"asked": 1, "approved": 0, "rejected": 0, "waiting_now": 0, "closed": 1}
