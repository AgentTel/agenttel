"""What the audit log records so each action can be counted once, and each SLO edit read back.

    adjust_slo_target (the SLO agent, through the gate) ──▶ details: the target before and after
    PATCH /api/slos/{id} with a new window ───────────────▶ previous_window_days, new_window_days
    approving a request ──▶ the decision row's run_logged: did the run write its own row?
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform import approval
from agenttel_server.platform.actions import execute_or_propose
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import policy_engine


async def _slo(target: float = 0.999) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout", operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=target, created_at=datetime.now(timezone.utc) - timedelta(days=30),
    )
    await storage.save_slo(slo)
    return slo


async def _rows(action_type: str) -> list:
    return (await storage.query_audit_entries(AuditQuery(action_type=action_type), limit=10)).entries


def _context() -> ToolCallContext:
    return ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent")


async def test_the_slo_agents_target_change_records_the_target_before_it(monkeypatch, memory_telemetry_store):
    from agenttel_server.agents.slo import actions  # noqa: F401  (registers the handler)

    monkeypatch.setattr(policy_engine, "evaluate_full", lambda *a, **k: SimpleNamespace(decision="auto-approve"))
    slo = await _slo()

    out = await execute_or_propose(
        "adjust_slo_target", "slo-agent", {"slo_id": slo.id, "new_target": 0.995, "service": "checkout"},
        "Adjust SLO target to 0.995", "high", _context(), service="checkout",
    )

    assert out["executed"] is True
    [run] = await _rows("adjust_slo_target")
    assert run.status == "executed"
    assert run.output_data["details"] == {"slo_id": slo.id, "previous_target": 0.999, "new_target": 0.995}
    assert (await storage.get_slo(slo.id)).target == 0.995


async def test_editing_the_window_records_it_before_and_after(client: AsyncClient, memory_telemetry_store):
    slo = await _slo()

    await client.patch(f"/api/slos/{slo.id}", json={"target": 0.995, "reason": "the target only"})
    await client.patch(f"/api/slos/{slo.id}", json={"target": 0.995, "reason": "and a shorter window", "window_days": 7})

    target_only, with_window = sorted(await _rows("slo_target_edited"), key=lambda e: e.timestamp)
    assert "previous_window_days" not in target_only.input_data
    assert (target_only.input_data["previous_target"], target_only.input_data["new_target"]) == (0.999, 0.995)
    assert (with_window.input_data["previous_window_days"], with_window.input_data["new_window_days"]) == (30, 7)


async def _logs(action: AgentAction) -> AgentAction:
    await audit_logger.log_action(action.agent_id, action.action_type, "ran", input_data=action.params)
    action.status = "executed"
    return action


async def _returns_quietly(action: AgentAction) -> AgentAction:
    action.status = "failed"
    return action


async def _raises(action: AgentAction) -> AgentAction:
    raise RuntimeError("deploy API unreachable")


@pytest.mark.parametrize(("executor", "run_logged"), [
    (None, False),  # nothing runs it
    (_raises, False),
    (_returns_quietly, False),
    (_logs, True),
])
async def test_a_decision_records_whether_the_run_wrote_its_own_row(monkeypatch, executor, run_logged):
    monkeypatch.setattr(approval, "_EXECUTORS", {} if executor is None else {"slo-agent": executor})
    request = await approval_workflow.create_request(
        agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="enforce_deploy_freeze",
        description="Freeze search", reasoning="r", params={"service": "search"},
    )

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="rohit"))

    [decision] = [e for e in await _rows("enforce_deploy_freeze") if e.status == "approved"]
    assert decision.output_data["run_logged"] is run_logged
    assert decision.output_data["approval_id"] == request.id


async def test_a_rejection_records_no_run(monkeypatch):
    monkeypatch.setattr(approval, "_EXECUTORS", {"slo-agent": _logs})
    request = await approval_workflow.create_request(
        agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="enforce_deploy_freeze",
        description="Freeze search", reasoning="r",
    )

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="rohit"))

    [decision] = await _rows("enforce_deploy_freeze")
    assert decision.status == "rejected" and "run_logged" not in decision.output_data
