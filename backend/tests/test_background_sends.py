"""An agent's cycle doesn't wait for a server a tenant named.

The scheduler runs one agent and one tenant at a time, on one task, so an awaited channel send
holds every other tenant's agents for as long as that tenant's server likes.

    a send from a cycle ────▶ a task the service keeps, running off the scheduler's
    in the app, or no channel of the type ▶ still at once: nothing leaves the backend, and the record is the delivery
    how many at once ───────▶ per tenant and overall, so one tenant can't take every slot
    too many waiting ───────▶ not tried, and the record says so
    its overall limit ──────▶ ends the send and what its worker thread is blocked on; the record says so
    the server stopping ────▶ gets a little time, then each unfinished send's record says so

The mail server here is a real socket on loopback, sending reply lines for ever.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
import uuid
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents import scheduler as scheduler_module
from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import notification_service
from tests.test_mail_outcomes import _Dripping

_AT_ONCE = 2.0  # loose: a whole test run can pause for a second


@pytest.fixture
def stalled(monkeypatch, no_mail_settings):
    """A mail server that answers RCPT with a reply line every 20 ms and never finishes it, so only an overall limit ends a try."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    server = _Dripping("RCPT")
    yield server
    server.stop()
    destinations._parse_allowlist.cache_clear()


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


async def _email_channel(server: _Dripping) -> None:
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={
        "smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "ops@example.com",
    }))


def _custom_agent(*channels: str) -> CustomAgent:
    return CustomAgent({"agent_id": "custom-mail", "name": "C", "notification_channels": list(channels), "rules": []})


def _alert() -> AgentAction:
    return AgentAction(
        id="action", agent_id="custom-mail", action_type="alert", description="errors are up",
        params={"severity": "high", "rule_name": "errors"},
        tenant_id=get_tenant_id(),
    )


async def _records(tenant: str) -> list:
    set_tenant_id(tenant)
    return await storage.list_notifications()


# --- the scheduler ------------------------------------------------------------------------------


class _StubAgent:
    """Runs through the real scheduler. In the first tenant's cycle it does what a custom agent's alert does."""

    id = "stub-agent"
    status = AgentStatus.RUNNING
    runs_for_tenant = True
    config = SimpleNamespace(loop_interval_seconds=0)

    def __init__(self, sender: str, send) -> None:
        self.sender, self.send = sender, send
        self.cycles: Counter = Counter()
        self.other_tenant_ran = asyncio.Event()

    async def run_cycle(self) -> list:
        tenant = get_tenant_id()
        self.cycles[tenant] += 1
        if tenant == self.sender and self.cycles[tenant] == 1:
            await self.send()
        elif tenant != self.sender and self.cycles[tenant] >= 2:
            self.other_tenant_ran.set()
        return []

    async def audit_actions(self, actions: list) -> None:
        pass

    async def announce_actions(self, actions: list, tenant_id: str) -> None:
        pass


