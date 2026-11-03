"""POST /api/agents/{id}/dry-run: what an agent would decide, and nothing else.

    observe ─▶ reason ─▶ decide ─▶ the answer
       │          │         │
       └── stamps, counts and baselines stay in the run ──▶ dropped at its end

A dry run ran the real observe() and decide(), so their stamps held back the next real
action, their counters moved, and under record-only they wrote rows.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import SloStatus

POLICIES = ["record-only", "auto-approve", "require-approval"]


async def _burning(tenant_id, slos, now=None):
    """Every SLO spent and burning fast, so the agents have something to decide."""
    alert = {"severity": "page", "burn_rate": 20.0, "long_window_hours": 1, "short_window_minutes": 5,
             "long_burn_rate": 20.0, "short_burn_rate": 20.0, "threshold": 14.4}
    return {
        slo.id: SloStatus(
            budget=SloBudget(slo_id=slo.id, budget_remaining=0.02, burn_rate=20.0, budget_minutes_remaining=2.0),
            alerts=[alert],
        )
        for slo in slos
    }


async def _seed() -> None:
    """Metrics past every threshold, an SLO burning, and its budget measured and saved (as the
    SLO agent does): the Error Budget agent reads that."""
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name="checkout", tier="critical", first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name="POST /pay", service_name="checkout", last_seen=now))
    await storage.record_metrics("checkout", "POST /pay", {
        "error_rate": 0.3, "baseline_error_rate": 0.001, "latency_p99_ms": 50.0,
        "baseline_latency_p99_ms": 50.0, "throughput_rpm": 500.0,
    })
    slo_id = f"slo-{ULID()}"
    await storage.save_slo(SloDefinition(
        id=slo_id, name="Pay", service_name="checkout", operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=30,
    ))
    await storage.save_slo_budget(SloBudget(
        slo_id=slo_id, budget_remaining=0.02, burn_rate=20.0, budget_minutes_remaining=2.0,
    ))


def _custom() -> CustomAgent:
    return CustomAgent({
        "agent_id": "custom-dry-run", "name": "Watcher",
        "rules": [{"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05}],
    })


MAKERS = {"slo-agent": SloAgent, "error-budget-agent": ErrorBudgetAgent, "custom-dry-run": _custom}


@pytest.fixture
async def agent_for(monkeypatch):
    """An agent in the registry on a policy, with something to decide."""
    monkeypatch.setattr("agenttel_server.agents.slo.agent.measure_slos", _burning)
    monkeypatch.setattr("agenttel_server.agents.error_budget.agent.measure_slos", _burning)
    await _seed()
    added: dict[str, object] = {}

    async def make(agent_id: str, policy: str):
        agent = MAKERS[agent_id]()
        agent.status = AgentStatus.RUNNING
        # Sustained for one run, so a first run has something to decide.
        agent.config = AgentConfig(policy=policy, params={"freeze_sustained_cycles": 1})
        await storage.save_agent_settings(get_tenant_id(), agent_id, agent.config, "test")
        await agent.memory.ensure_loaded()
        added[agent_id] = agent_registry.get(agent_id)
        agent_registry._agents[agent_id] = agent
        return agent

    yield make
    for agent_id, previous in added.items():
        if previous is None:
            agent_registry._agents.pop(agent_id, None)
        else:
            agent_registry._agents[agent_id] = previous


def _memory(agent) -> dict[str, str]:
    return {key: json.dumps(agent.memory.get(key), sort_keys=True, default=str) for key in agent.memory.all_keys}


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize("agent_id", list(MAKERS))
async def test_a_dry_run_leaves_nothing_behind(client: AsyncClient, agent_for, agent_id, policy):
    agent = await agent_for(agent_id, policy)
    before = _memory(agent)

    response = await client.post(f"/api/agents/{agent_id}/dry-run")

    assert response.status_code == 200
    assert response.json()["data"]["proposed_actions"], "the scenario gives it something to decide"
    assert _memory(agent) == before
    stored = (await storage.load_agent_memory(agent_id, tenant_id=get_tenant_id())).get(get_tenant_id(), {})
    assert {k: json.dumps(v, sort_keys=True, default=str) for k, v in stored.items()} == before
    assert await audit_logger.list_entries(agent_id=agent_id) == []


@pytest.mark.parametrize("agent_id", list(MAKERS))
async def test_the_next_real_cycle_decides_what_it_would_have(client: AsyncClient, agent_for, agent_id):
    agent = await agent_for(agent_id, "record-only")
    proposed = (await client.post(f"/api/agents/{agent_id}/dry-run")).json()["data"]["proposed_actions"]

    await agent.run_cycle()

    rows = {e.action_type for e in await audit_logger.list_entries(agent_id=agent_id)}
    assert {p["action_type"] for p in proposed} - {"generate_slo_report", "generate_budget_report"} <= rows


async def test_a_dry_run_doesnt_cool_a_custom_rule_down(client: AsyncClient, agent_for):
    agent = await agent_for("custom-dry-run", "auto-approve")

    await client.post("/api/agents/custom-dry-run/dry-run")

    assert agent._last_fired == {} and agent._fire_counts == {}


async def test_a_dry_run_sends_no_budget_zone_change(client: AsyncClient, agent_for, monkeypatch):
    from agenttel_server.agents.coordinator import coordinator

    sent = []

    async def publish_event(event):
        sent.append(event)

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    agent = await agent_for("error-budget-agent", "auto-approve")

    await client.post("/api/agents/error-budget-agent/dry-run")
    assert sent == []

    await agent.run_cycle()
    assert [e.event_type.value for e in sent].count("budget.zone_changed") == 1


async def test_a_dry_run_doesnt_move_old_freezes(client: AsyncClient, agent_for):
    agent = await agent_for("error-budget-agent", "auto-approve")
    await agent.memory.set("freezes_moved_to_table", None)
    await agent.memory.set("freeze_active_checkout", True)

    await client.post("/api/agents/error-budget-agent/dry-run")

    assert await storage.list_active_deploy_freezes() == []
    assert agent.memory.get("freeze_active_checkout") is True


# ---------------------------------------------------------------------------
# What a run in a dry run sees of its own writes
# ---------------------------------------------------------------------------


async def test_a_dry_run_reads_its_own_writes_and_drops_them():
    from agenttel_server.platform.context import dry_run, in_dry_run

    memory = AgentMemory("dry-run-reader")
    await memory.set("kept", 1)
    await memory.append_to_list("list", "a")

    with dry_run():
        assert in_dry_run()
        await memory.set("kept", 2)
        await memory.set("new", 3)
        await memory.set("cleared", None)
        await memory.append_to_list("list", "b")
        memory.set_sync("synced", 4)
        assert memory.get("kept") == 2 and memory.get("new") == 3
        assert memory.get("list") == ["a", "b"]
        assert memory.get("synced") == 4 and memory.get("cleared", "default") is None
        assert sorted(memory.keys_with_prefix("ke")) == ["kept"]
        assert {"new", "synced", "list", "kept"} <= set(memory.all_keys)
        assert ("new", 3) in memory.items()

    assert not in_dry_run()
    assert (memory.get("kept"), memory.get("new"), memory.get("list")) == (1, None, ["a"])
    await memory.save()
    fresh = AgentMemory("dry-run-reader")
    await fresh.ensure_loaded()
    assert (fresh.get("kept"), fresh.get("new"), fresh.get("list"), fresh.get("synced")) == (1, None, ["a"], None)


async def test_the_redis_memory_keeps_a_dry_runs_writes_to_the_run_too():
    from agenttel_server.agents.memory_redis import RedisAgentMemory
    from agenttel_server.platform.context import dry_run

    memory = RedisAgentMemory("dry-run-redis")

    with dry_run():
        await memory.set("key", 1)
        await memory.append_to_list("list", "a")
        assert (memory.get("key"), memory.get("list")) == (1, ["a"])

    assert (memory.get("key"), memory.get("list")) == (None, None)


async def test_a_dry_run_doesnt_change_the_lists_it_read_from():
    from agenttel_server.platform.context import dry_run

    memory = AgentMemory("dry-run-lists")
    await memory.set("list", ["a"])

    with dry_run():
        await memory.append_to_list("list", "b")

    assert memory.get("list") == ["a"]


# ---------------------------------------------------------------------------
# A real cycle alongside a dry run, in the same process (compose runs api and worker together)
# ---------------------------------------------------------------------------


class _Stub(BaseAgent):
    def __init__(self) -> None:
        super().__init__(agent_id="stub-dry-run", name="Stub", description="Test", runtime=MagicMock())
        self.observing = asyncio.Event()
        self.carry_on = asyncio.Event()
        self.hold = False
        self.acted: list[str] = []

    async def observe(self) -> dict[str, object]:
        if self.hold:
            self.hold = False
            self.observing.set()
            await self.carry_on.wait()
        return {"seen": True}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return observations

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return [AgentAction(id="a-1", agent_id=self.id, action_type="stub_action", description="Stub", tenant_id=get_tenant_id())]

    async def act(self, action: AgentAction) -> AgentAction:
        self.acted.append(action.action_type)
        action.status = "executed"
        return action


async def test_a_real_cycle_alongside_a_dry_run_really_acts(client: AsyncClient):
    agent = _Stub()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    agent_registry._agents[agent.id] = agent
    try:
        agent.hold = True
        dry = asyncio.create_task(client.post(f"/api/agents/{agent.id}/dry-run"))
        await agent.observing.wait()

        done = await agent.run_cycle()  # the scheduler's, while the route waits

        agent.carry_on.set()
        assert (await dry).status_code == 200
        assert [a.status for a in done] == ["executed"]
        assert agent.acted == ["stub_action"]
    finally:
        agent_registry._agents.pop(agent.id, None)


async def test_a_dry_run_doesnt_switch_a_stopped_agent_on(client: AsyncClient):
    """It set the agent running for the length of the run, so the scheduler could run it, and left it
    running if the run failed."""
    agent = _Stub()
    seen: list[AgentStatus] = []
    real_observe = agent.observe

    async def observe():
        seen.append(agent.status)
        return await real_observe()

    agent.observe = observe
    agent_registry._agents[agent.id] = agent
    try:
        await client.post(f"/api/agents/{agent.id}/dry-run")
    finally:
        agent_registry._agents.pop(agent.id, None)

    assert seen == [AgentStatus.STOPPED] and agent.status == AgentStatus.STOPPED
