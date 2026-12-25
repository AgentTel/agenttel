"""Tier 2 tests — application lifecycle and graceful shutdown.

Covers:
  - Agent lifecycle (start, stop, idempotent stop, restart)
  - Scheduler lifecycle (start, stop, trigger, safe-stop)
  - Registry lifecycle (register, unregister, builtin registration, stop-all)
  - Memory persistence (save/load, bounded lists, concurrent writes, prefix queries)
  - Application-level health and lifespan
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.platform.context import get_tenant_id

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers — concrete agent for testing (BaseAgent is abstract)
# ---------------------------------------------------------------------------


class _StubAgent(BaseAgent):
    """Minimal concrete agent for lifecycle tests."""

    def __init__(self, agent_id: str = "stub-agent", name: str = "Stub Agent") -> None:
        # Bypass the default runtime creation to avoid heavyweight imports
        super().__init__(
            agent_id=agent_id,
            name=name,
            description="Test stub agent",
            runtime=MagicMock(),
        )
        self.observe_called = 0
        self.cycle_result: list[AgentAction] = []

    async def observe(self) -> dict[str, object]:
        self.observe_called += 1
        return {"ok": True}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {"action_needed": False}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return self.cycle_result

    async def act(self, action: AgentAction) -> AgentAction:
        action.status = "executed"
        action.result = "done"
        return action


# ===========================================================================
# 1. Agent Lifecycle
# ===========================================================================


class TestAgentLifecycle:
    """Tests for BaseAgent start/stop state transitions."""

    def test_agent_start_sets_running(self):
        """agent.start() transitions status from STOPPED to RUNNING."""
        agent = _StubAgent()
        assert agent.status == AgentStatus.STOPPED

        agent.start()
        assert agent.status == AgentStatus.RUNNING

    def test_agent_stop_sets_stopped(self):
        """agent.stop() transitions status from RUNNING to STOPPED."""
        agent = _StubAgent()
        agent.start()
        assert agent.status == AgentStatus.RUNNING

        agent.stop()
        assert agent.status == AgentStatus.STOPPED

    def test_agent_stop_is_idempotent(self):
        """Calling stop() twice does not raise or change state."""
        agent = _StubAgent()
        agent.start()
        agent.stop()
        assert agent.status == AgentStatus.STOPPED

        # Second stop — should be safe
        agent.stop()
        assert agent.status == AgentStatus.STOPPED

    def test_agent_start_after_stop(self):
        """An agent can be stopped and then started again."""
        agent = _StubAgent()
        agent.start()
        agent.stop()
        assert agent.status == AgentStatus.STOPPED

        agent.start()
        assert agent.status == AgentStatus.RUNNING

    async def test_agent_memory_survives_stop_start(self):
        """Agent in-memory state (memory object) persists across stop/start."""
        agent = _StubAgent()
        # Attach memory manually (production agents do this in __init__)
        agent.memory = AgentMemory("stub-agent")
        agent.memory.set_sync("seen_services", ["svc-a", "svc-b"])

        agent.start()
        assert agent.status == AgentStatus.RUNNING

        agent.stop()
        assert agent.status == AgentStatus.STOPPED

        agent.start()
        assert agent.status == AgentStatus.RUNNING
        assert agent.memory.get("seen_services") == ["svc-a", "svc-b"]

    async def test_run_cycle_when_stopped_returns_empty(self):
        """run_cycle() returns [] when agent is not RUNNING."""
        agent = _StubAgent()
        assert agent.status == AgentStatus.STOPPED

        result = await agent.run_cycle()
        assert result == []
        assert agent.observe_called == 0

    async def test_run_cycle_when_running_calls_observe(self):
        """run_cycle() invokes observe() when agent status is RUNNING."""
        agent = _StubAgent()
        agent.start()

        result = await agent.run_cycle()
        assert agent.observe_called == 1

    def test_start_leaves_a_tenants_failures_as_they_are(self):
        """start() doesn't clear the breaker: restarting an agent isn't a cycle that worked (agents/breaker.py)."""
        agent = _StubAgent()
        for _ in range(3):
            agent.breaker.failed(get_tenant_id())
        agent.start()
        assert agent.consecutive_failures == 3


# ===========================================================================
# 2. Scheduler Lifecycle
# ===========================================================================


class TestSchedulerLifecycle:
    """Tests for AgentScheduler start, stop, and trigger mechanics."""

    async def test_scheduler_start_stop(self):
        """Scheduler starts running, stop() sets _running=False and exits."""
        scheduler = AgentScheduler()
        assert not scheduler.is_running

        # Isolate from global registry so other tests' agents don't interfere
        registry = AgentRegistry()

        with patch("agenttel_server.agents.scheduler.agent_registry", registry):
            # Start the scheduler in a background task
            task = asyncio.create_task(scheduler.run())
            await asyncio.sleep(0.05)
            assert scheduler.is_running

            scheduler.stop()
            # Wait for it to finish
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()
                pytest.fail("Scheduler did not stop within timeout")

        assert not scheduler.is_running

    def test_scheduler_trigger_wakes_loop(self):
        """trigger_agent() adds agent id and sets the wake event."""
        scheduler = AgentScheduler()
        assert not scheduler._wake_event.is_set()
        assert len(scheduler._triggered_agents) == 0

        scheduler.trigger_agent("slo-agent")

        assert scheduler._wake_event.is_set()
        assert "slo-agent" in scheduler._triggered_agents

    def test_scheduler_trigger_multiple_agents(self):
        """Multiple trigger_agent() calls accumulate until consumed."""
        scheduler = AgentScheduler()
        scheduler.trigger_agent("slo-agent")
        scheduler.trigger_agent("responder-agent")
        scheduler.trigger_agent("slo-agent")  # duplicate — idempotent

        assert scheduler._triggered_agents == {"slo-agent", "responder-agent"}

    def test_scheduler_stop_is_safe_when_not_running(self):
        """Calling stop() when scheduler was never started does not raise."""
        scheduler = AgentScheduler()
        assert not scheduler.is_running

        # Should not crash
        scheduler.stop()
        assert not scheduler.is_running

    async def test_scheduler_runs_agent_cycle(self):
        """Scheduler calls run_cycle() on running agents in the registry."""
        scheduler = AgentScheduler()
        agent = _StubAgent()
        agent.config.loop_interval_seconds = 0  # Run immediately
        agent.start()

        # Create a fresh registry and patch the scheduler to use it
        registry = AgentRegistry()
        registry.register(agent)

        with patch("agenttel_server.agents.scheduler.agent_registry", registry):
            task = asyncio.create_task(scheduler.run())
            # Give the scheduler time to run at least one cycle
            await asyncio.sleep(1.5)
            scheduler.stop()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()

        assert agent.observe_called >= 1

    async def test_scheduler_trigger_runs_specific_agent(self):
        """trigger_agent() causes only the specified agent to run."""
        scheduler = AgentScheduler()
        agent_a = _StubAgent(agent_id="agent-a", name="Agent A")
        agent_b = _StubAgent(agent_id="agent-b", name="Agent B")
        agent_a.start()
        agent_b.start()

        registry = AgentRegistry()
        registry.register(agent_a)
        registry.register(agent_b)

        with patch("agenttel_server.agents.scheduler.agent_registry", registry):
            task = asyncio.create_task(scheduler.run())
            await asyncio.sleep(0.05)

            # Reset counts after initial cycle(s)
            agent_a.observe_called = 0
            agent_b.observe_called = 0

            # Trigger only agent-a
            scheduler.trigger_agent("agent-a")
            await asyncio.sleep(0.15)

            scheduler.stop()
            try:
                await asyncio.wait_for(task, timeout=2.0)
            except asyncio.TimeoutError:
                task.cancel()

        # agent-a should have been called, agent-b may not (trigger filters)
        assert agent_a.observe_called >= 1


# ===========================================================================
# 3. Registry Lifecycle
# ===========================================================================


class TestRegistryLifecycle:
    """Tests for AgentRegistry register, unregister, and batch operations."""

    def test_registry_register_unregister(self):
        """Register an agent, verify present, unregister, verify gone."""
        registry = AgentRegistry()
        agent = _StubAgent()

        registry.register(agent)
        assert registry.get("stub-agent") is agent
        assert len(registry.list_all()) == 1

        result = registry.unregister("stub-agent")
        assert result is True
        assert registry.get("stub-agent") is None
        assert len(registry.list_all()) == 0

    def test_registry_unregister_nonexistent_returns_false(self):
        """Unregistering a non-existent agent returns False."""
        registry = AgentRegistry()
        assert registry.unregister("no-such-agent") is False

    def test_registry_register_all_builtin(self):
        """The loaded plugins build every built-in agent (installed plugins may add more)."""
        import agenttel_server.main  # noqa: F401 — importing the app loads the plugins
        from agenttel_server.plugins import build_agents

        registry = AgentRegistry()
        build_agents(registry)

        agents = registry.list_all()
        expected_ids = {
            "slo-agent",
            "error-budget-agent",
        }
        actual_ids = {a.id for a in agents}
        assert expected_ids <= actual_ids

    def test_registry_stop_all_agents(self):
        """Register 3 agents, start them, stop_all via unregister, verify stopped."""
        registry = AgentRegistry()

        agents = [
            _StubAgent(agent_id="a1", name="Agent 1"),
            _StubAgent(agent_id="a2", name="Agent 2"),
            _StubAgent(agent_id="a3", name="Agent 3"),
        ]
        for agent in agents:
            registry.register(agent)
            agent.start()
            assert agent.status == AgentStatus.RUNNING

        # Stop all via registry
        for agent in agents:
            registry.stop_agent(agent.id)

        assert len(registry.running_agents) == 0
        for agent in agents:
            assert agent.status == AgentStatus.STOPPED

    def test_registry_unregister_stops_running_agent(self):
        """Unregistering a running agent stops it first."""
        registry = AgentRegistry()
        agent = _StubAgent()
        registry.register(agent)
        agent.start()
        assert agent.status == AgentStatus.RUNNING

        registry.unregister("stub-agent")
        assert agent.status == AgentStatus.STOPPED

    def test_registry_start_nonexistent_returns_false(self):
        """Starting a non-existent agent returns False."""
        registry = AgentRegistry()
        assert registry.start_agent("no-such-agent") is False

    def test_registry_stop_nonexistent_returns_false(self):
        """Stopping a non-existent agent returns False."""
        registry = AgentRegistry()
        assert registry.stop_agent("no-such-agent") is False

    async def test_registry_save_config(self):
        """save_config() changes the agent's configuration for the current tenant."""
        registry = AgentRegistry()
        agent = _StubAgent()
        registry.register(agent)

        new_config = AgentConfig(loop_interval_seconds=10, policy="auto-approve")
        result = await registry.save_config("stub-agent", new_config, updated_by="test")
        assert result is True
        assert agent.config.loop_interval_seconds == 10
        assert agent.config.policy == "auto-approve"

    def test_registry_running_agents_filters_correctly(self):
        """running_agents property returns only agents with RUNNING status."""
        registry = AgentRegistry()
        a1 = _StubAgent(agent_id="a1", name="Agent 1")
        a2 = _StubAgent(agent_id="a2", name="Agent 2")
        a3 = _StubAgent(agent_id="a3", name="Agent 3")

        registry.register(a1)
        registry.register(a2)
        registry.register(a3)

        a1.start()
        a3.start()
        # a2 stays stopped

        running = registry.running_agents
        assert len(running) == 2
        running_ids = {a.id for a in running}
        assert running_ids == {"a1", "a3"}