async def test_a_stalled_mail_server_doesnt_stop_another_tenants_agent(stalled, monkeypatch, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    set_tenant_id(first)
    await _email_channel(stalled)
    custom = _custom_agent("email")
    stub = _StubAgent(first, lambda: custom._send_notifications(_alert()))
    monkeypatch.setattr(scheduler_module, "agent_registry", SimpleNamespace(list_all=list, get=lambda _id: None, running_agents=[stub]))
    scheduler = AgentScheduler()
    monkeypatch.setattr(scheduler, "_get_tenant_ids", AsyncMock(return_value=[first, second]))
    monkeypatch.setattr(scheduler, "_reload_settings", AsyncMock())

    running = asyncio.create_task(scheduler.run())
    try:
        await asyncio.wait_for(stub.other_tenant_ran.wait(), 10)
    except asyncio.TimeoutError:
        pytest.fail(f"the other tenant's agent stopped behind a stalled mail server: {dict(stub.cycles)}")
    finally:
        scheduler.stop()
        await asyncio.wait_for(asyncio.shield(running), 30)

    assert stub.cycles[second] >= 2
    assert stalled.lines_sent > 0, "the try has to have reached the server that stalls, or this shows nothing"


# --- what a cycle waits for ---------------------------------------------------------------------


async def test_a_custom_agents_cycle_doesnt_wait_for_its_mail_server(stalled, isolated_test_tenant):
    await _email_channel(stalled)

    started = time.monotonic()
    await _custom_agent("email")._send_notifications(_alert())

    assert time.monotonic() - started < _AT_ONCE


async def test_a_custom_agents_inbox_record_is_there_when_the_cycle_goes_on(isolated_test_tenant):
    await _custom_agent("in_app")._send_notifications(_alert())

    [record] = await storage.list_notifications()
    assert (record.channel_type, record.status) == ("in_app", "sent")


async def test_with_no_channel_of_that_type_its_inbox_record_is_there_when_the_cycle_goes_on(isolated_test_tenant):
    """That is an inbox delivery, as ``send`` says, with no server to wait for."""
    await _custom_agent("slack")._send_notifications(_alert())

    [record] = await storage.list_notifications()
    assert (record.channel_type, record.status) == ("in_app", "sent")


async def test_the_slo_agents_slack_alert_doesnt_wait_for_slack(monkeypatch, isolated_test_tenant):
    """Critical and high go to the tenant's channels, Slack's on a URL the tenant named."""
    never, started = asyncio.Event(), asyncio.Event()

    async def hangs(channel, recipient, subject, body):
        started.set()
        await never.wait()

    monkeypatch.setattr(notification_service, "_dispatch", hangs)
    monkeypatch.setattr("agenttel_server.agents.slo.handlers.audit_logger.log_action", AsyncMock())
    monkeypatch.setattr("agenttel_server.agents.slo.handlers._announce", AsyncMock())
    monkeypatch.setattr("agenttel_server.agents.slo.handlers._remember", AsyncMock())
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="slack", config={"webhook_url": "https://hooks.example.com/x"}))
    action = AgentAction(
        id="burn", agent_id="slo-agent", action_type="burn_rate_alert", description="burning",
        params={"severity": "critical", "slo_name": "pay", "burn_rate": 14.4, "budget_remaining": 0.5},
        tenant_id=get_tenant_id(),
    )

    with in_the_gate("slo-agent"):
        done = await asyncio.wait_for(execute_burn_rate_alert("slo-agent", SimpleNamespace(), action), _AT_ONCE)

    assert done.status == "executed"
    await asyncio.wait_for(started.wait(), 5)  # it has to have gone somewhere, or this shows nothing


# --- what the record says -----------------------------------------------------------------------


async def test_the_overall_limit_ends_the_send_and_the_record_says_so(stalled, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(notifications_module, "_SEND_LIMIT_SECONDS", 0.5)
    await _email_channel(stalled)

    started = time.monotonic()
    await _custom_agent("email")._send_notifications(_alert())
    await notification_service.stop_background_sends(grace_seconds=20)

    assert time.monotonic() - started < 10
    [record] = await storage.list_notifications()
    assert (record.channel_type, record.status, record.note) == ("email", "failed", "The mail server didn't answer in time")


async def test_the_overall_limit_ends_what_the_worker_thread_is_blocked_on(stalled, monkeypatch, isolated_test_tenant):
    """A thread can't be cancelled, so a limit that only stopped waiting would leave it holding a slot's worth of everything."""
    monkeypatch.setattr(notifications_module, "_SEND_LIMIT_SECONDS", 0.5)
    await _email_channel(stalled)
    ended = threading.Event()
    send_sync = email_module.EmailDispatcher._send_sync

    def noticed(*args, **kwargs):
        try:
            return send_sync(*args, **kwargs)
        finally:
            ended.set()

    monkeypatch.setattr(email_module.EmailDispatcher, "_send_sync", noticed)

    await _custom_agent("email")._send_notifications(_alert())
    await notification_service.stop_background_sends(grace_seconds=20)

    assert await asyncio.to_thread(ended.wait, 5), "the worker thread ran on past the send's limit"


async def test_a_failed_send_is_recorded_for_the_tenant_whose_channel_it_was(monkeypatch, isolated_test_tenant):
    """The scheduler has moved to the next tenant by the time this ends."""
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    set_tenant_id(first)
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "ops@example.com"}))
    release = asyncio.Event()

    async def fails(channel, recipient, subject, body):
        await release.wait()
        return DeliveryOutcome(delivered=False, problem="timeout")

    monkeypatch.setattr(notification_service, "_dispatch", fails)
    await _custom_agent("email")._send_notifications(_alert())
    set_tenant_id(second)
    await asyncio.sleep(0)
    release.set()
    await notification_service.stop_background_sends(grace_seconds=10)

    assert await _records(second) == []
    [record] = await _records(first)
    assert (record.status, record.note) == ("failed", "The mail server didn't answer in time")


