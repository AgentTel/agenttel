"""The cycle breaker (agents/breaker.py), on a fake clock.

After the threshold of failed cycles in a row an agent pauses for that tenant, for 1, 5, 15 and then
60 minutes; a person is told once per episode (sent again on each pause until the bell or a channel
takes it); the agent page reads error, in the API's process too; one whole cycle that works, learn()
included, closes it; a tenant no tick sees for long is forgotten. Before, the agent went to ERROR and the scheduler restarted it on the next 1 s tick, with
the count reset, so a broken agent retried forever and nobody was told.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents import breaker as breaker_module
from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.breaker import (
    DEFAULT_BACKOFF,
    CycleBreaker,
    CycleHealth,
    PausedNotice,
    parse_backoff,
)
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


async def _taken_notice() -> PausedNotice:
    notice = PausedNotice(subject="s", body="b", link="/agents/a")
    assert await notice.taken("in_app")
    return notice


async def test_a_person_is_told_once_per_episode():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=2, clock=clock)
    breaker.failed("t")
    first = breaker.failed("t")
    assert first is not None and first.first and first.tell
    breaker.health("t").notice = await _taken_notice()
    clock.advance(timedelta(hours=2))
    again = breaker.failed("t")
    assert again is not None and not again.first and not again.tell
    assert breaker.succeeded("t") is True  # recovered
    assert breaker.health("t").notice is None
    breaker.failed("t")
    next_episode = breaker.failed("t")
    assert next_episode is not None and next_episode.first and next_episode.tell
    assert next_episode.paused_until - clock.now == timedelta(minutes=1)  # the waits start again


def test_a_notice_nobody_took_is_due_again_on_the_next_pause():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=1, clock=clock)
    assert breaker.failed("t").tell
    breaker.health("t").notice = PausedNotice(subject="s", body="b", link="/agents/a")  # sent, taken by nobody
    clock.advance(timedelta(minutes=1))
    assert breaker.failed("t").tell


async def test_a_channel_that_missed_it_is_owed_it_again():
    notice = await _taken_notice()
    assert await notice.taken("slack-1")
    await notice.not_sent("slack-1")
    assert notice.owed("slack-1") is not None and notice.owed("in_app") is None
    await notice.not_sent("in_app")
    assert not notice.reached_anyone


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


def test_its_numbers_have_a_series_from_the_start():
    CycleBreaker("fresh-agent", clock=FakeClock())
    assert _gauge(prometheus.AGENT_LAST_SUCCESS, "fresh-agent") == 0  # never succeeded yet
    assert _gauge(prometheus.AGENT_CONSECUTIVE_FAILURES, "fresh-agent") == 0
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "fresh-agent") == 0


def test_a_tenant_no_tick_sees_is_forgotten_and_its_numbers_go():
    clock = FakeClock()
    breaker = CycleBreaker("stale-agent", threshold=1, clock=clock)
    cycle = timedelta(seconds=30)
    breaker.tick("gone", cycle)
    breaker.failed("gone")
    breaker.tick("here", cycle)
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "stale-agent") == 1
    assert _gauge(prometheus.AGENT_CONSECUTIVE_FAILURES, "stale-agent") == 1
    clock.advance(breaker.longest_wait + cycle)  # just within: still kept
    breaker.tick("here", cycle)
    assert breaker.is_tripped("gone")
    clock.advance(timedelta(seconds=1))
    breaker.tick("here", cycle)
    assert not breaker.is_tripped("gone") and "gone" not in breaker._by_tenant
    assert _gauge(prometheus.AGENT_TENANTS_PAUSED, "stale-agent") == 0
    assert _gauge(prometheus.AGENT_CONSECUTIVE_FAILURES, "stale-agent") == 0


def test_a_tick_while_paused_keeps_the_tenant():
    clock = FakeClock()
    breaker = CycleBreaker("a", threshold=1, clock=clock)
    breaker.failed("t")
    for _ in range(200):
        clock.advance(timedelta(minutes=1))
        breaker.tick("t", timedelta(seconds=30))
    assert breaker.is_tripped("t")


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

    async def paused(name, agent_id, trip, health):
        sent.append(("paused", agent_id))
        health.notice = await _taken_notice()  # the bell took it

    async def recovered(name, agent_id):
        sent.append(("recovered", agent_id))

    monkeypatch.setattr("agenttel_server.agents.base.tell_paused", paused)
    monkeypatch.setattr("agenttel_server.agents.base.tell_recovered", recovered)
    return sent


# What a test's breakers allow a cycle to wait on a call (cycle_allowance)
ALLOWANCE = timedelta(minutes=2)


def _agent(clock: FakeClock, threshold: int = 5) -> _Breaking:
    agent = _Breaking()
    agent._breaker = CycleBreaker(agent.id, threshold=threshold, clock=clock, cycle_allowance=ALLOWANCE)
    return agent


def _key_ttl(pause: timedelta, cycle: timedelta = timedelta(seconds=30)) -> int:
    """The shared key's life: the rest of the pause, two cycle intervals and the allowance."""
    return int((pause + 2 * cycle + ALLOWANCE).total_seconds())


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


