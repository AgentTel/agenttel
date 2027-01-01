"""Every row an agent cycle writes carries its cycle_id (platform/agent_cycle.py), so one cycle's audit, approval and
LLM usage rows join: an approval decided later, and the action it runs, keep the id of the cycle that asked. GET
/api/audit?cycle= lists one cycle's rows."""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.registry import agent_registry
from agenttel_server.core.approval import approval_workflow
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.audit import AuditQuery
from agenttel_server.platform.agent_cycle import cycle_scope
from agenttel_server.platform.llm.usage_tracker import record_llm_usage
from tests.test_freeze_request_closing import (
    _agent,
    _cycle,
    _left,
    _no_llm,
    _requests,
    _slo,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def registered(monkeypatch, memory_telemetry_store):
    """The Error Budget agent under require-approval, with no LLM, registered so an approval runs through it."""
    monkeypatch.setattr(agent_module, "get_provider_for_scope", _no_llm)
    agent = _agent()
    before = agent_registry.get(agent.id)
    agent_registry.register(agent)
    yield agent
    agent_registry.unregister(agent.id)
    if before is not None:
        agent_registry.register(before)


async def _all_rows() -> list:
    return (await storage.query_audit_entries(AuditQuery(), limit=200)).entries


async def test_a_cycles_ask_its_decision_and_its_run_share_the_cycles_id(registered, client):
    slo = await _slo()
    await _left(slo, 0.02)
    await _cycle(registered)  # freeze_sustained_cycles: the first cycle asks nothing
    before = {row.cycle_id for row in await _all_rows()}
    await _cycle(registered)
    [request] = await _requests("pending")
    assert request.cycle_id and request.cycle_id not in before
    asked = [row for row in await _all_rows() if row.cycle_id == request.cycle_id]
    assert {row.action_type for row in asked} >= {"enforce_deployment_freeze"}
    assert all(row.agent_id == registered.id for row in asked)

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="u-ops"))
    freeze_rows = [row for row in await _all_rows() if row.action_type == "enforce_deployment_freeze"]
    assert len(freeze_rows) >= 2  # the ask, and the person's decision and the run it made
    assert {row.cycle_id for row in freeze_rows} == {request.cycle_id}
    assert (await storage.get_approval(request.id)).cycle_id == request.cycle_id

    # The API lists that cycle's rows, and only those
    response = await client.get("/api/audit", params={"cycle": request.cycle_id, "include_routine": "true"})
    assert response.status_code == 200
    listed = response.json()["data"]
    mine = [row for row in await _all_rows() if row.cycle_id == request.cycle_id]
    assert sorted(row["id"] for row in listed) == sorted(row.id for row in mine)
    assert {row["cycle_id"] for row in listed} == {request.cycle_id}
    assert (await client.get("/api/audit", params={"cycle": "no-such-cycle"})).json()["data"] == []
    approvals = (await client.get("/api/approvals", params={"pending_only": "false"})).json()["data"]
    shown = next(a for a in approvals if a["id"] == request.id)
    assert (shown["cycle_id"], shown["worded_by"]) == (request.cycle_id, "rules")


async def test_an_approval_keeps_the_cycle_that_asked():
    with cycle_scope("slo-agent", "t") as cycle:
        asked = await approval_workflow.create_request(
            agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="propose_slo", description="Test",
            reasoning="Test",
        )
    named = await approval_workflow.create_request(
        agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="propose_slo", description="Test",
        reasoning="Test", cycle_id="cycle-named",
    )
    unasked = await approval_workflow.create_request(
        agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="propose_slo", description="Test",
        reasoning="Test",
    )
    assert [(await storage.get_approval(r.id)).cycle_id for r in (asked, named, unasked)] == [
        cycle.id, "cycle-named", None,
    ]


async def test_llm_usage_rows_carry_the_cycle_that_made_the_call():
    with cycle_scope("cycle-rows-agent", "t") as cycle:
        await record_llm_usage(
            agent_id="cycle-rows-agent", model="m", provider="anthropic", input_tokens=1, output_tokens=1, latency_ms=1,
        )
    await record_llm_usage(
        agent_id="cycle-rows-agent", model="m", provider="anthropic", input_tokens=1, output_tokens=1, latency_ms=1,
    )
    rows = await storage.list_llm_usage(agent_id="cycle-rows-agent")
    assert sorted((row["cycle_id"] or "") for row in rows) == sorted(["", cycle.id])
