"""Cross-tenant isolation tests for in-memory agent state.

Covers two surfaces that previously leaked across tenants on a singleton
``BaseAgent`` instance (Issue #55):

1. ``BaseAgent._recent_actions`` — global deque shared across tenants.
2. ``AgentMemory._store`` — global key-value dict shared across tenants.

Both are now tenant-partitioned.  ``AgentMemory`` stores one row per
``(tenant_id, agent_id, key)`` in the ``agent_memory`` table.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import (
    DEFAULT_TENANT_ID,
    clear_tenant_id,
    get_tenant_id,
    set_tenant_id,
)

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _StubAgent(BaseAgent):
    """Minimal concrete agent for tenant-isolation tests."""

    def __init__(self, agent_id: str = "stub-agent", name: str = "Stub Agent") -> None:
        super().__init__(
            agent_id=agent_id,
            name=name,
            description="Test stub agent",
            runtime=MagicMock(),
        )
        self.cycle_result: list[AgentAction] = []
        # Captures the tenant_id under which each reason() call ran.  Used
        # by tests to verify the per-tenant fingerprint cache doesn't
        # incorrectly skip reason() across tenants.
        self.reason_calls: list[str] = []

    async def observe(self) -> dict[str, object]:
        return {"ok": True}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        from agenttel_server.platform.context import get_tenant_id

        self.reason_calls.append(get_tenant_id())
        return {"action_needed": True}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        # Construct fresh AgentAction instances inside the cycle so
        # ``tenant_id``'s default_factory reads the cycle's ContextVar
        # (mirrors how real agents build actions inside ``decide()``).
        return [
            AgentAction(
                id=a.id,
                agent_id=a.agent_id,
                action_type=a.action_type,
                description=a.description,
                status=a.status,
                tenant_id=get_tenant_id(),
            )
            for a in self.cycle_result
        ]

    async def act(self, action: AgentAction) -> AgentAction:
        action.status = "executed"
        action.result = "ok"
        return action


def _action(action_id: str, *, status: str = "executed") -> AgentAction:
    return AgentAction(
        id=action_id,
        agent_id="stub-agent",
        action_type="test_action",
        description=f"Action {action_id}",
        status=status,
        tenant_id=get_tenant_id(),
    )


@pytest.fixture
def mem_id() -> str:
    """A unique agent id per test: memory rows live in the shared test database."""
    return f"test-agent-{uuid.uuid4().hex[:8]}"


# ===========================================================================
# BaseAgent recent_actions
# ===========================================================================


class TestRecentActionsTenantIsolation:
    """Per-tenant action history on a singleton agent."""

    async def test_actions_stamped_with_tenant_id_during_run_cycle(self):
        """run_cycle records actions stamped with the active tenant context."""
        agent = _StubAgent()
        agent.start()
        agent.cycle_result = [_action("act-1")]

        set_tenant_id("tenant-a")
        await agent.run_cycle()

        actions = agent.recent_actions_for_tenant("tenant-a")
        assert len(actions) == 1
        assert actions[0].id == "act-1"
        assert actions[0].tenant_id == "tenant-a"

    async def test_actions_isolated_between_tenants_via_run_cycle(self):
        """Actions executed under tenant A are invisible to tenant B."""
        agent = _StubAgent()
        agent.start()

        set_tenant_id("tenant-a")
        agent.cycle_result = [_action("a-1"), _action("a-2")]
        await agent.run_cycle()

        set_tenant_id("tenant-b")
        agent.cycle_result = [_action("b-1")]
        await agent.run_cycle()

        a_actions = agent.recent_actions_for_tenant("tenant-a")
        b_actions = agent.recent_actions_for_tenant("tenant-b")

        assert {a.id for a in a_actions} == {"a-1", "a-2"}
        assert {a.id for a in b_actions} == {"b-1"}
        # Stamps match the tenant they were recorded under
        assert all(a.tenant_id == "tenant-a" for a in a_actions)
        assert all(a.tenant_id == "tenant-b" for a in b_actions)

    async def test_info_returns_only_current_tenant_actions(self):
        """agent.info reads get_tenant_id() and filters accordingly."""
        agent = _StubAgent()
        agent._append_action(_action("a-1"))  # default tenant
        set_tenant_id("tenant-a")
        agent._append_action(_action("a-2"))
        set_tenant_id("tenant-b")
        agent._append_action(_action("b-1"))

        set_tenant_id("tenant-a")
        info_a = agent.info
        assert {a.id for a in info_a.recent_actions} == {"a-2"}

        set_tenant_id("tenant-b")
        info_b = agent.info
        assert {a.id for a in info_b.recent_actions} == {"b-1"}

    async def test_actions_today_scoped_per_tenant(self):
        """info.actions_today counts only the current tenant's same-day actions."""
        agent = _StubAgent()
        today = datetime.now(timezone.utc)
        yesterday = today - timedelta(days=1)

        set_tenant_id("tenant-a")
        a_today = _action("a-today")
        a_today.created_at = today
        a_yesterday = _action("a-yesterday")
        a_yesterday.created_at = yesterday
        agent._append_action(a_today)
        agent._append_action(a_yesterday)

        set_tenant_id("tenant-b")
        b_today = _action("b-today")
        b_today.created_at = today
        agent._append_action(b_today)

        set_tenant_id("tenant-a")
        assert agent.info.actions_today == 1
        set_tenant_id("tenant-b")
        assert agent.info.actions_today == 1

    async def test_execution_summary_scoped_per_tenant(self):
        """info.execution_summary computes overall execution-success % from
        current tenant only. (Renamed from accuracy_summary in #66.)"""
        agent = _StubAgent()

        set_tenant_id("tenant-a")
        # 1 success, 1 failure → 50%
        agent._append_action(_action("a-ok", status="executed"))
        agent._append_action(_action("a-fail", status="failed"))

        set_tenant_id("tenant-b")
        # 1 success → 100%
        agent._append_action(_action("b-ok", status="executed"))

        set_tenant_id("tenant-a")
        assert agent.info.execution_summary["overall"] == 50.0

        set_tenant_id("tenant-b")
        assert agent.info.execution_summary["overall"] == 100.0

    async def test_execution_overall_is_none_when_no_actions(self):
        """A fresh agent has no signal — ``overall`` must be None, not 100."""
        agent = _StubAgent()
        set_tenant_id("tenant-fresh")
        summary = agent.info.execution_summary
        assert summary["overall"] is None
        assert summary["sample_size_sufficient"] is False

    async def test_default_tenant_treated_as_isolated(self):
        """The 'default' tenant must not see named tenants' actions, and vice versa."""
        agent = _StubAgent()

        clear_tenant_id()
        agent._append_action(_action("d-1"))

        set_tenant_id("tenant-x")
        agent._append_action(_action("x-1"))

        clear_tenant_id()
        default_actions = agent.recent_actions_for_tenant()
        assert {a.id for a in default_actions} == {"d-1"}

        set_tenant_id("tenant-x")
        x_actions = agent.recent_actions_for_tenant()
        assert {a.id for a in x_actions} == {"x-1"}

        # Cross-check via explicit tenant_id arg
        assert {a.id for a in agent.recent_actions_for_tenant(DEFAULT_TENANT_ID)} == {"d-1"}

    async def test_per_tenant_cap_is_independent(self):
        """The 50-action cap applies per tenant, not globally."""
        agent = _StubAgent()
        agent._max_actions_per_tenant = 5  # shrink for test speed

        set_tenant_id("tenant-a")
        for i in range(7):
            agent._append_action(_action(f"a-{i}"))

        set_tenant_id("tenant-b")
        for i in range(3):
            agent._append_action(_action(f"b-{i}"))

        a_ids = [a.id for a in agent.recent_actions_for_tenant("tenant-a")]
        b_ids = [a.id for a in agent.recent_actions_for_tenant("tenant-b")]

        # tenant-a is capped at 5, keeping the most recent
        assert a_ids == ["a-2", "a-3", "a-4", "a-5", "a-6"]
        # tenant-b is unaffected by tenant-a's volume
        assert b_ids == ["b-0", "b-1", "b-2"]

    async def test_recent_actions_returns_copy(self):
        """recent_actions_for_tenant returns a copy — caller can't mutate state."""
        agent = _StubAgent()
        set_tenant_id("tenant-a")
        agent._append_action(_action("a-1"))

        actions = agent.recent_actions_for_tenant()
        actions.clear()

        # Internal state intact
        assert len(agent.recent_actions_for_tenant()) == 1

    async def test_unknown_tenant_returns_empty(self):
        """Querying a tenant that has no recorded actions returns empty list."""
        agent = _StubAgent()
        set_tenant_id("tenant-a")
        agent._append_action(_action("a-1"))

        assert agent.recent_actions_for_tenant("tenant-z") == []

    async def test_fingerprint_cache_isolated_between_tenants(self):
        """Tenant B's first cycle must NOT hit tenant A's fingerprint cache.

        ``observe()`` returns an identical dict for every cycle, so the
        SHA-256 fingerprint is the same across tenants.  A non-tenant-scoped
        cache would incorrectly skip ``reason()`` for tenant B because A's
        fingerprint already lives in the cache.  Per-tenant caches isolate
        them.
        """
        agent = _StubAgent()
        agent.start()
        agent.cycle_result = [_action("a-1")]

        set_tenant_id("tenant-a")
        await agent.run_cycle()
        assert agent.reason_calls == ["tenant-a"]

        # Identical observations under a fresh tenant — must still call reason()
        agent.cycle_result = [_action("b-1")]
        set_tenant_id("tenant-b")
        await agent.run_cycle()
        assert agent.reason_calls == ["tenant-a", "tenant-b"]

        # Re-running tenant-a should now hit the cache (same tenant, same obs)
        set_tenant_id("tenant-a")
        await agent.run_cycle()
        assert agent.reason_calls == ["tenant-a", "tenant-b"]  # no extra call