class _FailsToLearn(_Breaking):
    async def learn(self, executed: list[AgentAction]) -> None:
        raise RuntimeError("memory down")


async def test_a_cycle_that_fails_in_learn_is_a_failed_cycle(told):
    clock = FakeClock()
    agent = _FailsToLearn()
    agent._breaker = CycleBreaker(agent.id, threshold=2, clock=clock)
    agent.broken = False
    agent.observe = _observes_something  # type: ignore[method-assign]
    await agent.run_cycle()
    assert agent.consecutive_failures == 1
    assert agent.last_run is None  # never a cycle that worked
    await agent.run_cycle()
    assert agent.info.status == AgentStatus.ERROR
    assert told == [("paused", agent.id)]


async def _observes_something() -> dict[str, object]:
    return {"requests": 1}


async def test_a_notice_nobody_took_is_sent_again_on_the_next_pause_only(monkeypatch):
    """Every channel failing leaves it owed: the next pause sends it again, once; the ticks between send nothing."""
    sends: list[str] = []

    async def send_alert(alert, *, recipient, event_type, every_channel=False):
        sends.append(alert.owed("in_app").body)
        if len(sends) == 1:
            assert await alert.taken("in_app")
            await alert.not_sent("in_app")  # the bell couldn't be written
            return
        assert await alert.taken("in_app")

    monkeypatch.setattr("agenttel_server.platform.notifications.notification_service.send_alert", send_alert)
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    await agent.run_cycle()
    assert len(sends) == 1
    for _ in range(5):
        await agent.run_cycle()  # paused: nothing runs, nothing is sent
    assert len(sends) == 1
    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()  # its one cycle fails: the next pause, and the notice again, worded for it
    assert len(sends) == 2 and "12:06 UTC" in sends[1]
    clock.advance(timedelta(minutes=5))
    await agent.run_cycle()
    assert len(sends) == 2  # taken now: not again


class _FakeRedis:
    configured = True

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int | None] = {}
        self.writes = 0

    async def get(self, key: str) -> str | None:
        return self.data.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.data[key], self.ttl[key] = value, ex
        self.writes += 1
        return True

    async def delete(self, key: str) -> bool:
        self.data.pop(key, None)
        return True


