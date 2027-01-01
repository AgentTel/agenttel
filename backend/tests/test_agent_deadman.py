"""The dead-man check (agents/deadman.py): an agent that runs for a tenant and has had no cycle work for
AGENT_DEADMAN_INTERVALS of its intervals is told to a person once, through send_alert on every channel; the bell
says when it works again; a paused agent isn't told twice; and Prometheus has the silent and waiting counts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.breaker import CycleBreaker
from agenttel_server.agents.deadman import DeadManCheck, SilentNotice
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.platform import prometheus
from agenttel_server.platform.context import get_tenant_id

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc)
INTERVAL = 60


class _Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class _Agent(BaseAgent):
    def __init__(self, clock: _Clock, agent_id: str = "deadman-test-agent") -> None:
        super().__init__(agent_id, "Dead-man test agent", "An agent for dead-man tests")
        self.status = AgentStatus.RUNNING
        self.config = AgentConfig(loop_interval_seconds=INTERVAL)
        self._breaker = CycleBreaker(self.id, threshold=2, clock=clock, cycle_allowance=timedelta(seconds=30))

    async def observe(self):
        return {}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return []

    async def act(self, action):
        return action

    async def learn(self, actions):
        return None


class _Sent:
    """What the check hands to the notification service: each alert, and each line on the bell."""

    def __init__(self, reach: bool = True) -> None:
        self.reach = reach
        self.alerts: list[tuple[SilentNotice, dict]] = []
        self.bell: list[tuple[str, str]] = []

    async def send_alert(self, alert, *, recipient, event_type, every_channel=False):
        self.alerts.append((alert, {"recipient": recipient, "event_type": event_type, "every_channel": every_channel}))
        if self.reach:
            await alert.taken("in_app")

    async def send(self, channel, recipient, subject, body, **kwargs):
        self.bell.append((channel, subject))


@pytest.fixture
def clock():
    return _Clock()


@pytest.fixture
def agent(clock):
    return _Agent(clock)


@pytest.fixture
def sent(monkeypatch):
    from agenttel_server.platform.notifications import notification_service

    out = _Sent()
    monkeypatch.setattr(notification_service, "send_alert", out.send_alert)
    monkeypatch.setattr(notification_service, "send", out.send)
    return out


def _check(agent, clock, intervals: int = 3) -> DeadManCheck:
    return DeadManCheck(lambda: [agent], intervals=intervals, clock=clock)


# Allowed: 3 intervals of 60 s (the default) plus the breaker's 30 s allowance for one cycle's calls
ALLOWED = 3 * INTERVAL + 30


async def test_an_agent_whose_cycles_work_is_never_told(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    for _ in range(20):
        agent.breaker.succeeded(tenant)
        assert await check.check([tenant]) == []
        clock.advance(INTERVAL)
    assert sent.alerts == [] and sent.bell == []


async def test_silent_for_its_intervals_it_is_told_once_on_every_channel(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    agent.breaker.succeeded(tenant)
    assert await check.check([tenant]) == []
    clock.advance(ALLOWED)
    assert await check.check([tenant]) == []  # at the limit: not yet
    clock.advance(1)
    assert await check.check([tenant]) == [(agent.id, tenant)]
    [(notice, how)] = sent.alerts
    assert how == {"recipient": "ops-team", "event_type": "agent_error", "every_channel": True}
    alert = notice.owed("slack-1")
    assert alert.subject == "Dead-man test agent hasn't finished a cycle since 09:00 UTC"
    assert alert.severity == "high" and alert.link == f"/agents/{agent.id}"
    assert "every 60 seconds" in alert.body and "3 of them" in alert.body
    for _ in range(5):
        clock.advance(INTERVAL)
        assert await check.check([tenant]) == [(agent.id, tenant)]
    assert len(sent.alerts) == 1


async def test_one_that_never_worked_waits_from_when_the_check_first_saw_it(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    assert await check.check([tenant]) == []
    clock.advance(ALLOWED + 1)
    assert await check.check([tenant]) == [(agent.id, tenant)]
    [(notice, _)] = sent.alerts
    assert "since the server started" in notice.owed("slack-1").body


async def test_a_notice_that_reached_nobody_is_sent_again(agent, clock, sent):
    sent.reach = False
    check = _check(agent, clock)
    tenant = get_tenant_id()
    await check.check([tenant])
    clock.advance(ALLOWED + 1)
    await check.check([tenant])
    clock.advance(INTERVAL)
    await check.check([tenant])
    assert len(sent.alerts) == 2
    assert sent.alerts[0][0] is sent.alerts[1][0]  # the same notice, still owed
    sent.reach = True
    clock.advance(INTERVAL)
    await check.check([tenant])
    clock.advance(INTERVAL)
    await check.check([tenant])
    assert len(sent.alerts) == 3


async def test_a_cycle_that_works_again_says_so_on_the_bell_and_ends_the_notice(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    await check.check([tenant])
    clock.advance(ALLOWED + 1)
    await check.check([tenant])
    [(notice, _)] = sent.alerts
    assert await notice.still_wanted("slack-1")
    agent.breaker.succeeded(tenant)
    assert await check.check([tenant]) == []
    assert sent.bell == [("in_app", "Dead-man test agent is finishing cycles again")]
    assert not await notice.still_wanted("slack-1")  # a channel still owed it isn't sent it late
    clock.advance(ALLOWED + 1)
    await check.check([tenant])
    assert len(sent.alerts) == 2 and sent.alerts[1][0] is not notice  # a new silence, a new notice


async def test_recovery_says_nothing_when_nobody_was_told(agent, clock, sent):
    sent.reach = False
    check = _check(agent, clock)
    tenant = get_tenant_id()
    await check.check([tenant])
    clock.advance(ALLOWED + 1)
    await check.check([tenant])
    agent.breaker.succeeded(tenant)
    await check.check([tenant])
    assert sent.bell == []


async def test_a_paused_agent_counts_as_silent_but_its_pause_already_told_a_person(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    await check.check([tenant])
    agent.breaker.failed(tenant)
    agent.breaker.failed(tenant)
    assert agent.breaker.is_tripped(tenant)
    clock.advance(ALLOWED + 1)
    assert await check.check([tenant]) == [(agent.id, tenant)]
    assert sent.alerts == []
    assert prometheus.AGENT_TENANTS_SILENT.labels(agent.id)._value.get() == 1


async def test_an_agent_that_does_not_run_for_the_tenant_is_not_watched(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    agent.config = AgentConfig(loop_interval_seconds=INTERVAL, enabled=False)
    await check.check([tenant])
    clock.advance(ALLOWED * 3)
    assert await check.check([tenant]) == []
    assert sent.alerts == []


async def test_a_watch_starts_again_once_the_agent_runs_again(agent, clock, sent):
    check = _check(agent, clock)
    tenant = get_tenant_id()
    await check.check([tenant])
    agent.config = AgentConfig(loop_interval_seconds=INTERVAL, enabled=False)
    clock.advance(ALLOWED)
    await check.check([tenant])
    agent.config = AgentConfig(loop_interval_seconds=INTERVAL)
    clock.advance(ALLOWED)
    assert await check.check([tenant]) == []  # waits from when it was seen running again
    clock.advance(ALLOWED + 1)
    assert await check.check([tenant]) == [(agent.id, tenant)]


async def test_zero_intervals_turns_it_off(agent, clock, sent):
    check = _check(agent, clock, intervals=0)
    tenant = get_tenant_id()
    await check.check([tenant])
    clock.advance(ALLOWED * 10)
    assert await check.check([tenant]) == []
    assert sent.alerts == []


async def test_with_the_check_off_prometheus_still_has_the_requests_waiting(clock, sent, monkeypatch):
    """0 turns off the silence notice only: the requests waiting are still counted, and nothing is silent."""
    from agenttel_server.agents import deadman

    agent = _Agent(clock, "deadman-off-agent")

    async def waiting():
        return {agent.id: 3}

    monkeypatch.setattr(deadman, "_pending_by_agent", waiting)
    # What an earlier pass, or a process with the check on, left there
    prometheus.AGENT_APPROVALS_PENDING.labels(agent.id).set(9)
    prometheus.AGENT_TENANTS_SILENT.labels(agent.id).set(5)
    check = _check(agent, clock, intervals=0)
    await check.check(["tenant-a", "tenant-b"])
    clock.advance(ALLOWED * 10)
    assert await check.check(["tenant-a", "tenant-b"]) == []
    assert prometheus.AGENT_APPROVALS_PENDING.labels(agent.id)._value.get() == 6
    assert prometheus.AGENT_TENANTS_SILENT.labels(agent.id)._value.get() == 0
    assert sent.alerts == [] and sent.bell == []


async def test_the_setting_defaults_to_three_intervals_and_refuses_a_negative(monkeypatch):
    from pydantic import ValidationError

    from agenttel_server.config import Settings

    monkeypatch.delenv("AGENT_DEADMAN_INTERVALS", raising=False)
    assert Settings().agent_deadman_intervals == 3
    monkeypatch.setenv("AGENT_DEADMAN_INTERVALS", "-1")
    with pytest.raises(ValidationError):
        Settings()


async def test_prometheus_has_the_silent_tenants_and_the_requests_waiting(agent, clock, sent, monkeypatch):
    from agenttel_server.agents import deadman

    async def waiting():
        return {agent.id: 2, "another-agent": 7}

    monkeypatch.setattr(deadman, "_pending_by_agent", waiting)
    check = _check(agent, clock)
    await check.check(["tenant-a", "tenant-b"])
    assert prometheus.AGENT_APPROVALS_PENDING.labels(agent.id)._value.get() == 4
    assert prometheus.AGENT_TENANTS_SILENT.labels(agent.id)._value.get() == 0
    clock.advance(ALLOWED + 1)
    await check.check(["tenant-a", "tenant-b"])
    assert prometheus.AGENT_TENANTS_SILENT.labels(agent.id)._value.get() == 2


async def test_pending_by_agent_counts_this_tenants_waiting_requests():
    from agenttel_server.core.approval import approval_workflow
    from agenttel_server.models.approval import ApprovalDecision
    from agenttel_server.platform.approval import pending_by_agent

    made = []
    for i, agent_id in enumerate(("agent-one", "agent-one", "agent-two", "agent-two")):
        made.append(await approval_workflow.create_request(
            agent_id=agent_id, action_id=f"action-{i}", action_type="test_action", description="Test",
            reasoning="Test",
        ))
    await approval_workflow.resolve(made[3].id, ApprovalDecision(approved=False, decided_by="u-ops"))
    assert await pending_by_agent() == {"agent-one": 2, "agent-two": 1}


async def test_a_pass_that_fails_is_logged_and_the_loop_goes_on(agent, clock, sent, monkeypatch):
    from agenttel_server.agents import deadman

    passes = 0
    check = _check(agent, clock)

    async def broken(tenant_ids=None):
        nonlocal passes
        passes += 1
        if passes == 2:
            check.stop()
        raise RuntimeError("broken")

    async def no_wait(seconds):
        return None

    monkeypatch.setattr(check, "check", broken)
    monkeypatch.setattr(deadman.asyncio, "sleep", no_wait)
    await check.run()
    assert passes == 2