# ===========================================================================
# AgentMemory tenant isolation
# ===========================================================================


class TestAgentMemoryTenantIsolation:
    """Per-tenant key-value memory on a singleton AgentMemory instance."""

    async def test_set_and_get_isolated_between_tenants(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("active_alerts", ["alert-a-1", "alert-a-2"])

        set_tenant_id("tenant-b")
        await memory.set("active_alerts", ["alert-b-1"])

        set_tenant_id("tenant-a")
        assert memory.get("active_alerts") == ["alert-a-1", "alert-a-2"]

        set_tenant_id("tenant-b")
        assert memory.get("active_alerts") == ["alert-b-1"]

    async def test_get_returns_default_for_other_tenants_data(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("latest_report", {"compliance_pct": 99.9})

        set_tenant_id("tenant-b")
        assert memory.get("latest_report") is None
        assert memory.get("latest_report", "fallback") == "fallback"

    async def test_append_to_list_isolated_between_tenants(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.append_to_list("incidents", {"id": "inc-a"})
        await memory.append_to_list("incidents", {"id": "inc-a-2"})

        set_tenant_id("tenant-b")
        await memory.append_to_list("incidents", {"id": "inc-b"})

        set_tenant_id("tenant-a")
        assert memory.get("incidents") == [{"id": "inc-a"}, {"id": "inc-a-2"}]

        set_tenant_id("tenant-b")
        assert memory.get("incidents") == [{"id": "inc-b"}]

    async def test_items_returns_only_current_tenant(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("k1", "va1")
        await memory.set("k2", "va2")

        set_tenant_id("tenant-b")
        await memory.set("k1", "vb1")

        set_tenant_id("tenant-a")
        items_a = dict(memory.items())
        assert items_a == {"k1": "va1", "k2": "va2"}

        set_tenant_id("tenant-b")
        items_b = dict(memory.items())
        assert items_b == {"k1": "vb1"}

    async def test_keys_with_prefix_returns_only_current_tenant(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("perf_svc1", 1)
        await memory.set("perf_svc2", 2)
        await memory.set("other", 3)

        set_tenant_id("tenant-b")
        await memory.set("perf_svc3", 4)

        set_tenant_id("tenant-a")
        keys = sorted(memory.keys_with_prefix("perf_"))
        assert keys == ["perf_svc1", "perf_svc2"]

        set_tenant_id("tenant-b")
        keys = sorted(memory.keys_with_prefix("perf_"))
        assert keys == ["perf_svc3"]

    async def test_all_keys_returns_only_current_tenant(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("alert_rules", {})
        await memory.set("firing_history", {})

        set_tenant_id("tenant-b")
        await memory.set("alert_rules", {})

        set_tenant_id("tenant-a")
        assert sorted(memory.all_keys) == ["alert_rules", "firing_history"]

        set_tenant_id("tenant-b")
        assert sorted(memory.all_keys) == ["alert_rules"]

    async def test_set_sync_is_tenant_scoped(self, mem_id):
        """set_sync must namespace by tenant just like async set()."""
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        memory.set_sync("threshold_adjustments", {"a": 1})

        set_tenant_id("tenant-b")
        memory.set_sync("threshold_adjustments", {"b": 2})

        set_tenant_id("tenant-a")
        assert memory.get("threshold_adjustments") == {"a": 1}

        set_tenant_id("tenant-b")
        assert memory.get("threshold_adjustments") == {"b": 2}

    async def test_default_tenant_isolated_from_named_tenants(self, mem_id):
        memory = AgentMemory(mem_id)

        clear_tenant_id()
        await memory.set("latest_report", {"tenant": "default"})

        set_tenant_id("tenant-x")
        await memory.set("latest_report", {"tenant": "x"})

        clear_tenant_id()
        assert memory.get("latest_report") == {"tenant": "default"}

        set_tenant_id("tenant-x")
        assert memory.get("latest_report") == {"tenant": "x"}

    async def test_save_and_load_round_trip_per_tenant(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("key1", "value-a")
        await memory.append_to_list("history", {"step": 1})

        set_tenant_id("tenant-b")
        await memory.set("key1", "value-b")

        # Reload from the database into a fresh instance (a restart)
        memory2 = AgentMemory(mem_id)
        await memory2.load()

        set_tenant_id("tenant-a")
        assert memory2.get("key1") == "value-a"
        assert memory2.get("history") == [{"step": 1}]

        set_tenant_id("tenant-b")
        assert memory2.get("key1") == "value-b"
        assert memory2.get("history") is None

    async def test_rows_hold_bare_keys_per_tenant(self, mem_id):
        """One row per key, per tenant: no `tenant::key` prefix, no other tenants."""
        from agenttel_server.data.storage import storage

        memory = AgentMemory(mem_id)
        set_tenant_id("tenant-a")
        await memory.set("active_alerts", ["alert-1"])

        assert await storage.load_agent_memory(mem_id) == {"tenant-a": {"active_alerts": ["alert-1"]}}

    async def test_removing_a_tenants_rows_removes_only_that_tenant(self, mem_id):
        from agenttel_server.data.storage import storage

        memory = AgentMemory(mem_id)
        set_tenant_id("tenant-a")
        await memory.set("k", "value-a")
        set_tenant_id("tenant-b")
        await memory.set("k", "value-b")

        # A tenant deletion (test database only)
        await storage.db.execute(
            "DELETE FROM agent_memory WHERE tenant_id = ? AND agent_id = ?", ("tenant-a", mem_id),
        )

        # A fresh process picks up only tenant B's data
        memory2 = AgentMemory(mem_id)
        await memory2.load()

        set_tenant_id("tenant-a")
        assert memory2.get("k") is None
        set_tenant_id("tenant-b")
        assert memory2.get("k") == "value-b"

    async def test_per_tenant_locks_are_independent(self, mem_id):
        """Two tenants get distinct asyncio.Locks — no cross-tenant contention."""
        memory = AgentMemory(mem_id)
        set_tenant_id("tenant-a")
        await memory.set("k", 1)
        set_tenant_id("tenant-b")
        await memory.set("k", 2)

        lock_a = memory._lock_for("tenant-a")
        lock_b = memory._lock_for("tenant-b")
        assert lock_a is not lock_b

    async def test_concurrent_writes_from_different_tenants_dont_collide(
        self, mem_id,
    ):
        """Two concurrent writes under different tenant contexts must not lose data.

        ``asyncio.create_task`` copies the calling context, so each task's
        ``set_tenant_id`` is isolated from the sibling.
        """
        memory = AgentMemory(mem_id)

        async def writer(tenant: str, value: str) -> None:
            set_tenant_id(tenant)
            await memory.set("shared_key", value)

        await asyncio.gather(
            asyncio.create_task(writer("tenant-a", "value-a")),
            asyncio.create_task(writer("tenant-b", "value-b")),
        )

        set_tenant_id("tenant-a")
        assert memory.get("shared_key") == "value-a"
        set_tenant_id("tenant-b")
        assert memory.get("shared_key") == "value-b"

    async def test_switching_tenant_mid_flow_is_respected(self, mem_id):
        memory = AgentMemory(mem_id)

        set_tenant_id("tenant-a")
        await memory.set("k", 1)
        set_tenant_id("tenant-b")
        await memory.set("k", 2)
        set_tenant_id("tenant-a")
        assert memory.get("k") == 1
        set_tenant_id("tenant-b")
        assert memory.get("k") == 2