async def test_the_api_process_reads_error_from_the_one_running_cycles(told, monkeypatch):
    """Under split roles the worker runs cycles and the API serves the page: the worker writes the tenant's
    breaker to Redis, the API reads it before it answers (registry.read_shared_breakers). The API process's agent
    is as an api-only process has it: registered to serve its state, never started (main.py)."""
    from agenttel_server.agents.registry import AgentRegistry

    redis = _FakeRedis()
    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", redis)
    clock = FakeClock()
    worker = _agent(clock, threshold=1)
    api = _agent(clock, threshold=1)
    api.status = AgentStatus.STOPPED  # an api process starts no agent: only the worker does
    registry = AgentRegistry()
    registry._agents[api.id] = api  # as register() keeps it, without its executor

    await worker.run_cycle()
    key = f"agenttel:agent-breaker:{worker.id}:{get_tenant_id()}"
    assert key in redis.data
    assert redis.ttl[key] == _key_ttl(timedelta(minutes=1))  # the pause it's in, the first: 1 minute
    assert registry.get(api.id).info.status == AgentStatus.STOPPED  # not read yet
    await registry.read_shared_breakers()
    assert registry.get(api.id).info.status == AgentStatus.ERROR

    worker.broken = False
    clock.advance(timedelta(minutes=1))
    await worker.run_cycle()
    assert key not in redis.data
    await registry.read_shared_breakers()
    assert registry.get(api.id).info.status == AgentStatus.STOPPED


async def test_a_redis_that_fails_keeps_the_last_read(told, monkeypatch):
    class _Down(_FakeRedis):
        async def get(self, key: str) -> str | None:
            raise ConnectionError("redis down")

    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", _Down())
    agent = _agent(FakeClock(), threshold=1)
    agent.breaker._shared_tripped[get_tenant_id()] = True
    await agent.breaker.refresh_shared(get_tenant_id())  # doesn't raise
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
    trip = breaker_module.Trip(paused_until=START + timedelta(minutes=1), failures=5, first=True, tell=True)
    health = CycleHealth()
    await breaker_module.tell_paused("SLO Agent", "slo-agent", trip, health)
    assert len(calls) == 1 and health.told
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
    trip = breaker_module.Trip(paused_until=START, failures=5, first=True, tell=True)
    health = CycleHealth()
    await breaker_module.tell_paused("SLO Agent", "slo-agent", trip, health)  # doesn't raise
    assert not health.told  # so the next pause sends it again


async def test_the_shared_key_lasts_the_pause_its_in(told, monkeypatch):
    redis = _FakeRedis()
    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", redis)
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    key = f"agenttel:agent-breaker:{agent.id}:{get_tenant_id()}"

    await agent.run_cycle()  # paused 1 minute
    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()  # its one cycle fails: paused 5 minutes
    assert redis.ttl[key] == _key_ttl(timedelta(minutes=5))


def test_the_shared_key_allows_for_the_longest_call_by_default(monkeypatch):
    """Every attempt timing out, the longest wait between each with its jitter (1.5 times), and the fallback's call."""
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "llm_retry_max_attempts", 3)
    monkeypatch.setattr(settings, "llm_timeout_seconds", 120.0)
    monkeypatch.setattr(settings, "llm_retry_max_delay", 10.0)
    assert CycleBreaker("a").cycle_allowance == timedelta(seconds=3 * 120 + 2 * 1.5 * 10 + 120)


async def test_a_paused_tick_writes_the_key_again_only_past_half_its_life(told, monkeypatch):
    """Ticks before half the key's life ask nothing of Redis; one past it writes the key again."""
    redis = _FakeRedis()
    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", redis)
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    key = f"agenttel:agent-breaker:{agent.id}:{get_tenant_id()}"

    await agent.run_cycle()  # paused 1 minute
    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()  # its one cycle fails: paused 5 minutes, the key for 5 + 1 + 2
    assert redis.ttl[key] == _key_ttl(timedelta(minutes=5))
    writes = redis.writes

    clock.advance(timedelta(minutes=1))
    await agent.run_cycle()  # paused, before half the key's life: nothing written
    assert redis.writes == writes
    clock.advance(timedelta(minutes=3))
    await agent.run_cycle()  # half its life gone: written again
    assert agent.observed == 2
    assert redis.writes == writes + 1
    assert redis.ttl[key] == _key_ttl(timedelta(minutes=1))


