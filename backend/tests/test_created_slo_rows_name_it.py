"""A row about one SLO names it in input_data.slo_id, the field an SLO's drill-down reads, so it's listed on
that SLO's chart and no other of the service's. One about an SLO the action gate created does too.

    create_slo through the gate ──▶ its handler says which SLO it created ──▶ the run's row names it
        approved by a person ──▶ the person's row, written after the run, names it as well
        rejected, or run and refused ──▶ no SLO was made ──▶ names none, so every SLO's chart lists it
    adjust_slo_target ──▶ its params name the SLO: the request, the person's row and the run's row
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import agenttel_server.agents.slo.actions  # noqa: F401  (registers create_slo and adjust_slo_target)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditEntry, AuditQuery
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.actions import execute_or_propose
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.policy import policy_engine

SERVICE = "checkout"


@pytest.fixture
def slo_agent():
    """The SLO agent registered, as at startup, so a person's approval runs through it."""
    agent = SloAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")
    before = agent_registry.get(agent.id)
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)
    if before is not None:
        agent_registry.register(before)


def _context() -> ToolCallContext:
    return ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent")


async def _create(name: str, target: float = 0.995) -> dict:
    return await execute_or_propose(
        "create_slo", "slo-agent", {"slo_name": name, "slo_type": "availability", "target": target},
        f"Create SLO: {name}", "medium", _context(), service=SERVICE,
    )


async def _made(name: str) -> SloDefinition:
    [slo] = [s for s in await storage.list_slos(service_name=SERVICE) if s.name == name]
    return slo


async def _rows(action_type: str) -> list[AuditEntry]:
    return (await storage.query_audit_entries(AuditQuery(action_types=(action_type,)), limit=20)).entries


def _name() -> str:
    return f"checkout-availability-{uuid.uuid4().hex[:6]}"


async def test_an_slo_the_gate_creates_by_itself_is_named_by_its_row(monkeypatch, memory_telemetry_store):
    """Its row was listed on every SLO of the service, as one naming no SLO: now on the new SLO's chart only."""
    monkeypatch.setattr(policy_engine, "evaluate_full", lambda *a, **k: SimpleNamespace(decision="auto-approve"))
    name = _name()

    out = await _create(name)

    slo = await _made(name)
    [row] = await _rows("create_slo")
    assert (row.status, row.input_data["slo_id"]) == ("executed", slo.id)
    assert out["result"]["slo_id"] == slo.id


async def test_an_slo_a_person_approves_is_named_by_their_row_and_the_runs(slo_agent, memory_telemetry_store):
    name = _name()
    proposed = await _create(name)
    request = await storage.get_approval_by_action_id(proposed["action_id"])

    resolved = await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert resolved.execution_status == "executed", resolved.execution_result
    slo = await _made(name)
    assert sorted((row.status, row.input_data.get("slo_id")) for row in await _rows("create_slo")) == [
        ("approved", slo.id), ("executed", slo.id),
    ]
    assert "slo_id" not in (await storage.get_approval(request.id)).params  # the request stays as it was asked


@pytest.mark.parametrize(("approved", "target"), [(False, 0.995), (True, 0.5)], ids=["rejected", "refused"])
async def test_a_create_that_made_no_slo_names_none(slo_agent, memory_telemetry_store, approved, target):
    """Rejected, or approved and refused by its handler (0.5 is no availability target): no SLO to name."""
    name = _name()
    proposed = await _create(name, target)
    request = await storage.get_approval_by_action_id(proposed["action_id"])

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=approved, decided_by="sam"))

    rows = await _rows("create_slo")
    assert rows and all("slo_id" not in row.input_data for row in rows)
    assert name not in [s.name for s in await storage.list_slos(service_name=SERVICE)]


async def test_a_target_change_a_person_approves_names_its_slo_from_the_ask_to_the_run(slo_agent, memory_telemetry_store):
    slo = SloDefinition(id=str(uuid.uuid4()), name="checkout-availability", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    proposed = await execute_or_propose(
        "adjust_slo_target", "slo-agent", {"slo_id": slo.id, "new_target": 0.995, "service": SERVICE},
        "Adjust SLO target to 0.995", "high", _context(), service=SERVICE,
    )
    request = await storage.get_approval_by_action_id(proposed["action_id"])
    assert request.params["slo_id"] == slo.id

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="sam"))

    assert sorted((row.status, row.input_data["slo_id"]) for row in await _rows("adjust_slo_target")) == [
        ("approved", slo.id), ("executed", slo.id),
    ]
