"""A critical or high burn alert reaches every channel the tenant has on, and the bell.

    SLO agent ── one alert ──▶ the bell          always, and at once
                          ├──▶ each Slack channel ┐
                          ├──▶ each webhook       ├ on its own: one that's down neither stops nor delays the rest
                          └──▶ each email channel ┘
    medium ──────────────────▶ the bell only

    a channel that fails ────▶ gets it again at a later cycle, alone: whoever has the alert isn't sent it twice,
                               hears of the SLO next when they would have, and it's still one alert in the audit
                               log, the events and the bell

Nothing here leaves the process but to a mail server on loopback.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo import handlers as slo_handlers
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.config import settings
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.dispatchers import webhook as webhook_module
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome
from agenttel_server.platform.notifications import notification_service
from tests.test_mail_outcomes import _Smtp

ROWS = {"critical": (1, 14.4), "high": (6, 6.0), "medium": (24, 3.0)}
CONFIG = {
    "slack": {"webhook_url": "https://hooks.slack.com/services/T0/B0/slack-secret"},
    "webhook": {"url": "https://pager.example.com/hook/url-secret", "headers": {"Authorization": "Bearer header-secret"}},
    "email": {"smtp_host": "mail.example.com", "smtp_password": "mail-secret", "to": "ops@example.com"},
}
BELL = "in_app"


def _budget(slo_id: str = "slo-1", severity: str = "critical", operation: str = "POST /pay") -> dict:
    hours, threshold = ROWS[severity]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": "checkout", "operation": operation, "slo_type": "availability",
        "burn_rate": 20.0, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": severity, "threshold": threshold, "long_window_hours": hours, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }


@pytest.fixture
def agent() -> SloAgent:
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


@pytest.fixture(autouse=True)
def _tried_every_cycle(monkeypatch):
    """The cycles here run within milliseconds. How long a channel waits: test_a_channel_that_stays_down_is_tried_less_often."""
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


class _Receivers:
    """Stands in for every Slack, webhook and mail server: what each channel was sent, and which are down."""

    def __init__(self) -> None:
        self.got: list[tuple[str, str, str]] = []
        self.tried: list[str] = []
        self.down: set[str] = set()
        self.held: dict[str, asyncio.Event] = {}

    async def __call__(self, channel, recipient, subject, body, max_retries=3) -> DeliveryOutcome:
        self.tried.append(channel.id)
        if channel.id in self.held:
            await self.held[channel.id].wait()
        if channel.id in self.down:
            return DeliveryOutcome(delivered=False, problem="unreachable")
        self.got.append((channel.id, subject, body))
        return DeliveryOutcome(delivered=True)

    def copies(self) -> dict[str, int]:
        ids = [channel_id for channel_id, _, _ in self.got]
        return {channel_id: ids.count(channel_id) for channel_id in sorted(set(ids))}


@pytest.fixture
def receivers(monkeypatch) -> _Receivers:
    stand_in = _Receivers()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", stand_in)
    return stand_in


async def _channel(channel_type: str, name: str = "", *, enabled: bool = True, config: dict | None = None) -> str:
    channel_id = f"{name or channel_type}-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type=channel_type, enabled=enabled, config=config or CONFIG[channel_type],
    ))
    return channel_id


async def _cycle(agent: SloAgent, *budgets: dict, settle: bool = True) -> list:
    """What a cycle does with these budgets: decide, act, and (``settle``) let the sends end."""
    done = await agent.act_on_decided(await agent._decide_burn_rate_alerts(list(budgets) or [_budget()]))
    if settle:
        await _settled()
    return done


async def _settled() -> None:
    await notification_service.stop_background_sends(grace_seconds=5)


async def _bell(limit: int = 50) -> list[str]:
    return [record.subject for record, _read in await storage.list_inbox("someone", limit=limit)]


async def _alert_rows() -> int:
    return len([row for row in await audit_logger.list_entries(agent_id="slo-agent") if row.action_type == "burn_rate_alert"])


# --- who gets it --------------------------------------------------------------------------------


@pytest.mark.parametrize("severity", ["critical", "high"])
async def test_an_urgent_alert_reaches_every_channel_and_the_bell(agent, receivers, severity):
    channels = [await _channel("slack"), await _channel("webhook"), await _channel("webhook", "second"), await _channel("email")]

    await _cycle(agent, _budget(severity=severity))

    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    title = "POST /pay on checkout is burning its availability budget"
    assert {subject for _, subject, _ in receivers.got} == {title}
    assert await _bell() == [title]
    sent = [(one.channel_type, one.status) for one in await storage.list_notifications()]
    assert sorted(sent) == [("email", "sent"), (BELL, "sent"), ("slack", "sent"), ("webhook", "sent"), ("webhook", "sent")]


async def test_a_channels_message_ends_with_the_slos_page_and_the_bells_doesnt(agent, receivers, monkeypatch):
    monkeypatch.setattr(settings, "frontend_url", "https://agenttel.example.com/")
    channels = [await _channel(channel_type) for channel_type in CONFIG]

    await _cycle(agent)

    [(bell, _read)] = await storage.list_inbox("someone", limit=5)
    assert bell.link == "/slos/slo-1" and "https://" not in bell.body
    assert sorted((channel, body) for channel, _, body in receivers.got) == sorted(
        (channel, f"{bell.body}\n\nhttps://agenttel.example.com/slos/slo-1") for channel in channels
    )


async def test_the_bell_has_it_before_any_channel_answers(agent, receivers):
    slack = await _channel("slack")
    receivers.held[slack] = asyncio.Event()

    await _cycle(agent, settle=False)

    assert len(await _bell()) == 1
    assert receivers.got == []


async def test_a_medium_alert_stays_in_the_app(agent, receivers):
    for channel_type in CONFIG:
        await _channel(channel_type)

    await _cycle(agent, _budget(severity="medium"))

    assert receivers.tried == []
    assert len(await _bell()) == 1


async def test_a_channel_thats_off_gets_nothing(agent, receivers):
    on = await _channel("slack")
    await _channel("webhook", enabled=False)
    await _channel("email", enabled=False)

    await _cycle(agent)

    assert receivers.tried == [on]


async def test_with_no_channel_the_alert_is_in_the_app_once(agent, receivers):
    for _ in range(2):
        await _cycle(agent)

    assert receivers.tried == []
    assert len(await _bell()) == 1


async def test_with_every_channel_off_the_alert_is_in_the_app(agent, receivers):
    await _channel("slack", enabled=False)

    await _cycle(agent)

    assert receivers.tried == []
    assert len(await _bell()) == 1


async def test_a_tenants_alert_goes_to_its_own_channels_only(agent, receivers, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    set_tenant_id(second)
    theirs = await _channel("webhook")
    set_tenant_id(first)
    ours = await _channel("webhook")
    receivers.held[ours] = asyncio.Event()

    await _cycle(agent, settle=False)
    set_tenant_id(second)  # the scheduler has moved on by the time the send ends
    receivers.down.add(ours)
    receivers.held[ours].set()
    await _settled()

    assert theirs not in receivers.tried
    assert await storage.list_notifications() == []
    assert agent.memory.all_keys == []
    await _cycle(agent)  # the same SLO id in the other tenant: nothing the first was sent holds it back
    assert receivers.copies() == {theirs: 1}
    set_tenant_id(first)
    assert sorted((one.channel_type, one.status) for one in await storage.list_notifications()) == [
        (BELL, "sent"), ("webhook", "failed"),
    ]


# --- one that fails -----------------------------------------------------------------------------


async def test_one_thats_down_gets_the_alert_when_its_back_and_nobody_gets_it_twice(agent, receivers, monkeypatch):
    events: list[str] = []

    async def publish(event_type, data, **_):
        events.append(event_type)

    monkeypatch.setattr(slo_handlers.event_bus, "publish", publish)
    slack, webhook, email = await _channel("slack"), await _channel("webhook"), await _channel("email")
    receivers.down.add(email)

    for _ in range(3):
        await _cycle(agent)

    assert receivers.copies() == {slack: 1, webhook: 1}
    assert receivers.tried.count(email) == 3
    receivers.down.clear()
    for _ in range(3):
        await _cycle(agent)

    assert receivers.copies() == {email: 1, slack: 1, webhook: 1}
    assert receivers.tried.count(email) == 4  # and with everyone served, nothing more is tried
    assert len(await _bell()) == 1
    assert await _alert_rows() == 1 and events == ["budget_alert"]  # sending it again isn't another alert


async def test_sending_again_isnt_an_action_of_the_agents(agent, receivers):
    receivers.down.add(await _channel("email"))

    assert [action.status for action in await _cycle(agent)] == ["executed"]
    assert await _cycle(agent) == []


async def test_with_every_channel_down_each_gets_it_once_when_its_back(agent, receivers):
    slack, webhook = await _channel("slack"), await _channel("webhook")
    receivers.down.update((slack, webhook))

    for _ in range(3):
        await _cycle(agent)

    assert receivers.got == [] and len(receivers.tried) == 6
    assert len(await _bell()) == 1 and await _alert_rows() == 1
    receivers.down.clear()
    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {slack: 1, webhook: 1}
    assert len(await _bell()) == 1


async def test_one_that_never_answers_delays_nobody_and_isnt_sent_a_second_copy_meanwhile(agent, receivers):
    stuck, slack, down = await _channel("webhook", "stuck"), await _channel("slack"), await _channel("webhook", "down")
    receivers.held[stuck] = asyncio.Event()
    receivers.down.add(down)

    await _cycle(agent, settle=False)
    await asyncio.sleep(0.2)
    assert receivers.copies() == {slack: 1}
    for _ in range(2):  # the one that's down has the alert raised again, with the stuck one still out
        await _cycle(agent, settle=False)
        await asyncio.sleep(0.2)
    receivers.held[stuck].set()
    await _settled()

    assert receivers.tried.count(down) >= 2
    assert receivers.copies() == {slack: 1, stuck: 1}


async def test_a_receiver_that_blows_up_is_one_that_failed(agent, monkeypatch, caplog):
    class Broken(BaseDispatcher):
        async def dispatch(self, *args):
            raise AssertionError("not used")

        async def deliver_with_retry(self, channel, *args, **kwargs):
            raise RuntimeError(json.dumps(channel.config))

    sent = _Receivers()
    monkeypatch.setitem(notification_service._dispatchers, "email", Broken())
    monkeypatch.setitem(notification_service._dispatchers, "webhook", Broken())
    monkeypatch.setattr(notification_service._dispatchers["slack"], "deliver_with_retry", sent)
    slack = await _channel("slack")
    await _channel("email")
    await _channel("webhook")

    for _ in range(2):
        await _cycle(agent)

    assert sent.copies() == {slack: 1}
    failed = [one for one in await storage.list_notifications() if one.status == "failed"]
    assert len(failed) == 4
    written = caplog.text + json.dumps([row.model_dump(mode="json") for row in await audit_logger.list_entries()]) + "".join(
        one.model_dump_json() for one in await storage.list_notifications()
    )
    assert "-secret" not in written


async def test_a_channel_turned_off_before_its_turn_gets_nothing(agent, receivers, monkeypatch):
    email = await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)
    await storage.save_channel(NotificationChannel(id=email, channel_type="email", enabled=False, config=CONFIG["email"]))
    receivers.tried.clear()

    for _ in range(2):
        await _cycle(agent)

    assert receivers.tried == []
    assert len(await _bell()) == 1


async def test_a_channel_removed_while_the_alert_waits_gets_nothing(agent, receivers, monkeypatch):
    monkeypatch.setattr(notifications_module, "_SENDS_AT_ONCE", 1)
    first, waiting = await _channel("slack", "a"), await _channel("slack", "b")
    receivers.held[first] = asyncio.Event()
    receivers.held[waiting] = asyncio.Event()
    await _cycle(agent, settle=False)
    await asyncio.sleep(0.05)
    [running] = receivers.tried
    other = waiting if running == first else first
    await storage.delete_channel(other)
    receivers.held[running].set()
    await _settled()

    assert receivers.tried == [running]
    assert sorted(one.channel_type for one in await storage.list_notifications()) == [BELL, "slack"]


async def test_a_bell_that_cant_be_written_stops_no_channel_and_is_written_next_time(agent, receivers, monkeypatch):
    slack = await _channel("slack")
    save = storage.save_notification

    async def no_bell(record):
        if record.channel_type == BELL:
            raise RuntimeError("down")
        await save(record)

    with monkeypatch.context() as patched:
        patched.setattr(storage, "save_notification", no_bell)
        await _cycle(agent)
    assert receivers.copies() == {slack: 1} and await _bell() == []

    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 1
    assert await _alert_rows() == 1


async def test_channels_that_cant_be_read_are_tried_again_without_a_second_bell(agent, receivers, monkeypatch):
    slack = await _channel("slack")

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as patched:
        patched.setattr(storage, "list_channels", down)
        await _cycle(agent)
    await _cycle(agent)

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 1


# --- what a channel is still owed ---------------------------------------------------------------


async def test_an_slo_that_starts_to_burn_meanwhile_is_news_to_everyone_and_alone(agent, receivers):
    """It starts while one channel is down: the others hear of that SLO, not of the one they know about."""
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget("slo-1"))
    receivers.down.clear()
    receivers.got.clear()

    await _cycle(agent, _budget("slo-1"), _budget("slo-2", operation="GET /cart"))

    pay, cart = (f"{operation} on checkout is burning its availability budget" for operation in ("POST /pay", "GET /cart"))
    assert sorted((channel_id, subject) for channel_id, subject, _ in receivers.got) == sorted([(slack, cart), (email, cart), (email, pay)])
    assert await _bell() == [cart, pay]
    second = (await audit_logger.list_entries(agent_id="slo-agent"))[0]
    assert "GET /cart" in second.description and "POST /pay" not in second.description


async def test_each_channel_is_told_only_of_the_slos_it_missed(agent, receivers):
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget("slo-1"))
    receivers.down.add(slack)
    both = _budget("slo-1"), _budget("slo-2", operation="GET /cart")
    await _cycle(agent, *both)
    receivers.down.clear()
    receivers.got.clear()

    await _cycle(agent, *both)

    said = {channel_id: f"{subject} {body}" for channel_id, subject, body in receivers.got}
    assert len(receivers.got) == 2
    assert "POST /pay" not in said[slack] and "GET /cart" in said[slack]
    assert "POST /pay" in said[email] and "GET /cart" in said[email]


async def test_a_medium_alert_beside_one_sent_again_stays_in_the_app(agent, receivers):
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget("slo-1"))
    receivers.down.clear()

    await _cycle(agent, _budget("slo-1"), _budget("slo-2", "medium", "GET /cart"))

    assert receivers.copies() == {email: 1, slack: 1}
    assert len(await _bell()) == 2


async def test_one_outage_is_one_page_for_a_channel_that_got_it_while_another_is_down(agent, receivers):
    """The page's window clears, and the row below it fires: the channel that had the page isn't paged again."""
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget(severity="critical"))
    receivers.down.clear()

    await _cycle(agent, _budget(severity="high"))

    assert receivers.copies() == {email: 1, slack: 1}
    assert len(await _bell()) == 1


async def _later(agent: SloAgent, **after: float) -> None:
    """Moves everything the agent has stamped about its alerts into the past."""
    def earlier(at: str | None) -> str | None:
        return at and (datetime.fromisoformat(at) - timedelta(**after)).isoformat()

    for key in agent.memory.all_keys:
        if key.startswith("alert_") and (kept := agent.memory.get(key)):
            moved = {name: earlier(at) for name, at in kept.items()} if isinstance(kept, dict) else earlier(str(kept))
            await agent.memory.set(key, moved)


async def test_an_alert_still_firing_after_its_window_goes_to_everyone_again(agent, receivers):
    """One served late ran on nobody's clock but the alert's: the others' next one isn't put off, nor is it left out."""
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)
    await _later(agent, minutes=55)
    receivers.down.clear()
    await _cycle(agent)
    assert receivers.copies() == {email: 1, slack: 1}
    await _later(agent, minutes=6)

    await _cycle(agent)

    assert receivers.copies() == {email: 2, slack: 2}
    assert len(await _bell()) == 2 and await _alert_rows() == 2


async def test_a_new_burn_isnt_held_back_by_one_sent_again(agent, receivers):
    """The page was over before the last channel had it. A lesser burn hours later waits for the page's window, not the retry's."""
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget(severity="critical"))
    await _later(agent, hours=5)
    receivers.down.clear()
    await _cycle(agent, _budget(severity="high"))
    assert receivers.copies() == {email: 1, slack: 1} and len(await _bell()) == 1
    await _later(agent, hours=1, minutes=1)

    await _cycle(agent, _budget(severity="high"))

    assert receivers.copies() == {email: 2, slack: 2} and len(await _bell()) == 2


async def test_a_medium_burn_owed_to_nobody_isnt_decided(agent, receivers):
    """A channel missed the page, and only the slow row still fires: that one never goes to channels."""
    receivers.down.add(await _channel("email"))
    await _cycle(agent, _budget(severity="critical"))

    assert await agent._decide_burn_rate_alerts([_budget(severity="medium")]) == []


async def test_a_failure_that_lands_as_the_alert_is_sent_again_doubles_nothing(agent, receivers):
    """One channel fails at once and has the alert decided again. The other's failure arrives between that and the send."""
    webhook, email = await _channel("webhook"), await _channel("email")
    receivers.down.update((webhook, email))
    receivers.held[email] = asyncio.Event()
    await _cycle(agent, settle=False)
    await asyncio.sleep(0.1)
    decided = await agent._decide_burn_rate_alerts([_budget()])
    receivers.held.pop(email).set()
    await _settled()
    receivers.down.clear()

    await agent.act_on_decided(decided)
    await _settled()
    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {email: 1, webhook: 1}