async def test_a_paused_tick_writes_the_key_again_at_once_when_the_cycle_interval_changed(told, monkeypatch):
    """A tenant that lengthens its cycle interval while paused: the next tick writes the key with it, however young
    the key is, so it still lasts until the tenant's next cycle can run."""
    redis = _FakeRedis()
    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", redis)
    clock = FakeClock()
    agent = _agent(clock, threshold=1)
    key = f"agenttel:agent-breaker:{agent.id}:{get_tenant_id()}"

    await agent.run_cycle()  # paused 1 minute
    writes = redis.writes
    agent.config = agent.config.model_copy(update={"loop_interval_seconds": 600})
    clock.advance(timedelta(seconds=30))
    await agent.run_cycle()  # paused: runs nothing, writes the key again with the new interval
    assert agent.observed == 1
    assert redis.writes == writes + 1
    assert redis.ttl[key] == _key_ttl(timedelta(seconds=30), cycle=timedelta(seconds=600))
    clock.advance(timedelta(seconds=10))
    await agent.run_cycle()  # the same interval, the key young: nothing written
    assert redis.writes == writes + 1


async def test_a_redis_that_hangs_doesnt_hold_the_tick(told, monkeypatch, caplog):
    """Each Redis call gives up after REDIS_TIMEOUT_SECONDS: the tick goes on, a warning says what failed, and the
    next paused tick tries the write again."""
    import asyncio
    import time

    class _Hung(_FakeRedis):
        async def set(self, key: str, value: str, ex: int | None = None) -> bool:
            await asyncio.sleep(60)
            return True

    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", _Hung())
    monkeypatch.setattr(breaker_module, "REDIS_TIMEOUT_SECONDS", 0.05)
    clock = FakeClock()
    agent = _agent(clock, threshold=1)

    started = time.perf_counter()
    await agent.run_cycle()  # paused: its write hangs and is given up
    await agent.run_cycle()  # paused tick: nothing was written, so it tries again, and gives up again
    assert time.perf_counter() - started < 1
    assert any("TimeoutError" in r.getMessage() for r in caplog.records)


async def test_a_key_an_earlier_process_left_goes_with_the_first_cycle_that_works(told, monkeypatch):
    """A worker that paused the agent and then stopped leaves its key: the next one, which never saw it paused,
    clears it on its first cycle that works, and doesn't ask Redis again on the ones after."""
    redis = _FakeRedis()
    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", redis)
    agent = _agent(FakeClock(), threshold=1)
    agent.broken = False
    key = f"agenttel:agent-breaker:{agent.id}:{get_tenant_id()}"
    redis.data[key] = "{}"

    await agent.run_cycle()
    assert key not in redis.data
    deletes: list[str] = []

    async def counted(key: str) -> bool:
        deletes.append(key)
        return True

    redis.delete = counted
    await agent.run_cycle()
    assert deletes == []


async def test_a_redis_thats_down_is_warned_about_once_a_minute(told, monkeypatch, caplog):
    import logging

    class _Down(_FakeRedis):
        async def get(self, key: str) -> str | None:
            raise ConnectionError("redis down")

    monkeypatch.setattr("agenttel_server.platform.redis_client.redis_client", _Down())
    clock = FakeClock()
    breaker = _agent(clock, threshold=1).breaker
    caplog.set_level(logging.DEBUG, logger="agenttel_server.agents.breaker")

    def warnings() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.levelno == logging.WARNING]

    for _ in range(50):
        await breaker.refresh_shared(get_tenant_id())
    assert len(warnings()) == 1 and warnings()[0].exc_info  # the first, with its trace

    clock.advance(timedelta(seconds=61))
    for _ in range(50):
        await breaker.refresh_shared(get_tenant_id())
    assert len(warnings()) == 2 and not warnings()[1].exc_info  # a minute on: one more, no trace
    assert all("ConnectionError: redis down" in r.getMessage() for r in warnings())  # what failed, each time
