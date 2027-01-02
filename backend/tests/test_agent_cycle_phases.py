"""Each agent cycle phase timed on /metrics, a scheduled cycle's lateness, and a cycle that overruns its interval.

Every check is a delta from a reading taken in the same test, and each test makes its own cycles, so they pass alone
and in any order. The global ``time.monotonic`` is never patched (asyncio's loop clock reads it): the scheduler's
lateness is read with a clock put in place of the scheduler module's own ``time``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families

from agenttel_server.agents import scheduler as scheduler_module
from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

PHASES = ("observe", "reason", "decide", "act", "learn")
# What each phase of a worked cycle awaits, in seconds: each one different, so a phase timed as another shows.
WAITS = {"observe": 0.05, "reason": 0.06, "decide": 0.07, "act": 0.08, "learn": 0.09}


def _value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _phases(agent_id: str) -> dict[str, tuple[float, float]]:
    """Each phase's (count, sum) under the agent."""
    return {
        p: (_value("agenttel_agent_phase_seconds_count", agent=agent_id, phase=p),
            _value("agenttel_agent_phase_seconds_sum", agent=agent_id, phase=p))
        for p in PHASES
    }


def _counted(before: dict, after: dict) -> dict[str, float]:
    return {p: after[p][0] - before[p][0] for p in PHASES}


class _Agent(BaseAgent):
    """A scripted cycle: what each phase awaits, what observe returns, and which phase raises."""

    def __init__(self, *, waits: dict[str, float] | None = None, observations=None, fail_in: str | None = None,
                 interval: int = 30) -> None:
        super().__init__(agent_id=f"phases-{uuid.uuid4().hex[:8]}", name="Phases", description="A stub",
                         runtime=MagicMock())
        self.config = AgentConfig(loop_interval_seconds=interval, enabled=True)
        self.status = AgentStatus.RUNNING
        self._waits = waits or {}
        self._observations = {"x": 1} if observations is None else observations
        self._fail_in = fail_in

    async def _phase(self, name: str) -> None:
        if self._waits.get(name):
            await asyncio.sleep(self._waits[name])
        if self._fail_in == name:
            raise RuntimeError(f"{name} broke")

    async def observe(self):
        await self._phase("observe")
        return self._observations

    async def reason(self, observations):
        await self._phase("reason")
        return {"seen": observations}

    async def decide(self, analysis):
        await self._phase("decide")
        return [AgentAction(id=f"a-{uuid.uuid4().hex[:6]}", agent_id=self.id, action_type="phases_test",
                            description="test", tenant_id=get_tenant_id())]

    async def act(self, action):
        await self._phase("act")
        action.status = "executed"
        return action

    async def learn(self, actions):
        await self._phase("learn")


# --- phases ------------------------------------------------------------------------------------------------------


async def test_a_worked_cycle_times_each_of_its_phases(isolated_test_tenant):
    agent = _Agent(waits=WAITS)
    before = _phases(agent.id)
    cycles = _value("agenttel_agent_cycle_seconds_count", agent=agent.id)
    ok = _value("agenttel_agent_cycles_total", agent=agent.id, outcome="ok")

    await agent.run_cycle()

    after = _phases(agent.id)
    assert _counted(before, after) == dict.fromkeys(PHASES, 1)
    for p in PHASES:
        assert after[p][1] - before[p][1] >= WAITS[p], p
    # What this sits beside: the whole cycle's duration and its outcome, one each
    assert _value("agenttel_agent_cycle_seconds_count", agent=agent.id) == cycles + 1
    assert _value("agenttel_agent_cycles_total", agent=agent.id, outcome="ok") == ok + 1


async def test_only_the_phases_that_ran_are_timed(isolated_test_tenant):
    idle = _Agent(observations={})
    before = _phases(idle.id)
    await idle.run_cycle()
    assert _counted(before, _phases(idle.id)) == {"observe": 1, "reason": 0, "decide": 0, "act": 0, "learn": 0}

    reused = _Agent()
    await reused.run_cycle()
    before = _phases(reused.id)
    await reused.run_cycle()  # the same observations: the analysis is reused, so no reason phase
    assert _counted(before, _phases(reused.id)) == {"observe": 1, "reason": 0, "decide": 1, "act": 1, "learn": 1}

    failing = _Agent(waits={"decide": 0.05}, fail_in="decide")
    before = _phases(failing.id)
    await failing.run_cycle()
    after = _phases(failing.id)
    assert _counted(before, after) == {"observe": 1, "reason": 1, "decide": 1, "act": 0, "learn": 0}
    assert after["decide"][1] - before["decide"][1] >= 0.05  # a phase that raised is timed too


async def test_a_reactive_cycle_times_its_phases_the_same_way(isolated_test_tenant):
    agent = _Agent(waits=WAITS)
    before = _phases(agent.id)

    await agent.run_reactive_cycle()

    after = _phases(agent.id)
    assert _counted(before, after) == dict.fromkeys(PHASES, 1)
    for p in PHASES:
        assert after[p][1] - before[p][1] >= WAITS[p], p


# --- over its interval -------------------------------------------------------------------------------------------


def _overruns(caplog, agent_id: str) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and agent_id in r.getMessage() and "longer than" in r.getMessage()]


