"""An approved request whose run ends with no outcome saved is marked "unknown", never run again.

    resolve: pending → approved in one UPDATE (commits at once)
       └─▶ the agent's executor runs the action ─▶ record_approval_execution
    cancelled in between ──────────────────────────▶ marked unknown there and then (where it can be)
    killed in between, or the outcome write failed ─▶ the approval sweep, once the request was approved
                                                      longer ago than APPROVAL_OUTCOME_UNKNOWN_MINUTES,
                                                      marks it unknown, with a row and an event

An unknown outcome may have happened or not, so nothing runs it again; Decisions says so, and the Error
Budget agent may ask anew.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.error_budget.service_budgets import ask_stands
from agenttel_server.agents.registry import agent_registry
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import ApprovalDecision, ApprovalStatus
from agenttel_server.platform import approval_delivery
from agenttel_server.platform.approval import ApprovalAlreadyResolvedError, approval_workflow
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.ws.events import event_bus

UNKNOWN_RESULT = "Approved, but AgentTel couldn't confirm the action ran. Check before asking again."


class _Agent(BaseAgent):
    """Runs an approved action as told: "cancel" (its task is cancelled mid-run), "slow" (still running when it's
    cancelled from outside), "raise" (it fails) or "run"."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(agent_id=agent_id, name="Interrupted", description="Test agent", runtime=MagicMock())
        self.mode = "run"
        self.ran = 0
        self.started = asyncio.Event()

    async def observe(self):
        return {}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action

    async def execute(self, action: AgentAction) -> AgentAction:
        self.started.set()
        if self.mode == "cancel":
            raise asyncio.CancelledError()
        if self.mode == "slow":
            await asyncio.sleep(30)
        if self.mode == "raise":
            raise RuntimeError("the freeze didn't save")
        self.ran += 1
        action.status = "executed"
        action.result = "Freeze recorded on checkout"
        return action


@pytest.fixture
def agent():
    a = _Agent(f"interrupted-{uuid.uuid4().hex}")
    agent_registry.register(a)
    yield a
    agent_registry.unregister(a.id)


async def _request(agent_id: str, action_type: str = "enforce_deployment_freeze"):
    return await approval_workflow.create_request(
        agent_id=agent_id, action_id=str(uuid.uuid4()), action_type=action_type,
        description="Freeze checkout", reasoning="Budget exhausted", risk_level="high",
        params={"service": "checkout", "freeze_id": "f1"},
    )


async def _approve(request_id: str):
    return await approval_workflow.resolve(request_id, ApprovalDecision(approved=True, decided_by="priya"))


async def _stuck(agent: _Agent, monkeypatch) -> str:
    """A request approved and run, whose outcome write failed: approved, with no outcome."""
    request = await _request(agent.id)

    async def lost(*args, **kwargs):
        raise ConnectionError("pool: connection lost")

    with monkeypatch.context() as down:
        down.setattr(storage, "record_approval_execution", lost)
        with pytest.raises(ConnectionError):
            await _approve(request.id)
    saved = await storage.get_approval(request.id)
    assert (saved.status, saved.execution_status, agent.ran) == (ApprovalStatus.APPROVED, None, 1)
    return request.id


async def _approved_ago(approval_id: str, ago: timedelta) -> None:
    await storage.db.execute(
        "UPDATE approvals SET resolved_at = ? WHERE tenant_id = ? AND id = ?",
        ((datetime.now(timezone.utc) - ago).isoformat(), get_tenant_id(), approval_id),
    )


async def _sweep(monkeypatch, *tenants: str) -> None:
    """The worker's approval sweep, over these tenants only."""
    with monkeypatch.context() as only:
        async def these() -> list[str]:
            return list(tenants)

        only.setattr(storage, "list_active_tenant_ids", these)
        await approval_delivery.sweep_once()