async def test_a_send_that_raises_leaves_the_rest_alone(monkeypatch, isolated_test_tenant, caplog):
    async def raises(**kwargs):
        raise RuntimeError("smtp://user:secret@host")

    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "ops@example.com"}))
    monkeypatch.setattr(notification_service, "send", raises)
    await notification_service.send_later("email", "ops-team", "S", "B")
    await notification_service.stop_background_sends(grace_seconds=5)

    assert "secret" not in caplog.text
    assert "RuntimeError" in caplog.text


async def test_a_channel_not_started_when_the_limit_passes_isnt_tried(monkeypatch, isolated_test_tenant):
    for _ in range(2):
        await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="webhook", config={"url": "https://hooks.example.com/x"}))
    started = []

    async def takes_all_the_time(channel, recipient, subject, body):
        started.append(channel.id)
        await asyncio.sleep(30)

    monkeypatch.setattr(notification_service, "_dispatch", takes_all_the_time)

    record = await notification_service.send("webhook", "ops-team", "S", "B", within_seconds=0.05)

    assert len(started) == 1
    assert record.status == "failed"


# --- how many -----------------------------------------------------------------------------------


class _Blocking:
    """Stands in for ``send``: each call stays in until ``release``, and the most seen at once is kept, per tenant and overall."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.now: Counter = Counter()
        self.most: Counter = Counter()
        self.most_overall = 0
        self.started: Counter = Counter()

    async def __call__(self, **kwargs):
        tenant = get_tenant_id()
        self.now[tenant] += 1
        self.started[tenant] += 1
        self.most[tenant] = max(self.most[tenant], self.now[tenant])
        self.most_overall = max(self.most_overall, sum(self.now.values()))
        try:
            await self.release.wait()
        finally:
            self.now[tenant] -= 1


@pytest.fixture
def blocking(monkeypatch):
    stand_in = _Blocking()
    monkeypatch.setattr(notification_service, "send", stand_in)
    return stand_in


async def _send_from(tenant: str, count: int = 1) -> None:
    set_tenant_id(tenant)
    await storage.save_channel(NotificationChannel(id=f"{tenant}-mail", channel_type="email", config={"to": "ops@example.com"}))
    for _ in range(count):
        await notification_service.send_later("email", "ops-team", "S", "B")


async def test_one_tenant_holds_only_its_own_slots_and_the_next_tenants_send_still_starts(blocking, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    await _send_from(first, 10)
    await _send_from(second)
    await asyncio.sleep(0.01)

    assert blocking.now[first] == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE
    assert blocking.now[second] == 1

    blocking.release.set()
    await notification_service.stop_background_sends(grace_seconds=5)
    assert blocking.started[first] == 10  # waiting costs time, not the send
    assert blocking.most[first] == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE


async def test_no_more_than_the_overall_bound_run_at_once(blocking, isolated_test_tenant):
    tenants = [f"{isolated_test_tenant}-{number}" for number in range(notifications_module._SENDS_AT_ONCE + 3)]
    for tenant in tenants:
        await _send_from(tenant)
    await asyncio.sleep(0.01)

    assert sum(blocking.now.values()) == notifications_module._SENDS_AT_ONCE

    blocking.release.set()
    await notification_service.stop_background_sends(grace_seconds=5)
    assert blocking.most_overall == notifications_module._SENDS_AT_ONCE
    assert sum(blocking.started.values()) == len(tenants)


async def test_a_tenant_waiting_gets_its_turn_ahead_of_one_with_more_queued(blocking, isolated_test_tenant, monkeypatch):
    """With every slot taken, a slot that comes free isn't simply the first tenant's again."""
    monkeypatch.setattr(notifications_module, "_SENDS_AT_ONCE", 1)
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    order: list[str] = []
    gate = asyncio.Event()

    async def noted(**kwargs):
        order.append(get_tenant_id())
        await gate.wait()

    monkeypatch.setattr(notification_service, "send", noted)
    await _send_from(first, 3)  # the first starts, and two wait
    await _send_from(second, 1)
    gate.set()
    await notification_service.stop_background_sends(grace_seconds=5)

    assert order == [first, second, first, first]  # the one that hasn't had a turn, then the rest


async def test_past_what_can_wait_a_send_isnt_tried_and_its_record_says_so(blocking, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(notifications_module, "_SENDS_WAITING_PER_LINE", 3)
    tenant = isolated_test_tenant

    await _send_from(tenant, notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE + 3 + 2)
    await asyncio.sleep(0.01)

    records = await storage.list_notifications()
    assert [(one.channel_type, one.status, one.note) for one in records] == [
        ("email", "failed", notifications_module.TOO_MANY_WAITING_MESSAGE),
    ] * 2
    blocking.release.set()
    await notification_service.stop_background_sends(grace_seconds=5)
    assert blocking.started[tenant] == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE + 3


async def test_a_whole_cycles_alerts_to_a_healthy_channel_all_go(blocking, isolated_test_tenant):
    """A shared outage raises them together, and an agent doesn't raise one again once it has stamped it."""
    await _send_from(isolated_test_tenant, 60)
    blocking.release.set()
    await notification_service.stop_background_sends(grace_seconds=5)

    assert blocking.started[isolated_test_tenant] == 60
    assert await storage.list_notifications() == []