async def test_many_services_with_channels_coming_back_get_one_each(agent, receivers):
    """The same, as it happens: a shared outage, one send at a time to a channel, and cycles that don't wait for them."""
    channels = [await _channel("webhook"), await _channel("email")]
    receivers.down.update(channels)
    budgets = [{**_budget(f"slo-{n}"), "service": f"svc-{n}"} for n in range(25)]
    for cycle in range(6):
        if cycle == 2:
            receivers.down.clear()
        await _cycle(agent, *budgets, settle=False)
        await asyncio.sleep(0.01)
    await _settled()
    for _ in range(2):
        await _cycle(agent, *budgets)

    assert receivers.copies() == dict.fromkeys(sorted(channels), 25)
    assert len(await _bell()) == 25


def test_a_channel_that_stays_down_is_tried_less_often(agent, monkeypatch):
    """Each on its own wait: a channel that missed it long ago, and has been removed since, hurries nobody."""
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(minutes=2))
    raised = datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)

    def handed(to: str, missed: datetime | None) -> None:
        agent.memory.set_sync(f"alert_handed_slo-1_to_{to}", {"raised_at": raised.isoformat(), "missed_at": missed and missed.isoformat()})

    handed(BELL, None)
    handed("removed", raised)
    handed("ch", raised + timedelta(seconds=3))  # a blip
    tries = []
    for cycle in range(1, 121):  # an hour of them
        now = raised + timedelta(seconds=30 * cycle)
        if alert_delivery.owed_again(agent.memory, "slo-1", raised, [BELL, "ch"], now):
            tries.append(cycle)
            handed("ch", now + timedelta(seconds=3))

    assert tries[:3] == [1, 2, 4]
    assert {later - earlier for earlier, later in zip(tries[6:], tries[7:], strict=False)} == {5}  # 2 minutes, at the next cycle
    assert len(tries) < 30