async def test_a_cancelled_run_is_marked_unknown_and_the_api_says_so(client, agent):
    agent.mode = "cancel"
    request = await _request(agent.id)
    with pytest.raises(asyncio.CancelledError):
        await _approve(request.id)

    listed = (await client.get("/api/approvals", params={"status": "approved"})).json()["data"]
    shown = next(a for a in listed if a["id"] == request.id)
    assert (shown["status"], shown["execution_status"]) == ("approved", "unknown")
    assert shown["execution_result"] == UNKNOWN_RESULT
    assert shown["executed_at"] is None  # it's not known to have run, so not when
    # Still nobody can approve it again: it was approved once
    with pytest.raises(ApprovalAlreadyResolvedError):
        await _approve(request.id)


async def test_resolve_cancelled_from_outside_mid_run_is_marked_unknown(client, agent):
    agent.mode = "slow"
    request = await _request(agent.id)
    task = asyncio.create_task(_approve(request.id))
    await asyncio.wait_for(agent.started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    saved = await storage.get_approval(request.id)
    assert (saved.status, saved.execution_status) == (ApprovalStatus.APPROVED, "unknown")
    assert agent.ran == 0


async def test_the_sweep_marks_a_run_whose_outcome_was_never_saved_and_never_runs_it_again(agent, monkeypatch):
    approval_id = await _stuck(agent, monkeypatch)
    published: list[tuple[str, dict]] = []
    publish = event_bus.publish

    async def seen(event_type, data, *args, **kwargs):
        published.append((event_type, data))
        return await publish(event_type, data, *args, **kwargs)

    monkeypatch.setattr(event_bus, "publish", seen)
    await _approved_ago(approval_id, timedelta(minutes=11))
    await _sweep(monkeypatch, get_tenant_id())

    saved = await storage.get_approval(approval_id)
    assert (saved.status, saved.execution_status, saved.execution_result) == (
        ApprovalStatus.APPROVED, "unknown", UNKNOWN_RESULT,
    )
    assert saved.executed_at is None
    assert agent.ran == 1  # it may have happened: it's never run a second time

    rows = [e for e in await storage.list_audit_entries(agent_id=agent.id, limit=50) if e.action_type == "approval_outcome_unknown"]
    assert len(rows) == 1
    assert rows[0].output_data["approval_id"] == approval_id
    assert rows[0].output_data["execution_status"] == "unknown"
    assert rows[0].service == "checkout"
    assert ("approval_resolved", {
        "approval_id": approval_id, "status": "approved", "decided_by": None,
        "action_type": "enforce_deployment_freeze", "execution_status": "unknown",
    }) in published

    # A second sweep finds nothing more to mark
    await _sweep(monkeypatch, get_tenant_id())
    rows_after = [e for e in await storage.list_audit_entries(agent_id=agent.id, limit=50) if e.action_type == "approval_outcome_unknown"]
    assert len(rows_after) == 1


async def test_the_sweep_leaves_a_run_still_inside_its_window(agent, monkeypatch):
    approval_id = await _stuck(agent, monkeypatch)
    await _approved_ago(approval_id, timedelta(minutes=5))
    await _sweep(monkeypatch, get_tenant_id())
    assert (await storage.get_approval(approval_id)).execution_status is None  # 10 minutes by default

    monkeypatch.setattr(settings, "approval_outcome_unknown_minutes", 3.0)
    await _sweep(monkeypatch, get_tenant_id())
    assert (await storage.get_approval(approval_id)).execution_status == "unknown"


async def test_the_sweep_leaves_what_was_approved_before_approving_ran_anything(agent, monkeypatch):
    """Approving ran nothing before 21 Oct 2026, so requests approved then never had an outcome to save."""
    approval_id = await _stuck(agent, monkeypatch)
    await storage.db.execute(
        "UPDATE approvals SET resolved_at = ? WHERE tenant_id = ? AND id = ?",
        (datetime(2026, 10, 1, tzinfo=timezone.utc).isoformat(), get_tenant_id(), approval_id),
    )
    await _sweep(monkeypatch, get_tenant_id())
    assert (await storage.get_approval(approval_id)).execution_status is None


async def test_the_sweep_marks_each_tenant_only_in_its_own_pass(agent, monkeypatch, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    stuck: dict[str, str] = {}
    for tenant in (first, second):
        set_tenant_id(tenant)
        agent.ran = 0
        stuck[tenant] = await _stuck(agent, monkeypatch)
        await _approved_ago(stuck[tenant], timedelta(minutes=11))

    set_tenant_id(first)
    await _sweep(monkeypatch, first)
    assert (await storage.get_approval(stuck[first])).execution_status == "unknown"
    set_tenant_id(second)
    assert (await storage.get_approval(stuck[second])).execution_status is None

    await _sweep(monkeypatch, second)
    set_tenant_id(second)
    assert (await storage.get_approval(stuck[second])).execution_status == "unknown"
    set_tenant_id(isolated_test_tenant)


async def test_the_sweep_marks_outcomes_when_sending_requests_again_fails(agent, monkeypatch):
    approval_id = await _stuck(agent, monkeypatch)
    await _approved_ago(approval_id, timedelta(minutes=11))

    async def down() -> None:
        raise RuntimeError("channels down")

    monkeypatch.setattr(approval_delivery, "send_owed", down)
    await _sweep(monkeypatch, get_tenant_id())
    assert (await storage.get_approval(approval_id)).execution_status == "unknown"


async def test_the_error_budget_agent_asks_again_after_a_lift_whose_outcome_is_unknown(agent):
    agent.mode = "cancel"
    request = await _request(agent.id, action_type="lift_deploy_freeze")
    with pytest.raises(asyncio.CancelledError):
        await _approve(request.id)
    saved = await storage.get_approval(request.id)
    assert saved.execution_status == "unknown"
    assert not ask_stands(saved)


async def test_the_sweep_never_overwrites_a_saved_outcome(agent, monkeypatch):
    """Only an approved request with no outcome is marked: one that ran, one that failed and one rejected keep theirs,
    however long ago they were decided."""
    ran = await _request(agent.id)
    await _approve(ran.id)
    no_run = await _request(agent.id)
    agent.mode = "raise"
    await _approve(no_run.id)
    rejected = await _request(agent.id)
    await approval_workflow.resolve(rejected.id, ApprovalDecision(approved=False, decided_by="priya"))
    for request in (ran, no_run, rejected):
        await _approved_ago(request.id, timedelta(days=1))

    await _sweep(monkeypatch, get_tenant_id())

    assert (await storage.get_approval(ran.id)).execution_status == "executed"
    assert (await storage.get_approval(no_run.id)).execution_status == "failed"
    assert (await storage.get_approval(rejected.id)).execution_status is None
    rows = await storage.list_audit_entries(agent_id=agent.id, limit=50)
    assert not [e for e in rows if e.action_type == "approval_outcome_unknown"]


async def test_a_cancel_once_the_outcome_is_saved_keeps_the_outcome(agent, monkeypatch):
    """Cancelled after its outcome's write landed, as when the cancel comes while the write's answer is on its way:
    the saved outcome stands, and nothing says it's unknown."""
    request = await _request(agent.id)
    record = storage.record_approval_execution

    async def saved_then_cancelled(*args, **kwargs):
        await record(*args, **kwargs)
        raise asyncio.CancelledError()

    with monkeypatch.context() as late:
        late.setattr(storage, "record_approval_execution", saved_then_cancelled)
        with pytest.raises(asyncio.CancelledError):
            await _approve(request.id)

    saved = await storage.get_approval(request.id)
    assert (saved.status, saved.execution_status, agent.ran) == (ApprovalStatus.APPROVED, "executed", 1)
    rows = await storage.list_audit_entries(agent_id=agent.id, limit=50)
    assert not [e for e in rows if e.action_type == "approval_outcome_unknown"]


async def test_what_resolve_returns_holds_its_outcome_as_the_enum(agent):
    """The request resolve returns keeps its outcome as the model's type, so dumping it warns of nothing."""
    import warnings

    from agenttel_server.models.approval import ExecutionOutcome

    request = await _request(agent.id)
    resolved = await _approve(request.id)
    assert resolved.execution_status is ExecutionOutcome.EXECUTED
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert resolved.model_dump(mode="json")["execution_status"] == "executed"
        resolved.model_dump()