async def test_a_scheduled_cycle_longer_than_its_interval_is_counted_and_logged(caplog, isolated_test_tenant):
    caplog.set_level(logging.WARNING)

    def over(agent: _Agent) -> float:
        return _value("agenttel_agent_cycles_over_interval_total", agent=agent.id)

    # Over: 1.2 s against a 1 s interval
    slow = _Agent(waits={"observe": 1.2}, interval=1)
    before = over(slow)
    await slow.run_cycle()
    assert over(slow) == before + 1
    [line] = _overruns(caplog, slow.id)
    assert isolated_test_tenant in line
    assert "longer than its 1 s interval" in line
    took = float(re.search(r"took (\d+(?:\.\d+)?) s", line).group(1))
    assert 1.1 <= took < 5

    # Under: 0.3 s against 1 s (a slip of milliseconds for seconds counts this one)
    quick = _Agent(waits={"observe": 0.3}, interval=1)
    before = over(quick)
    await quick.run_cycle()
    assert over(quick) == before
    assert _overruns(caplog, quick.id) == []

    # A reactive cycle isn't on the schedule: neither
    reactive = _Agent(waits={"observe": 1.2}, interval=1)
    before = over(reactive)
    await reactive.run_reactive_cycle()
    assert over(reactive) == before
    assert _overruns(caplog, reactive.id) == []

    # A failed cycle spent its time too: counted
    failed = _Agent(waits={"observe": 1.2}, fail_in="observe", interval=1)
    before = over(failed)
    await failed.run_cycle()
    assert over(failed) == before + 1
    assert len(_overruns(caplog, failed.id)) == 1


# --- lateness ----------------------------------------------------------------------------------------------------


class _Clock:
    """The scheduler module's ``time``: ``monotonic()`` reads ``now``, then moves it by ``step`` (negative: each read
    earlier than the last, to show a lateness below zero is never observed)."""

    def __init__(self, now: float, step: float = 0.0) -> None:
        self.now, self.step = now, step

    def monotonic(self) -> float:
        value = self.now
        self.now += self.step
        return value


class _Scheduled:
    """An agent as the scheduler sees it; its cycle stops the scheduler."""

    def __init__(self, scheduler: AgentScheduler, interval: int) -> None:
        self.id = f"lag-{uuid.uuid4().hex[:8]}"
        self.config = AgentConfig(loop_interval_seconds=interval)
        self.runs_for_tenant = True
        self.status = AgentStatus.RUNNING
        self.ran = asyncio.Event()
        self._scheduler = scheduler

    async def run_cycle(self) -> list:
        self._scheduler.stop()
        self.ran.set()
        return []

    async def audit_actions(self, actions: list) -> None:
        pass

    async def announce_actions(self, actions: list, tenant_id: str) -> None:
        pass


async def _one_tick(monkeypatch, tenant: str, clock: _Clock, *, last: float | None, triggered: bool = False,
                    interval: int = 60) -> str:
    """One scheduler tick for one agent and tenant; returns the agent's id."""
    scheduler = AgentScheduler()
    agent = _Scheduled(scheduler, interval)
    monkeypatch.setattr(scheduler_module, "time", clock)
    monkeypatch.setattr(scheduler_module, "agent_registry",
                        SimpleNamespace(list_all=list, get=lambda _id: None, running_agents=[agent]))
    monkeypatch.setattr(scheduler, "_get_tenant_ids", AsyncMock(return_value=[tenant]))
    monkeypatch.setattr(scheduler, "_reload_settings", AsyncMock())
    if last is not None:
        scheduler._last_run[(agent.id, tenant)] = last
    if triggered:
        scheduler.trigger_agent(agent.id)
    running = asyncio.create_task(scheduler.run())
    try:
        await asyncio.wait_for(agent.ran.wait(), 10)
    finally:
        scheduler.stop()
        await asyncio.wait_for(running, 10)
    monkeypatch.undo()
    return agent.id


def _lag(agent_id: str) -> tuple[float, float]:
    return (_value("agenttel_agent_cycle_lag_seconds_count", agent=agent_id),
            _value("agenttel_agent_cycle_lag_seconds_sum", agent=agent_id))


async def test_the_scheduler_times_how_late_a_cycle_starts(monkeypatch, isolated_test_tenant):
    # Last started at 100 with a 60 s interval, so due at 160; this tick starts it at 172: 12 s late
    late = await _one_tick(monkeypatch, isolated_test_tenant, _Clock(172.0), last=100.0)
    assert _lag(late) == (1, 12.0)

    # A first run has no due time: nothing observed
    first = await _one_tick(monkeypatch, isolated_test_tenant, _Clock(172.0), last=None)
    assert _lag(first) == (0, 0)

    # A triggered run is outside the schedule: nothing observed
    triggered = await _one_tick(monkeypatch, isolated_test_tenant, _Clock(130.0), last=100.0, triggered=True)
    assert _lag(triggered) == (0, 0)

    # Due on the tick's reading, with each later reading earlier still: observed as on time, never below zero
    early = await _one_tick(monkeypatch, isolated_test_tenant, _Clock(160.0, step=-0.5), last=100.0)
    assert _lag(early) == (1, 0.0)


# --- labels ------------------------------------------------------------------------------------------------------


async def test_the_new_families_carry_no_tenant_label(client, monkeypatch, isolated_test_tenant):
    await _Agent().run_cycle()
    await _Agent(waits={"observe": 1.2}, interval=1).run_cycle()
    await _one_tick(monkeypatch, isolated_test_tenant, _Clock(172.0), last=100.0)
    set_tenant_id(isolated_test_tenant)

    response = await client.get("/metrics")

    assert response.status_code == 200
    families = {f.name: f for f in text_string_to_metric_families(response.text)}
    new = {"agenttel_agent_phase_seconds", "agenttel_agent_cycle_lag_seconds", "agenttel_agent_cycles_over_interval"}
    assert new <= set(families)
    labels = {label for name in new for sample in families[name].samples for label in sample.labels}
    assert labels, "the families have samples"
    assert not any("tenant" in label for label in labels)
