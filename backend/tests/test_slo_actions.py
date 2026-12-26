"""SLO agent actions run through the action gate: they really create and adjust SLOs."""

from __future__ import annotations

from agenttel_server.agents.slo.actions import adjust_slo_target, create_slo
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform.gate_scope import in_the_gate


def _ctx() -> ToolCallContext:
    return ToolCallContext(tenant_id="ignored", caller_agent_id="slo-agent")


async def test_create_slo_saves_a_real_slo():
    with in_the_gate("slo-agent"):
        out = await create_slo({"slo_type": "availability", "target": 0.995, "slo_name": "checkout-avail"}, _ctx(), "checkout")
    assert out["success"], out
    slo = await storage.get_slo(out["slo_id"])
    assert slo is not None
    assert (slo.name, slo.service_name, slo.target, slo.created_by) == ("checkout-avail", "checkout", 0.995, "slo-agent")


async def test_create_slo_rejects_an_unknown_type():
    with in_the_gate("slo-agent"):
        out = await create_slo({"slo_type": "throughput", "target": 0.9}, _ctx(), "checkout")
    assert out["success"] is False


async def test_adjust_slo_target_updates_and_reports_missing():
    with in_the_gate("slo-agent"):
        created = await create_slo({"slo_type": "latency", "target": 300.0, "operation_name": "GET /q"}, _ctx(), "search")
        out = await adjust_slo_target({"slo_id": created["slo_id"], "new_target": 250.0}, _ctx(), "search")
    assert out["success"], out
    assert (await storage.get_slo(created["slo_id"])).target == 250.0

    with in_the_gate("slo-agent"):
        missing = await adjust_slo_target({"slo_id": "nope", "new_target": 1.0}, _ctx(), "search")
    assert missing["success"] is False