async def test_a_window_that_ends_between_the_decision_and_the_send_makes_it_no_new_alert(agent, receivers):
    """Decided for one channel just before the hour is up, sent just after: it still goes to that one alone."""
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)
    receivers.down.clear()
    decided = await agent._decide_burn_rate_alerts([_budget()])
    await agent.memory.set("alert_fired_slo-1_critical", None)  # the window is over

    await agent.act_on_decided(decided)
    await _settled()

    assert receivers.copies() == {email: 1, slack: 1}
    assert len(await _bell()) == 1


async def test_a_channel_added_while_the_alert_fires_gets_it(agent, receivers):
    slack = await _channel("slack")
    await _cycle(agent)
    added = await _channel("webhook")

    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {added: 1, slack: 1}
    assert len(await _bell()) == 1 and await _alert_rows() == 1


async def test_channels_that_cant_be_read_to_see_who_missed_it_stop_no_new_alert(agent, receivers, monkeypatch):
    receivers.down.add(await _channel("email"))
    await _cycle(agent)

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as patched:
        patched.setattr(storage, "list_channels", down)
        [action] = await agent._decide_burn_rate_alerts([_budget(), _budget("slo-2", operation="GET /cart")])

    assert [entry["slo_id"] for entry in action.params["slos"]] == ["slo-2"]


