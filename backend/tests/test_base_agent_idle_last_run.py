"""Regression tests for a stale last_run on an idle error-budget-agent.

`BaseAgent.run_cycle` previously skipped the `last_run` update on the
no-observations early-return path. An idle agent (cycling normally, no
work to do for the active tenant) looked identical to a broken agent
that the scheduler never called.

After the fix:
- No observations → cycle is "complete (idle)" → last_run advances
- Observations + normal completion → last_run advances (unchanged)
- Exception in observe/reason/decide/act → last_run does NOT advance
  (this preserves the "agent is broken" signal)
- Agent not RUNNING → last_run does NOT advance (unchanged)

Unit-level — no DB required.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.platform.context import get_tenant_id

pytestmark = pytest.mark.asyncio


class _StubAgent(BaseAgent):
    """Concrete agent whose observe()/reason()/decide()/act() are programmable."""

    def __init__(self, observations=None, observe_raises=False, action_count=0):
        super().__init__(
            agent_id="stub-last-run",
            name="Stub Last-Run Agent",
            description="Unit-test stub",
            runtime=MagicMock(),
        )
        self._observations = observations if observations is not None else {}
        self._observe_raises = observe_raises
        self._action_count = action_count

    async def observe(self):
        if self._observe_raises:
            raise RuntimeError("simulated observe failure")
        return self._observations

    async def reason(self, observations):
        return {"analysis": "ok"}

    async def decide(self, analysis):
        return [
            AgentAction(
                id=f"action-{i}",
                agent_id=self.id,
                action_type="test_action",
                description=f"act #{i}",
                status="proposed",
                tenant_id=get_tenant_id(),
            )
            for i in range(self._action_count)
        ]

    async def act(self, action):
        action.status = "executed"
        return action

    async def learn(self, actions):
        return None


async def test_last_run_advances_on_no_observations():
    """Idle cycle (observe returns empty dict) must advance last_run."""
    agent = _StubAgent(observations={})
    agent.status = AgentStatus.RUNNING
    assert agent.last_run is None

    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    actions = await agent.run_cycle()

    assert actions == []
    assert agent.last_run is not None
    assert agent.last_run >= before


async def test_last_run_advances_on_normal_completion():
    """Cycle with observations + actions advances last_run as before."""
    agent = _StubAgent(observations={"foo": 1}, action_count=1)
    agent.status = AgentStatus.RUNNING

    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    actions = await agent.run_cycle()

    assert len(actions) == 1
    assert agent.last_run is not None
    assert agent.last_run >= before


async def test_last_run_does_not_advance_on_observe_exception():
    """Exception in observe() must leave last_run stale — preserves the
    'agent is broken' signal vs the 'no work to do' signal."""
    agent = _StubAgent(observe_raises=True)
    agent.status = AgentStatus.RUNNING
    assert agent.last_run is None

    actions = await agent.run_cycle()

    assert actions == []
    assert agent.last_run is None
    assert agent._consecutive_failures == 1


async def test_last_run_unchanged_when_not_running():
    """run_cycle short-circuits when agent is STOPPED — must not advance."""
    agent = _StubAgent(observations={"foo": 1})
    agent.status = AgentStatus.STOPPED

    actions = await agent.run_cycle()

    assert actions == []
    assert agent.last_run is None


async def test_repeated_idle_cycles_keep_advancing():
    """Each idle tick must advance the timestamp, not freeze on the first tick."""
    agent = _StubAgent(observations={})
    agent.status = AgentStatus.RUNNING

    await agent.run_cycle()
    first = agent.last_run
    assert first is not None

    # Tiny pause so the wall clock moves.
    import asyncio
    await asyncio.sleep(0.01)

    await agent.run_cycle()
    second = agent.last_run
    assert second is not None
    assert second > first
