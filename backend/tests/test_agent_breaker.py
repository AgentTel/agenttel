"""The cycle breaker (agents/breaker.py), on a fake clock.

After the threshold of failed cycles in a row an agent pauses for that tenant, for 1, 5, 15 and then
60 minutes; a person is told once per episode; the agent page reads error; one cycle that works
closes it. Before, the agent went to ERROR and the scheduler restarted it on the next 1 s tick, with
the count reset, so a broken agent retried forever and nobody was told.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents import breaker as breaker_module
from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.breaker import DEFAULT_BACKOFF, CycleBreaker, parse_backoff
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.platform import prometheus
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

START = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


class FakeClock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def _gauge(metric, agent_id: str) -> float:
    return metric.labels(agent_id)._value.get()


# ---------------------------------------------------------------------------
# The breaker on its own
# ---------------------------------------------------------------------------


def test_fewer_failures_than_the_threshold_dont_pause():
    breaker = CycleBreaker("a", threshold=5, clock=FakeClock())
    assert [breaker.failed("t") for _ in range(4)] == [None] * 4
    assert not breaker.is_paused("t") and not breaker.is_tripped("t")


def test_the_waits_grow_and_the_last_repeats():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=5, clock=clock)
    for _ in range(4):
        breaker.failed("t")
    waits = []
    for _ in range(6):
        trip = breaker.failed("t")
        assert trip is not None
        waits.append(trip.paused_until - clock.now)
        assert breaker.is_paused("t")
        clock.advance(trip.paused_until - clock.now - timedelta(seconds=1))
        assert breaker.is_paused("t")  # still waiting a second before the end
        clock.advance(timedelta(seconds=1))
        assert not breaker.is_paused("t") and breaker.is_tripped("t")  # its one cycle may run
    minutes = [w / timedelta(minutes=1) for w in waits]
    assert minutes == [1, 5, 15, 60, 60, 60]


def test_a_person_is_told_once_per_episode():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=2, clock=clock)
    breaker.failed("t")
    first = breaker.failed("t")
    clock.advance(timedelta(hours=2))
    again = breaker.failed("t")
    assert first is not None and first.first
    assert again is not None and not again.first
    assert breaker.succeeded("t") is True  # recovered
    breaker.failed("t")
    next_episode = breaker.failed("t")
    assert next_episode is not None and next_episode.first
    assert next_episode.paused_until - clock.now == timedelta(minutes=1)  # the waits start again


def test_a_cycle_that_works_closes_it():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=1, clock=clock)
    breaker.failed("t")
    clock.advance(timedelta(minutes=1))
    assert breaker.succeeded("t") is True
    health = breaker.health("t")
    assert (health.consecutive_failures, health.paused_until, health.pauses) == (0, None, 0)
    assert health.last_success_at == clock.now
    assert breaker.succeeded("t") is False  # nothing to recover from


def test_each_tenant_has_its_own():
    breaker = CycleBreaker("a", threshold=1, clock=FakeClock())
    breaker.failed("broken")
    assert breaker.is_paused("broken")
    assert not breaker.is_paused("fine") and not breaker.is_tripped("fine")


def test_its_numbers_reach_prometheus_per_agent():
    clock = FakeClock()
    breaker = CycleBreaker("metrics-agent", threshold=2, clock=clock)
    breaker.succeeded("fine")
    breaker.failed("broken")
    assert _gauge(prometheus.AGENT_CONSECUTIVE_FAILURES, "metrics-agent") == 1
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "metrics-agent") == 0
    breaker.failed("broken")
    assert _gauge(prometheus.AGENT_CONSECUTIVE_FAILURES, "metrics-agent") == 2
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "metrics-agent") == 1
    assert _gauge(prometheus.AGENT_LAST_SUCCESS, "metrics-agent") == START.timestamp()
    clock.advance(timedelta(minutes=1))
    breaker.succeeded("broken")
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "metrics-agent") == 0
    assert _gauge(prometheus.AGENT_LAST_SUCCESS, "metrics-agent") == clock.now.timestamp()


@pytest.mark.parametrize(("text", "minutes"), [
    ("1,5,15,60", [1, 5, 15, 60]), ("2", [2]), ("", [1, 5, 15, 60]), ("x,0,-3", [1, 5, 15, 60]), (" 10 , 30 ", [10, 30]),
])
def test_the_waits_setting(text, minutes):
    assert [w / timedelta(minutes=1) for w in parse_backoff(text)] == minutes


def test_the_default_waits():
    assert [w / timedelta(minutes=1) for w in DEFAULT_BACKOFF] == [1, 5, 15, 60]


# ---------------------------------------------------------------------------
# An agent with it
# ---------------------------------------------------------------------------


class _Breaking(BaseAgent):
    def __init__(self) -> None:
        super().__init__("breaking-agent", "Breaking agent", "test")
        self.status = AgentStatus.RUNNING
        self.broken = True
        self.observed = 0

    async def observe(self) -> dict[str, object]:
        self.observed += 1
        if self.broken:
            raise RuntimeError("store down")
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:  # pragma: no cover - decides nothing
        raise AssertionError


@pytest.fixture
def told(monkeypatch):
    """What a person was told, by kind."""
    sent: list[tuple[str, str]] = []

    async def paused(name, agent_id, trip):
        sent.append(("paused", agent_id))

    async def recovered(name, agent_id):
        sent.append(("recovered", agent_id))

    monkeypatch.setattr("agenttel_server.agents.base.tell_paused", paused)
    monkeypatch.setattr("agenttel_server.agents.base.tell_recovered", recovered)
    return sent


def _agent(clock: FakeClock, threshold: int = 5) -> _Breaking:
    agent = _Breaking()
    agent._breaker = CycleBreaker(agent.id, threshold=threshold, clock=clock)
    return agent


async def test_an_agent_that_keeps_failing_pauses_tells_once_and_reads_error(told):
    clock = FakeClock()
    agent = _agent(clock)
    for _ in range(5):
        await agent.run_cycle()
    assert told == [("paused", agent.id)]
    assert agent.info.status == AgentStatus.ERROR
    assert agent.status == AgentStatus.RUNNING  # the agent runs on for other tenants; nothing restarts it

    # Paused: the next ticks run nothing for this tenant
    for _ in range(10):
        await agent.run_cycle()
    assert agent.observed == 5

    # The wait is over: one cycle, which fails, pauses it for longer, and nobody is told again
    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()
    assert agent.observed == 6
    assert agent.breaker.health(get_tenant_id()).paused_until == clock.now + timedelta(minutes=5)
    clock.advance(timedelta(minutes=4))
    await agent.run_cycle()
    assert agent.observed == 6
    assert told == [("paused", agent.id)]


async def test_it_recovers_by_itself_after_a_cycle_that_works(told):
    clock = FakeClock()
    agent = _agent(clock, threshold=2)
    await agent.run_cycle()
    await agent.run_cycle()
    assert agent.info.status == AgentStatus.ERROR
    agent.broken = False
    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()
    assert agent.info.status == AgentStatus.RUNNING
    assert agent.consecutive_failures == 0
    assert told == [("paused", agent.id), ("recovered", agent.id)]


async def test_one_tenant_paused_leaves_the_others_running(told):
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    mine = get_tenant_id()
    await agent.run_cycle()
    assert agent.info.status == AgentStatus.ERROR
    set_tenant_id(f"{mine}-other")
    try:
        agent.broken = False
        assert agent.info.status == AgentStatus.RUNNING
        await agent.run_cycle()
        assert agent.observed == 2
    finally:
        set_tenant_id(mine)
    assert agent.info.status == AgentStatus.ERROR


async def test_a_reactive_cycle_waits_too(told):
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    await agent.run_cycle()
    assert await agent.run_reactive_cycle() == []
    assert agent.observed == 1


async def test_the_notice_goes_to_the_bell_and_every_channel(monkeypatch):
    """Told as a high alert is: send_alert, every channel that's on, naming the agent and when it tries again."""
    calls: list[dict] = []

    async def send_alert(alert, *, recipient, event_type, every_channel=False):
        owed = alert.owed("in_app")
        calls.append({"subject": owed.subject, "severity": owed.severity, "event_type": event_type,
                      "every_channel": every_channel, "link": owed.link, "body": owed.body})
        assert await alert.taken("in_app") is True
        assert alert.owed("in_app") is None  # once

    monkeypatch.setattr("agenttel_server.platform.notifications.notification_service.send_alert", send_alert)
    trip = breaker_module.Trip(paused_until=START + timedelta(minutes=1), failures=5, first=True)
    await breaker_module.tell_paused("SLO Agent", "slo-agent", trip)
    assert len(calls) == 1
    body = calls[0].pop("body")
    assert calls[0] == {
        "subject": "SLO Agent has stopped after 5 failed cycles", "severity": "high", "event_type": "agent_error",
        "every_channel": True, "link": "/agents/slo-agent",
    }
    assert "12:01 UTC" in body


async def test_a_notice_that_cant_be_sent_leaves_the_pause(monkeypatch):
    async def down(*args, **kwargs):
        raise RuntimeError("channels unreadable")

    monkeypatch.setattr("agenttel_server.platform.notifications.notification_service.send_alert", down)
    trip = breaker_module.Trip(paused_until=START, failures=5, first=True)
    await breaker_module.tell_paused("SLO Agent", "slo-agent", trip)  # doesn't raise
