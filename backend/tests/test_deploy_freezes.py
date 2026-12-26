"""Deploy freezes and SLO correction windows in Postgres.

    agent action · tool · API ──▶ deploy_freezes (one active row per service)
                                     ▲
    agent observe, deploy checks, insights, freeze status ── read it
"""

from __future__ import annotations

import asyncio
import uuid
import warnings
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.events import EventType
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate

# --- the table ---------------------------------------------------------------------


async def test_one_active_freeze_per_service_even_when_started_together():
    results = await asyncio.gather(*(
        storage.start_deploy_freeze("checkout", reason="r", started_by=f"u{i}") for i in range(5)
    ))
    assert sum(started for _, started in results) == 1
    assert len({freeze.id for freeze, _ in results}) == 1


async def test_lifting_ends_the_freeze_and_a_new_one_can_start():
    first, _ = await storage.start_deploy_freeze("checkout", reason="budget", started_by="error-budget-agent")
    lifted = await storage.lift_deploy_freeze("checkout", lifted_by="ops")
    assert lifted.id == first.id and lifted.lifted_by == "ops" and lifted.lifted_at is not None
    assert await storage.lift_deploy_freeze("checkout", lifted_by="ops") is None  # nothing to lift

    second, started = await storage.start_deploy_freeze("checkout", reason="again", started_by="ops")
    assert started and second.id != first.id


async def test_freezes_are_per_tenant(isolated_test_tenant):
    await storage.start_deploy_freeze("checkout", reason="r", started_by="ops")
    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    assert await storage.list_active_deploy_freezes() == []
    set_tenant_id(isolated_test_tenant)
    assert [f.service_name for f in await storage.list_active_deploy_freezes()] == ["checkout"]


# --- who writes and reads it ----------------------------------------------------------


async def test_a_manual_freeze_records_who_and_shows_everywhere(client, as_role):
    operator = await as_role(Role.OPERATOR)
    resp = await client.post("/api/error-budget/services/checkout/freeze", json={"note": "release train"}, headers=operator)
    assert resp.status_code == 200, resp.text
    freeze = await storage.get_active_deploy_freeze("checkout")
    assert freeze.reason == "release train" and freeze.started_by.startswith("u")

    again = await client.post("/api/agents/error-budget-agent/services/checkout/freeze", headers=operator)
    assert again.json()["data"]["already_frozen"] is True

    status = (await client.get("/api/agents/error-budget-agent/freeze-status", headers=operator)).json()["data"]
    assert [f["service"] for f in status["active_freezes"]] == ["checkout"]

    resp = await client.post("/api/agents/error-budget-agent/services/checkout/unfreeze", headers=operator)
    assert resp.json()["data"] == {"service": "checkout", "frozen": False, "was_frozen": True}
    assert await storage.get_active_deploy_freeze("checkout") is None


async def test_the_freeze_tool_and_the_agent_see_the_same_freeze(isolated_test_tenant):
    import agenttel_server.agents.error_budget.actions as eb_actions

    with in_the_gate("error-budget-agent"):
        out = await eb_actions.enforce_deploy_freeze(
            {"reason": "budget exhausted"}, ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="error-budget-agent"), "checkout",
        )
    assert out["success"]
    agent = ErrorBudgetAgent()
    assert "checkout" in await agent._frozen_services()
    answer = await agent._handle_can_deploy(
        AgentMessage(from_agent="ci", to_agent=agent.id, query="can_deploy", params={"service": "checkout"}),
    )
    assert answer["can_deploy"] is False


async def test_freezes_in_agent_memory_are_carried_into_the_table_once():
    agent = ErrorBudgetAgent()
    await agent.memory.set("freeze_active_checkout", {"reason": "manual"})
    await agent.memory.set("freeze_active_search", None)  # lifted before
    await agent.memory.set("deploy_freezes", {"payments": {"active": True, "reason": "tool freeze"}})

    await agent._move_memory_freezes_to_table()
    assert {f.service_name for f in await storage.list_active_deploy_freezes()} == {"checkout", "payments"}
    assert agent.memory.get("freeze_active_checkout") is None

    await storage.lift_deploy_freeze("checkout", lifted_by="ops")
    await agent._move_memory_freezes_to_table()  # already done: doesn't bring it back
    assert {f.service_name for f in await storage.list_active_deploy_freezes()} == {"payments"}


def test_stopping_the_error_budget_agent_unsubscribes_it():
    """stop() was async, so the registry's call never ran it."""
    registry = AgentRegistry()
    agent = ErrorBudgetAgent()
    registry.register(agent)
    agent.start()
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)  # "coroutine was never awaited"
        registry.unregister(agent.id)
    assert agent.id not in coordinator.subscriptions.get(EventType.DEPLOY_DETECTED.value, [])


# --- correction windows ------------------------------------------------------------------


@pytest.fixture
async def slo():
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


def _window(hours_ago: float = 3) -> dict:
    start = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    return {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(), "reason": "planned maintenance"}


async def test_correction_windows_are_stored_per_tenant(client, slo, isolated_test_tenant):
    assert (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window())).status_code == 201
    stored = await storage.list_correction_windows(slo.id)
    assert [w.reason for w in stored] == ["planned maintenance"]
    assert stored[0].created_by == "admin"

    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    assert await storage.list_correction_windows(slo.id) == []
    set_tenant_id(isolated_test_tenant)


async def test_viewers_cannot_add_correction_windows(client, slo, as_role):
    viewer = await as_role(Role.VIEWER)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(), headers=viewer)
    assert resp.status_code == 403
    assert await storage.list_correction_windows(slo.id) == []


async def test_a_freeze_keeps_what_its_slos_counted():
    """Which set each SLO counted when the Error Budget agent froze on its budget; none by hand."""
    freeze, started = await storage.start_deploy_freeze("checkout", reason="r", started_by="error-budget-agent", sli_sets={"s1": "served"})
    assert started and freeze.sli_sets == {"s1": "served"}
    assert (await storage.get_active_deploy_freeze("checkout")).sli_sets == {"s1": "served"}
    await storage.lift_deploy_freeze("checkout", lifted_by="u")
    by_hand, _ = await storage.start_deploy_freeze("checkout", reason="release train", started_by="u")
    assert by_hand.sli_sets is None