# ===========================================================================
# 4. Memory Persistence
# ===========================================================================


class TestMemoryPersistence:
    """Tests for AgentMemory save/load, bounded lists, and concurrency."""

    async def test_memory_save_load_roundtrip(self):
        """Set values, create a new memory with the same id, load, verify (a restart)."""
        agent_id = f"test-agent-{uuid.uuid4().hex[:8]}"
        mem1 = AgentMemory(agent_id)
        await mem1.set("counter", 42)
        await mem1.set("services", ["svc-a", "svc-b"])

        mem2 = AgentMemory(agent_id)
        await mem2.load()

        assert mem2.get("counter") == 42
        assert mem2.get("services") == ["svc-a", "svc-b"]

    async def test_memory_append_to_list_bounded(self):
        """Appending 150 items with max_items=100 keeps only the last 100."""
        mem = AgentMemory(f"test-agent-{uuid.uuid4().hex[:8]}")

        for i in range(150):
            await mem.append_to_list("events", f"event-{i}", max_items=100)

        events = mem.get("events")
        assert isinstance(events, list)
        assert len(events) == 100
        # Should keep the last 100 (event-50 through event-149)
        assert events[0] == "event-50"
        assert events[-1] == "event-149"

    async def test_memory_concurrent_writes(self):
        """Multiple asyncio tasks writing simultaneously — no data loss."""
        mem = AgentMemory(f"test-agent-{uuid.uuid4().hex[:8]}")

        async def writer(prefix: str, count: int):
            for i in range(count):
                await mem.append_to_list("log", f"{prefix}-{i}", max_items=500)

        # Launch 5 concurrent writers, each writing 20 items
        tasks = [
            asyncio.create_task(writer(f"w{w}", 20))
            for w in range(5)
        ]
        await asyncio.gather(*tasks)

        log = mem.get("log")
        assert isinstance(log, list)
        # All 100 items should be present (5 writers x 20 items)
        assert len(log) == 100

    async def test_memory_keys_with_prefix(self):
        """keys_with_prefix() returns matching keys only."""
        mem = AgentMemory("test-agent")
        mem.set_sync("slo:target:availability", 0.999)
        mem.set_sync("slo:target:latency", 200)
        mem.set_sync("slo:budget:remaining", 0.95)
        mem.set_sync("incident:active", True)
        mem.set_sync("incident:count", 3)

        slo_keys = mem.keys_with_prefix("slo:")
        assert len(slo_keys) == 3
        assert all(k.startswith("slo:") for k in slo_keys)

        incident_keys = mem.keys_with_prefix("incident:")
        assert len(incident_keys) == 2

        empty_keys = mem.keys_with_prefix("nonexistent:")
        assert len(empty_keys) == 0

    async def test_memory_get_returns_copy_of_mutable(self):
        """get() returns a copy of lists/dicts so callers cannot mutate internal state."""
        mem = AgentMemory("test-agent")
        mem.set_sync("items", [1, 2, 3])

        items = mem.get("items")
        assert items == [1, 2, 3]

        # Mutate the returned copy
        items.append(4)

        # Internal state should be unaffected
        assert mem.get("items") == [1, 2, 3]

    async def test_memory_get_default_value(self):
        """get() returns the default when key does not exist."""
        mem = AgentMemory("test-agent")

        assert mem.get("missing") is None
        assert mem.get("missing", "fallback") == "fallback"
        assert mem.get("missing", 0) == 0

    async def test_memory_all_keys(self):
        """all_keys property lists all stored keys."""
        mem = AgentMemory("test-agent")
        mem.set_sync("a", 1)
        mem.set_sync("b", 2)
        mem.set_sync("c", 3)

        keys = mem.all_keys
        assert set(keys) == {"a", "b", "c"}

    async def test_memory_load_with_nothing_stored(self):
        """load() for an agent with no stored keys is a no-op (no crash)."""
        mem = AgentMemory(f"test-agent-{uuid.uuid4().hex[:8]}")
        await mem.load()
        assert mem.all_keys == []

    async def test_memory_set_sync_is_saved_by_save(self):
        """set_sync() stores in process only; save() writes it."""
        agent_id = f"test-agent-{uuid.uuid4().hex[:8]}"
        mem = AgentMemory(agent_id)
        mem.set_sync("key", "value")
        assert mem.get("key") == "value"

        fresh = AgentMemory(agent_id)
        await fresh.load()
        assert fresh.get("key") is None

        await mem.save()
        await fresh.load()
        assert fresh.get("key") == "value"

    async def test_memory_items_returns_all_pairs(self):
        """items() returns all key-value pairs."""
        mem = AgentMemory("test-agent")
        mem.set_sync("x", 10)
        mem.set_sync("y", 20)

        pairs = dict(mem.items())
        assert pairs == {"x": 10, "y": 20}


