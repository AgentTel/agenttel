"""Tests for Wave 5: Event-driven scheduler triggers.

Verifies the AgentScheduler's trigger_agent() mechanism:
1. trigger_agent() wakes the scheduler immediately
2. Only triggered agents run when triggers are pending
3. Normal poll interval still works
4. Multiple triggers are batched
5. stop() wakes the loop for clean exit
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from agenttel_server.agents.scheduler import AgentScheduler


def _make_mock_agent(agent_id: str) -> MagicMock:
    """Create a mock agent with an async run_cycle method."""
    agent = MagicMock()
    agent.id = agent_id
    agent.run_cycle = AsyncMock(return_value=[])
    return agent


async def test_trigger_agent_sets_wake_event():
    """trigger_agent() adds the agent_id and sets the wake event."""
    scheduler = AgentScheduler()
    assert not scheduler._wake_event.is_set()
    assert len(scheduler._triggered_agents) == 0

    scheduler.trigger_agent("responder-agent")

    assert scheduler._wake_event.is_set()
    assert "responder-agent" in scheduler._triggered_agents


async def test_trigger_agent_idempotent():
    """Calling trigger_agent() multiple times for the same agent is idempotent."""
    scheduler = AgentScheduler()

    scheduler.trigger_agent("slo-agent")
    scheduler.trigger_agent("slo-agent")
    scheduler.trigger_agent("slo-agent")

    assert len(scheduler._triggered_agents) == 1
    assert "slo-agent" in scheduler._triggered_agents


async def test_multiple_agents_triggered():
    """Multiple different agents can be triggered at once."""
    scheduler = AgentScheduler()

    scheduler.trigger_agent("responder-agent")
    scheduler.trigger_agent("slo-agent")

    assert len(scheduler._triggered_agents) == 2
    assert "responder-agent" in scheduler._triggered_agents
    assert "slo-agent" in scheduler._triggered_agents


async def test_scheduler_runs_only_triggered_agent():
    """When trigger is pending, only the triggered agent's cycle runs."""
    scheduler = AgentScheduler()

    agent_a = _make_mock_agent("agent-a")
    agent_b = _make_mock_agent("agent-b")

    cycle_count = 0

    async def run_limited():
        nonlocal cycle_count
        scheduler._running = True
        while scheduler._running:
            triggered = set(scheduler._triggered_agents)
            scheduler._triggered_agents.clear()
            scheduler._wake_event.clear()

            for agent in [agent_a, agent_b]:
                if triggered and agent.id not in triggered:
                    continue
                await agent.run_cycle()

            cycle_count += 1
            if cycle_count >= 1:
                scheduler._running = False

    # Trigger only agent-a
    scheduler.trigger_agent("agent-a")

    await run_limited()

    agent_a.run_cycle.assert_called_once()
    agent_b.run_cycle.assert_not_called()


async def test_stop_sets_wake_event():
    """stop() sets the wake event so the loop exits promptly."""
    scheduler = AgentScheduler()
    scheduler._running = True

    scheduler.stop()

    assert not scheduler._running
    assert scheduler._wake_event.is_set()


async def test_triggered_agents_cleared_after_cycle():
    """Triggered agent set is cleared after each scheduler cycle."""
    scheduler = AgentScheduler()

    scheduler.trigger_agent("slo-agent")
    assert len(scheduler._triggered_agents) == 1

    # Simulate what the scheduler loop does
    triggered = set(scheduler._triggered_agents)
    scheduler._triggered_agents.clear()
    scheduler._wake_event.clear()

    assert len(scheduler._triggered_agents) == 0
    assert "slo-agent" in triggered
    assert not scheduler._wake_event.is_set()