# --- a restart ----------------------------------------------------------------------------------


async def _after_restart(agent: SloAgent) -> SloAgent:
    again = SloAgent()
    again.status, again.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    await again.memory.load()
    return again


async def test_a_restart_remembers_who_has_it(agent, receivers):
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)
    receivers.down.clear()

    await _cycle(await _after_restart(agent))

    assert receivers.copies() == {email: 1, slack: 1}
    assert len(await _bell()) == 1


async def test_a_send_the_server_stopped_for_goes_out_after_the_restart_to_that_channel_alone(agent, receivers):
    slack, stuck = await _channel("slack"), await _channel("email")
    receivers.held[stuck] = asyncio.Event()
    await _cycle(agent, settle=False)
    await asyncio.sleep(0.1)

    await notification_service.stop_background_sends(grace_seconds=0.01)

    assert notifications_module.SERVER_STOPPED_MESSAGE in {one.note for one in await storage.list_notifications()}
    receivers.held.clear()
    await _cycle(await _after_restart(agent))
    assert receivers.copies() == {slack: 1, stuck: 1}


@pytest.mark.parametrize("where", ["bell", "channel"])
async def test_a_cycle_the_server_stops_mid_way_loses_nobody(agent, receivers, monkeypatch, where):
    """Stopped as the alert is handed over: whoever was down as having it, and whoever wasn't come to, get it after the restart."""
    channels = [await _channel("slack"), await _channel("webhook")]
    reached = asyncio.Event()

    async def stops_here(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patched:
        patched.setattr(notification_service, "_send" if where == "bell" else "_queue_alert", stops_here)
        cycle = asyncio.create_task(agent.act_on_decided(await agent._decide_burn_rate_alerts([_budget()])))
        await reached.wait()
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle

    again = await _after_restart(agent)
    for _ in range(2):
        await _cycle(again)
    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert len(await _bell()) == 1


async def test_a_cycle_the_server_stops_loses_no_service_it_hadnt_come_to(agent, receivers, monkeypatch):
    slack = await _channel("slack")
    reached = asyncio.Event()

    async def stops_here(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    budgets = [{**_budget(f"slo-{n}"), "service": f"svc-{n}"} for n in range(3)]
    with monkeypatch.context() as patched:
        patched.setattr(notification_service, "_queue_alert", stops_here)
        cycle = asyncio.create_task(agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets)))
        await reached.wait()
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle

    again = await _after_restart(agent)
    for _ in range(2):
        await _cycle(again, *budgets)
    assert receivers.copies() == {slack: 3}
    assert len(await _bell()) == 3