# ===========================================================================
# 5. Application Lifecycle (Health + Lifespan)
# ===========================================================================


class TestApplicationLifecycle:
    """Tests for health endpoints and the full application lifespan."""

    async def test_health_endpoint_during_lifecycle(self):
        """GET /health returns ok during normal operation."""
        from httpx import ASGITransport, AsyncClient

        from agenttel_server.main import app

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] in ("ok", "degraded")
            assert "uptime_seconds" in data
            # Internal details moved to /api/health/detail (auth required)
            assert "agents" not in data
            assert "scheduler" not in data

    async def test_health_live_endpoint(self):
        """GET /health/live returns ok (lightweight liveness check)."""
        from httpx import ASGITransport, AsyncClient

        from agenttel_server.main import app

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/health/live")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] == "ok"

    async def test_health_ready_endpoint(self):
        """GET /health/ready returns readiness status."""
        from httpx import ASGITransport, AsyncClient

        from agenttel_server.main import app

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/health/ready")
            assert resp.status_code == 200
            data = resp.json()
            assert data["status"] in ("ready", "not_ready")
            assert "database" in data
            assert "redis" in data

    async def test_app_lifespan_startup_shutdown(self):
        """Full lifespan context manager starts and stops cleanly."""
        from agenttel_server.main import app, lifespan

        # Create a mock active_storage returned by create_storage()
        mock_active_storage = MagicMock()
        mock_active_storage.initialize = AsyncMock()
        mock_active_storage.ensure_default_tenant = AsyncMock()
        mock_active_storage.db = MagicMock()

        # Patch out heavy dependencies so the lifespan runs quickly
        with (
            patch("agenttel_server.main.redis_client") as mock_redis,
            patch("agenttel_server.main.storage") as mock_storage,
            patch("agenttel_server.main.auth_storage") as mock_auth_storage,
            patch("agenttel_server.main.audit_logger") as mock_audit,
            patch("agenttel_server.main.task_queue") as mock_tq,
            patch("agenttel_server.main.agent_registry") as mock_registry,
            patch("agenttel_server.main.custom_agent_registry") as mock_custom_reg,
            patch("agenttel_server.main.retention_policy") as mock_retention,
            patch("agenttel_server.main.agent_scheduler") as mock_scheduler,
            patch("agenttel_server.main.settings") as mock_settings,
            patch("agenttel_server.main.register_builtin_handlers") as mock_register_handlers,
            patch("agenttel_server.main.create_storage", return_value=mock_active_storage),
            patch("agenttel_server.main.run_plugin_startup", new_callable=AsyncMock) as mock_plugin_startup,
        ):
            # Configure mock settings
            mock_settings.storage_backend = "postgres"
            mock_settings.database_url = "postgresql://localhost:5432/agenttel_test"
            mock_settings.log_level = "INFO"
            mock_settings.auth_enabled = False
            mock_settings.jwt_secret_key = "test-key"
            mock_settings.default_admin_password = "test-pw"
            mock_settings.llm_api_key = ""
            mock_settings.llm_provider = "anthropic"
            mock_settings.shutdown_drain_seconds = 0
            mock_settings.redis_url = ""
            mock_settings.retention_interval_hours = 24
            mock_settings.cors_allowed_origins = "*"
            mock_settings.frontend_url = ""
            mock_settings.demo_endpoints_enabled = False
            mock_settings.environment = "test"

            # Mock async methods
            mock_redis.initialize = AsyncMock()
            mock_redis.close = AsyncMock()
            mock_storage.close = AsyncMock()
            mock_storage.db = MagicMock()
            mock_storage.set_backend = MagicMock()
            mock_auth_storage.initialize = AsyncMock()
            mock_audit.initialize = AsyncMock()
            mock_tq.initialize = AsyncMock()
            mock_tq.start = AsyncMock()
            mock_tq.stop = AsyncMock()
            mock_registry.list_all = MagicMock(return_value=[])
            mock_custom_reg.load_from_storage = MagicMock()
            mock_custom_reg.agent_count = 0

            # The scheduler run must be an awaitable that exits quickly
            async def fake_scheduler_run():
                while mock_scheduler.is_running:
                    await asyncio.sleep(0.01)

            mock_scheduler.run = fake_scheduler_run
            mock_scheduler.is_running = True
            mock_scheduler.stop = MagicMock(side_effect=lambda: setattr(mock_scheduler, "is_running", False))

            # Retention periodic must be an awaitable
            async def fake_retention_run(db, hours):
                await asyncio.sleep(100)  # Will be cancelled

            mock_retention.run_periodic = fake_retention_run

            async with lifespan(app):
                # During lifespan — verify startup calls
                mock_redis.initialize.assert_awaited_once()
                mock_active_storage.initialize.assert_awaited_once()
                mock_storage.set_backend.assert_called_once_with(mock_active_storage)
                mock_plugin_startup.assert_awaited_once()
                mock_tq.start.assert_awaited_once()

            # After lifespan — verify shutdown calls
            mock_scheduler.stop.assert_called_once()
            mock_tq.stop.assert_awaited_once()
            mock_storage.close.assert_awaited_once()
            mock_redis.close.assert_awaited_once()