async def test_a_stalled_mail_server_leaves_the_same_tenants_slack_alert_going(blocking, isolated_test_tenant):
    await _send_from(isolated_test_tenant, 10)
    await storage.save_channel(NotificationChannel(id=f"{isolated_test_tenant}-slack", channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/x"}))
    await notification_service.send_later("slack", "ops-team", "S", "B")
    await asyncio.sleep(0.01)

    assert blocking.now[isolated_test_tenant] == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE + 1

    blocking.release.set()
    await notification_service.stop_background_sends(grace_seconds=5)
    assert blocking.started[isolated_test_tenant] == 11


async def test_a_running_send_is_kept_by_the_service_not_left_to_the_collector(blocking, isolated_test_tenant):
    await _send_from(isolated_test_tenant)
    await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)
    assert blocking.now[isolated_test_tenant] == 1


async def test_stalled_tries_leave_the_threads_the_rest_of_the_app_runs_on(stalled, isolated_test_tenant):
    """The default executor runs every to_thread in the app, and is as small as 5 threads."""
    channel = NotificationChannel(id="mail", channel_type="email", config={
        "smtp_host": "127.0.0.1", "smtp_port": stalled.port, "use_tls": False, "to": "ops@example.com",
    })
    tries = [asyncio.create_task(email_module.EmailDispatcher().deliver(channel, "ops-team", "s", "b")) for _ in range(40)]
    await asyncio.sleep(0.2)
    try:
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 2) == "free"
    finally:
        for one in tries:
            one.cancel()
        await asyncio.gather(*tries, return_exceptions=True)


# --- the server stopping ------------------------------------------------------------------------


async def test_a_send_the_server_stops_for_says_so(stalled, isolated_test_tenant):
    await _email_channel(stalled)
    await _custom_agent("email")._send_notifications(_alert())
    await asyncio.sleep(0.2)

    started = time.monotonic()
    await notification_service.stop_background_sends(grace_seconds=0)

    assert time.monotonic() - started < 5
    [record] = await storage.list_notifications()
    assert (record.channel_type, record.status, record.note) == ("email", "failed", notifications_module.SERVER_STOPPED_MESSAGE)


async def test_a_send_still_waiting_when_the_server_stops_says_so_too(blocking, isolated_test_tenant):
    tenant = isolated_test_tenant
    await _send_from(tenant, notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE + 1)
    await asyncio.sleep(0.01)

    await notification_service.stop_background_sends(grace_seconds=0)

    records = await storage.list_notifications()
    assert len(records) == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE + 1
    assert {(one.status, one.note) for one in records} == {("failed", notifications_module.SERVER_STOPPED_MESSAGE)}
    assert blocking.started[tenant] == notifications_module._SENDS_AT_ONCE_PER_CHANNEL_TYPE


async def test_a_short_send_gets_the_time_to_finish_when_the_server_stops(monkeypatch, isolated_test_tenant):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="webhook", config={"url": "https://hooks.example.com/x"}))

    async def quick(channel, recipient, subject, body):
        await asyncio.sleep(0.05)
        return DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service, "_dispatch", quick)
    await notification_service.send_later("webhook", "ops-team", "S", "B")
    await notification_service.stop_background_sends(grace_seconds=5)

    [record] = await storage.list_notifications()
    assert (record.status, record.note) == ("sent", None)


def test_when_the_app_stops_it_stops_these_before_it_closes_storage():
    from pathlib import Path

    source = (Path(email_module.__file__).parents[2] / "main.py").read_text()
    assert source.index("stop_background_sends") < source.index("await storage.close()")