async def test_a_cycle_that_fails_after_deciding_an_alert_loses_it_for_one_cycle(agent, receivers, monkeypatch):
    """The database is away for a moment, as it can be in an outage: a decision that came to nothing holds nothing back."""
    slack = await _channel("slack")

    async def observe():
        return {"budgets": [_budget()]}

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(agent, "observe", observe)
    monkeypatch.setattr(agent, "reason", lambda observed: _answer({"budgets": observed["budgets"], "proposals": []}))
    with monkeypatch.context() as patched:
        patched.setattr(agent, "_decide_target_adjustments", down)
        await agent.run_cycle()
        assert agent._consecutive_failures == 1 and receivers.tried == []

    for _ in range(2):
        await agent.run_cycle()
        await _settled()

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 1


async def _answer(value):
    return value


async def test_memory_that_cant_be_saved_stops_no_alert_and_doubles_none(agent, receivers, monkeypatch):
    slack = await _channel("slack")
    await agent.memory.ensure_loaded()

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as patched:
        patched.setattr(storage, "save_agent_memory", down)
        patched.setattr(slo_handlers, "_remember_active_alerts", lambda *_, **__: _answer(None))
        await _cycle(agent)
    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 1


@pytest.mark.parametrize("where", ["refuse_if_slo_removed", "_stored_kinds", "_record_burn_alert", "_remember_burn_alert"])
async def test_a_cycle_stopped_before_the_alert_is_sent_loses_no_slo(agent, receivers, monkeypatch, where):
    slack = await _channel("slack")
    budgets = [_budget("slo-1"), _budget("slo-2", operation="GET /cart")]
    reached = asyncio.Event()

    async def stops_here(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patched:
        patched.setattr(slo_agent_module if where == "refuse_if_slo_removed" else slo_handlers, where, stops_here)
        cycle = asyncio.create_task(agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets)))
        await reached.wait()
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle

    again = await _after_restart(agent)
    for _ in range(2):
        await _cycle(again, *budgets)
    assert receivers.copies() == {slack: 1}
    assert len(await _bell()) == 1