# ===========================================================================
# 6. Agent Error Handling in Lifecycle
# ===========================================================================


class TestAgentErrorHandling:
    """Tests for agent error state transitions during lifecycle."""

    async def test_consecutive_failures_pause_the_agent_for_the_tenant(self):
        """Hitting the breaker's threshold pauses the agent for this tenant: its page reads error, and
        the agent itself stays running for the others, so nothing restarts it (tests/test_agent_breaker.py).

        Shrinks the threshold so the test exercises the *mechanism* rather
        than pinning the production default.
        """
        from agenttel_server.agents.breaker import CycleBreaker

        class _FailingAgent(_StubAgent):
            async def observe(self) -> dict[str, object]:
                raise RuntimeError("Simulated observe failure")

        agent = _FailingAgent()
        agent._breaker = CycleBreaker(agent.id, threshold=3)
        agent.start()
        assert agent.status == AgentStatus.RUNNING

        for i in range(2):
            await agent.run_cycle()
            assert agent.info.status == AgentStatus.RUNNING
            assert agent.consecutive_failures == i + 1

        # Crossing the threshold pauses it for this tenant
        await agent.run_cycle()
        assert agent.info.status == AgentStatus.ERROR
        assert agent.status == AgentStatus.RUNNING
        assert agent.consecutive_failures == 3

    async def test_successful_cycle_resets_failure_count(self):
        """A successful run_cycle resets the consecutive failure counter."""
        call_count = 0

        class _FlappingAgent(_StubAgent):
            async def observe(self) -> dict[str, object]:
                nonlocal call_count
                call_count += 1
                if call_count <= 3:
                    raise RuntimeError("Transient failure")
                return {"ok": True}

        agent = _FlappingAgent()
        agent.start()

        # 3 failures
        for _ in range(3):
            await agent.run_cycle()
        assert agent.consecutive_failures == 3

        # Successful cycle
        await agent.run_cycle()
        assert agent.consecutive_failures == 0
        assert agent.status == AgentStatus.RUNNING

    async def test_run_cycle_records_last_run(self):
        """A successful run_cycle sets last_run timestamp."""
        agent = _StubAgent()
        agent.start()
        assert agent.last_run is None

        await agent.run_cycle()
        assert agent.last_run is not None

    async def test_agent_info_reflects_recent_actions(self):
        """AgentInfo.recent_actions reflects actions from run_cycle."""
        agent = _StubAgent()
        agent.start()
        agent.cycle_result = [
            AgentAction(
                id="act-1",
                agent_id="stub-agent",
                action_type="test_action",
                description="Test action",
                tenant_id=get_tenant_id(),
            )
        ]

        await agent.run_cycle()

        info = agent.info
        assert len(info.recent_actions) == 1
        assert info.recent_actions[0].id == "act-1"