async def test_a_cycle_stopped_between_two_slos_bell_records_loses_neither(agent, receivers, monkeypatch):
    await _channel("slack")
    budgets = [_budget("slo-1"), _budget("slo-2", operation="GET /cart")]
    save, reached = storage.save_agent_memory, asyncio.Event()

    async def stops_at_the_first(tenant_id, agent_id, items):
        if f"alert_handed_slo-1_to_{BELL}" in items and not reached.is_set():
            reached.set()
            await asyncio.Event().wait()
        await save(tenant_id, agent_id, items)

    with monkeypatch.context() as patched:
        patched.setattr(storage, "save_agent_memory", stops_at_the_first)
        cycle = asyncio.create_task(agent.act_on_decided(await agent._decide_burn_rate_alerts(budgets)))
        await reached.wait()
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle

    again = await _after_restart(agent)
    for _ in range(3):
        await _cycle(again, *budgets)
    told = " ".join(f"{subject} {body}" for _, subject, body in receivers.got)
    assert told.count("POST /pay on checkout") == 1 and "GET /cart" in told


@pytest.mark.parametrize("acts_first", [0, 1, None])
async def test_two_cycles_at_once_raise_an_alert_once(agent, receivers, acts_first):
    """Analyzing a service from the API runs a cycle beside the scheduled one. Whichever comes to an SLO first raises it."""
    slack = await _channel("slack")
    pay, cart = _budget("slo-1"), _budget("slo-2", operation="GET /cart")
    decided = [await agent._decide_burn_rate_alerts(budgets) for budgets in ([pay], [pay, cart], [pay])]
    if acts_first is not None:
        await agent.act_on_decided(decided.pop(acts_first))

    await asyncio.gather(*(agent.act_on_decided(one) for one in decided))
    await _settled()

    rows = [row for row in await audit_logger.list_entries(agent_id="slo-agent") if row.action_type == "burn_rate_alert"]
    assert sorted(entry["slo_id"] for row in rows for entry in row.input_data["slos"]) == ["slo-1", "slo-2"]
    assert receivers.copies() == {slack: len(rows)} and len(await _bell()) == len(rows)
    if acts_first is not None:
        assert len(rows) == (2 if acts_first == 0 else 1)


async def test_an_slo_left_out_because_another_cycle_raised_it_isnt_in_the_row(agent, receivers):
    first = await agent._decide_burn_rate_alerts([_budget("slo-1")])
    second = await agent._decide_burn_rate_alerts([_budget("slo-1"), _budget("slo-2", "medium", "GET /cart")])
    await agent.act_on_decided(first)

    [done] = await agent.act_on_decided(second)

    row = (await audit_logger.list_entries(agent_id="slo-agent"))[0]
    assert [entry["slo_id"] for entry in row.input_data["slos"]] == ["slo-2"] == [row.input_data["slo_id"]]
    assert "MEDIUM" in done.result and "slo-1" not in done.result


async def test_another_cycle_sending_it_again_before_its_sent_doubles_nothing(agent, receivers, monkeypatch):
    """The first cycle has told the bell and is reading the channels. The second sees a channel nobody handed the alert."""
    slack = await _channel("slack")
    read, reading, go_on = notification_service.channels_on, asyncio.Event(), asyncio.Event()

    async def slow_once():
        if not reading.is_set():
            reading.set()
            await go_on.wait()
        return await read()

    monkeypatch.setattr(notification_service, "channels_on", slow_once)
    first = asyncio.create_task(agent.act_on_decided(await agent._decide_burn_rate_alerts([_budget()])))
    await reading.wait()
    await _cycle(agent, settle=False)
    go_on.set()
    await first
    await _settled()

    assert receivers.copies() == {slack: 1}


async def test_two_cycles_sending_it_again_at_once_send_one(agent, receivers):
    email = await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)
    receivers.down.clear()
    decided = [await agent._decide_burn_rate_alerts([_budget()]) for _ in range(2)]

    async with agent.memory._lock_for(get_tenant_id()):  # another save is under way, and both wait for it
        cycles = [asyncio.create_task(agent.act_on_decided(one)) for one in decided]
        await asyncio.sleep(0.1)
    await asyncio.gather(*cycles)
    await _settled()

    assert receivers.copies() == {email: 1}


async def test_one_decided_again_before_a_worse_one_went_out_sends_nothing_after_it(agent, receivers):
    slack, email = await _channel("slack"), await _channel("email")
    receivers.down.add(email)
    await _cycle(agent, _budget(severity="high"))
    receivers.down.clear()
    again = await agent._decide_burn_rate_alerts([_budget(severity="high")])
    await _cycle(agent, _budget(severity="critical"))

    await agent.act_on_decided(again)
    await _settled()

    assert receivers.copies() == {email: 1, slack: 2}
    assert len(await _bell()) == 2


async def test_a_database_away_for_a_whole_run_loses_no_slo_of_several(agent, receivers, monkeypatch):
    """Neither the stamps, the row, nor taking the stamps back can be saved: every SLO is raised at the next run."""
    slack = await _channel("slack")
    budgets = [_budget("slo-1"), _budget("slo-2", operation="GET /cart")]
    decided = await agent._decide_burn_rate_alerts(budgets)

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as patched:
        patched.setattr(storage, "save_agent_memory", down)
        patched.setattr(slo_handlers, "_record_burn_alert", down)
        await agent.act_on_decided(decided)
    assert receivers.tried == []

    for _ in range(2):
        await _cycle(agent, *budgets)

    [(to, subject, body)] = receivers.got
    assert to == slack and "POST /pay" in subject + body and "GET /cart" in subject + body


async def test_an_alert_only_recorded_after_the_policy_changed_holds_no_real_one_back(agent, receivers):
    slack = await _channel("slack")
    decided = await agent._decide_burn_rate_alerts([_budget()])
    acts, agent.config = agent.config, AgentConfig(policy="record-only")
    await agent.act_on_decided(decided)
    agent.config = acts

    await _cycle(agent)

    assert receivers.copies() == {slack: 1}


async def test_who_has_an_alert_is_one_record_a_channel(agent, receivers):
    """Written whole, so a server that stops half-way leaves no channel down both as having the alert and as missing it."""
    email = await _channel("email")
    receivers.down.add(email)
    await _cycle(agent)

    record = agent.memory.get(f"alert_handed_slo-1_to_{email}")

    assert record["raised_at"] == agent.memory.get("alert_fired_slo-1_critical") and record["missed_at"]
    assert [key for key in agent.memory.all_keys if email in key] == [f"alert_handed_slo-1_to_{email}"]


async def test_a_channel_turned_off_and_on_again_while_it_waits_gets_the_alert(agent, receivers, monkeypatch):
    email = await _channel("email")
    with monkeypatch.context() as patched:
        patched.setattr(notifications_module, "_SENDS_AT_ONCE", 0)
        await _cycle(agent, settle=False)
    off = NotificationChannel(id=email, channel_type="email", enabled=False, config=CONFIG["email"])
    await storage.save_channel(off)
    notification_service._background._start_what_fits()
    await _settled()
    assert receivers.tried == []
    await _cycle(agent)

    await storage.save_channel(off.model_copy(update={"enabled": True}))
    for _ in range(2):
        await _cycle(agent)

    assert receivers.copies() == {email: 1}


async def test_an_alert_that_waited_past_its_window_goes_once_with_the_one_after_it(agent, receivers, monkeypatch):
    slack = await _channel("slack")
    with monkeypatch.context() as patched:
        patched.setattr(notifications_module, "_SENDS_AT_ONCE", 0)
        await _cycle(agent, settle=False)
        await _later(agent, minutes=61)
        await _cycle(agent, settle=False)
    notification_service._background._start_what_fits()
    await _settled()

    assert receivers.copies() == {slack: 1}


# --- how many at once ---------------------------------------------------------------------------


async def test_a_channel_with_too_much_waiting_is_sent_the_alert_later(agent, receivers, monkeypatch):
    slack = await _channel("slack")
    with monkeypatch.context() as patched:
        patched.setattr(notifications_module, "_SENDS_WAITING_PER_LINE", 0)
        await _cycle(agent)
    assert receivers.tried == []
    assert notifications_module.TOO_MANY_WAITING_MESSAGE in {one.note for one in await storage.list_notifications()}

    await _cycle(agent)

    assert receivers.copies() == {slack: 1}


async def test_two_webhooks_dont_share_a_line(agent, receivers):
    """A stalled one, with several services' alerts waiting for it, holds up no other of its type."""
    stuck, healthy = await _channel("webhook", "stuck"), await _channel("webhook", "healthy")
    receivers.held[stuck] = asyncio.Event()

    await _cycle(agent, *({**_budget(f"slo-{n}"), "service": f"svc-{n}"} for n in range(6)), settle=False)
    await asyncio.sleep(0.5)

    assert receivers.copies() == {healthy: 6}
    assert receivers.tried.count(stuck) == 1
    receivers.held[stuck].set()


async def test_one_tenant_cant_take_every_slot(agent, receivers):
    channels = [await _channel("webhook", f"w{n}") for n in range(notifications_module._SENDS_AT_ONCE + 2)]
    for one in channels:
        receivers.held[one] = asyncio.Event()

    await _cycle(agent, settle=False)
    await asyncio.sleep(0.1)

    assert len(receivers.tried) == notifications_module._SENDS_AT_ONCE_PER_TENANT < notifications_module._SENDS_AT_ONCE
    for one in channels:
        receivers.held[one].set()
    await _settled()
    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)


async def test_a_tenant_with_many_channels_doesnt_go_ahead_of_one_with_one(agent, receivers, isolated_test_tenant):
    tenants = [f"{isolated_test_tenant}-{name}" for name in "abc"]
    for tenant, count in zip(tenants, (20, 20, 1), strict=True):
        set_tenant_id(tenant)
        for _ in range(count):
            receivers.held[await _channel("webhook", tenant[-1])] = asyncio.Event()
        await _cycle(agent, settle=False)
    await asyncio.sleep(0.1)
    assert len(receivers.tried) == notifications_module._SENDS_AT_ONCE
    assert not any(one.startswith("c-") for one in receivers.tried)

    receivers.held[receivers.tried[0]].set()
    await asyncio.sleep(0.1)

    assert receivers.tried[-1].startswith("c-")
    for held in receivers.held.values():
        held.set()


# --- through the real dispatchers ---------------------------------------------------------------


async def test_each_kind_of_channel_gets_the_alert_in_its_own_form(agent, monkeypatch, no_mail_settings):
    """Slack's markup escaped, the webhook signed, the mail with plain headers: as any other message through them."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    posted: dict[str, httpx.Request] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        posted[request.url.host] = request
        return httpx.Response(200)

    async def allowed(url):
        return None

    for module in (slack_module, webhook_module):
        monkeypatch.setattr(module, "check_url", allowed)
        monkeypatch.setattr(module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    server = _Smtp()
    try:
        await _channel("slack")
        await _channel("webhook", config={**CONFIG["webhook"], "secret": "shared"})
        await _channel("email", config={"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "ops@example.com"})

        await _cycle(agent, _budget(operation="GET <!channel>"))
    finally:
        server.stop()
        destinations._parse_allowlist.cache_clear()

    assert "GET &lt;!channel&gt; on checkout" in json.loads(posted["hooks.slack.com"].content)["text"]
    hook = posted["pager.example.com"]
    payload = json.loads(hook.content)
    assert payload["subject"] == "GET <!channel> on checkout is burning its availability budget"
    assert hook.headers["X-AgentTel-Signature"] == hmac.new(b"shared", hook.content, hashlib.sha256).hexdigest()
    assert hook.headers["Authorization"] == "Bearer header-secret"
    assert sorted((one.channel_type, one.status) for one in await storage.list_notifications()) == [
        ("email", "sent"), (BELL, "sent"), ("slack", "sent"), ("webhook", "sent"),
    ]
