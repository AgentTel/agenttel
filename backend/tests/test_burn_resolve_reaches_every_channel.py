"""A burn alert's resolve message goes where the alert went, on the same delivery, once to each.

    the burn stops ──▶ burn_rate_alert_cleared ──▶ the bell            always
                                              ├──▶ each channel on    for a critical or high alert, on its own
                                              └──▶ SLO_BURN_CLEARED   once, with the alert's dedup_key
    medium ───────────────────────────────────────▶ the bell only
    a channel that missed it ──▶ sent it again at a later cycle, alone, until it has it, the SLO fires again, or a
                                 day has passed; still one clear in the audit log and the events
    no alert went out ─────────▶ nothing to resolve

Nothing here leaves the process: every receiver is stood in for.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo import handlers as slo_handlers
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.alert_delivery import fired_stamp
from agenttel_server.agents.slo.handlers import open_burn_alerts
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS

ROWS = {"critical": (1, 14.4), "high": (6, 6.0), "medium": (24, 3.0)}
CONFIG = {
    "slack": {"webhook_url": "https://hooks.slack.com/services/T0/B0/slack-secret"},
    "webhook": {"url": "https://pager.example.com/hook/url-secret"},
    "email": {"smtp_host": "mail.example.com", "smtp_password": "mail-secret", "to": "ops@example.com"},
}
PAGE = "POST /pay on checkout is burning its availability budget"
RESOLVED = "POST /pay on checkout has stopped burning its availability budget"


def _budget(slo_id: str = "slo-1", severity: str = "critical", service: str = "checkout") -> dict:
    hours, threshold = ROWS[severity]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": service, "operation": "POST /pay", "slo_type": "availability",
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
    """The cycles here run within milliseconds: whoever missed is due again at once."""
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


@pytest.fixture
def published(monkeypatch) -> list[AgentEvent]:
    events: list[AgentEvent] = []

    async def publish_event(event: AgentEvent) -> int:
        events.append(event)
        return 0

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    return events


class _Receivers:
    """Stands in for every Slack, webhook and mail server: what each channel was sent, and which are down."""

    def __init__(self) -> None:
        self.got: list[tuple[str, str]] = []
        self.tried: list[tuple[str, str]] = []
        self.down: set[str] = set()
        self.held: dict[str, asyncio.Event] = {}

    async def __call__(self, channel, recipient, subject, body, max_retries=3) -> DeliveryOutcome:
        self.tried.append((channel.id, subject))
        if channel.id in self.held:
            await self.held[channel.id].wait()
        if channel.id in self.down:
            return DeliveryOutcome(delivered=False, problem="unreachable")
        self.got.append((channel.id, subject))
        return DeliveryOutcome(delivered=True)

    def copies(self, subject: str = RESOLVED) -> dict[str, int]:
        ids = [channel_id for channel_id, got in self.got if got == subject]
        return {channel_id: ids.count(channel_id) for channel_id in sorted(set(ids))}


@pytest.fixture
def receivers(monkeypatch) -> _Receivers:
    stand_in = _Receivers()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", stand_in)
    return stand_in


async def _channel(channel_type: str) -> str:
    channel_id = f"{channel_type}-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type=channel_type, config=CONFIG[channel_type]))
    return channel_id


async def _settled() -> None:
    await notification_service.stop_background_sends(grace_seconds=5)


async def _fire(agent: SloAgent, *budgets: dict, settle: bool = True) -> list:
    done = await agent.act_on_decided(await agent._decide_burn_rate_alerts(list(budgets) or [_budget()]))
    if settle:
        await _settled()
    return done


async def _clear(agent: SloAgent, settle: bool = True, *, only: str | None = None) -> list:
    """What a cycle decides and does once every open alert's burn has stopped (``only`` that severity's), past its
    wait."""
    cleared = [
        {
            "slo_id": slo_id, "slo_name": slo_id, "service": next(iter(severities.values()))["service"],
            "operation": "POST /pay", "slo_type": "availability", "budget_remaining": 0.4, "reason": "stopped_firing",
            "severities": [
                {"severity": severity, "fired_at": alert["fired_at"]} for severity, alert in severities.items()
                if only in (None, severity)
            ],
        }
        for slo_id, severities in open_burn_alerts(agent.memory).items()
    ]
    done = await agent.act_on_decided(await agent._decide_cleared_burn_alerts(cleared))
    if settle:
        await _settled()
    return done


async def _resend(agent: SloAgent, settle: bool = True) -> list:
    """What a cycle decides to send again, once it has sent it: an action that only finishes the clear isn't
    another of the agent's actions (it returns none)."""
    decided = await agent._decide_resolve_resends()
    assert await agent.act_on_decided(decided) == []
    if settle:
        await _settled()
    return decided


async def _bell() -> list[str]:
    return [record.subject for record, _read in await storage.list_inbox("someone", limit=50)]


async def _clear_rows() -> int:
    rows = await audit_logger.list_entries(agent_id="slo-agent")
    return len([row for row in rows if row.action_type == "burn_rate_alert_cleared"])


def _events(published: list[AgentEvent], event_type: EventType) -> list[AgentEvent]:
    return [e for e in published if e.event_type == event_type]


async def _after_restart() -> SloAgent:
    again = SloAgent()
    again.status, again.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    await again.memory.load()
    return again


# --- who gets it --------------------------------------------------------------------------------


@pytest.mark.parametrize("severity", ["critical", "high"])
async def test_a_resolve_reaches_every_channel_and_the_bell_once(agent, receivers, published, severity):
    channels = [await _channel("slack"), await _channel("webhook"), await _channel("email")]
    await _fire(agent, _budget(severity=severity))

    await _clear(agent)
    for _ in range(3):
        assert await _resend(agent) == []

    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    assert receivers.copies(PAGE) == dict.fromkeys(sorted(channels), 1)
    assert await _bell() == [RESOLVED, PAGE]
    resolved = [one for one in await storage.list_notifications() if one.subject == RESOLVED]
    assert sorted((one.channel_type, one.status, one.severity) for one in resolved) == [
        ("email", "sent", "info"), ("in_app", "sent", "info"), ("slack", "sent", "info"), ("webhook", "sent", "info"),
    ]
    [cleared] = _events(published, EventType.SLO_BURN_CLEARED)
    [fired] = _events(published, EventType.SLO_BURN_ALERT_FIRED)
    assert cleared.data["dedup_key"] == fired.data["dedup_key"] and cleared.data["fired_at"] == fired.data["fired_at"]


async def test_a_medium_resolve_stays_in_the_app(agent, receivers):
    await _channel("slack")
    await _fire(agent, _budget(severity="medium"))

    await _clear(agent)

    assert receivers.got == []
    assert await _bell() == [RESOLVED, PAGE]


async def test_a_channel_that_was_turned_off_gets_no_resolve(agent, receivers):
    slack = await _channel("slack")
    off = await _channel("webhook")
    await _fire(agent)
    channel = await storage.get_channel(off)
    await storage.save_channel(channel.model_copy(update={"enabled": False}))

    await _clear(agent)

    assert receivers.copies() == {slack: 1}


# --- one that misses it -------------------------------------------------------------------------


async def test_a_channel_that_missed_the_resolve_gets_it_when_back_and_only_once(agent, receivers, published):
    slack, email = await _channel("slack"), await _channel("email")
    await _fire(agent)
    receivers.down.add(email)

    await _clear(agent)
    for _ in range(2):
        assert [action.action_type for action in await _resend(agent)] == ["burn_rate_alert_cleared"]
    assert receivers.tried.count((email, RESOLVED)) == 3
    receivers.down.clear()
    await _resend(agent)
    for _ in range(2):
        assert await _resend(agent) == []

    assert receivers.copies() == {email: 1, slack: 1}
    assert (await _bell()).count(RESOLVED) == 1
    assert await _clear_rows() == 1 and len(_events(published, EventType.SLO_BURN_CLEARED)) == 1


async def test_a_resolve_still_on_its_way_isnt_sent_a_second_copy(agent, receivers):
    email = await _channel("email")
    await _fire(agent)
    receivers.held[email] = asyncio.Event()

    await _clear(agent, settle=False)
    await asyncio.sleep(0.05)
    assert await _resend(agent, settle=False) == []
    receivers.held[email].set()
    await _settled()

    assert receivers.copies() == {email: 1}


async def test_once_the_slo_fires_again_the_old_resolve_isnt_owed(agent, receivers):
    email = await _channel("email")
    await _fire(agent)
    receivers.down.add(email)
    await _clear(agent)
    await _fire(agent)  # the burn came back: a new alert
    receivers.down.clear()

    assert await _resend(agent) == []
    await _fire(agent)  # its own page, owed to the channel that missed it

    assert receivers.copies() == {}
    assert receivers.copies(PAGE) == {email: 2}  # the first page, then the new one


async def test_a_resolve_is_tried_again_for_a_day_at_most(agent, receivers, monkeypatch):
    email = await _channel("email")
    await _fire(agent)
    receivers.down.add(email)
    await _clear(agent)
    receivers.down.clear()
    monkeypatch.setattr(alert_delivery, "RESOLVE_KEPT_FOR", timedelta(0))
    read = []

    async def channels_on():
        read.append(True)
        return []

    monkeypatch.setattr(agent, "_channels_on", channels_on)

    assert await _resend(agent) == []
    assert receivers.copies() == {}
    assert read == []  # an old clear doesn't cost a read of the channels each cycle


async def test_a_page_still_waiting_for_a_channel_isnt_sent_after_its_resolve(agent, receivers):
    """The channel is busy with another service's page; this SLO's page waits behind it, and its burn stops
    meanwhile: the channel gets the resolve, not a page for a burn that's over."""
    email = await _channel("email")
    receivers.held[email] = asyncio.Event()
    await _fire(agent, _budget("slo-2", service="search"), settle=False)
    await asyncio.sleep(0.05)
    await _fire(agent, settle=False)

    open_now = open_burn_alerts(agent.memory)
    await agent.memory.set(OPEN_BURN_ALERTS, {"slo-1": open_now["slo-1"]})  # only checkout's burn stops
    await _clear(agent, settle=False)
    receivers.held[email].set()
    await _settled()

    assert [subject for channel_id, subject in receivers.got if channel_id == email] == [
        "POST /pay on search is burning its availability budget", RESOLVED,
    ]


async def test_a_page_missed_while_another_alert_of_its_slo_clears_reaches_the_channel_when_back(agent, receivers):
    """Critical went out hours ago and is still open, waiting out its clear, when a slow burn fires high on its
    own. The channel misses the high page, then critical clears: high still burns, so its page is still owed."""
    slack = await _channel("slack")
    await _fire(agent, _budget(severity="critical"))
    hours_ago = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    await agent.memory.set(fired_stamp("slo-1", "critical"), hours_ago)
    receivers.down.add(slack)
    await _fire(agent, _budget(severity="high"))
    await _clear(agent, only="critical")
    receivers.down.clear()

    await _fire(agent, _budget(severity="high"))  # still burning: raised again for the channel that missed it
    await _resend(agent)

    assert sorted(open_burn_alerts(agent.memory)["slo-1"]) == ["high"]
    assert receivers.copies(PAGE) == {slack: 2}  # the critical page, then the high one
    assert receivers.copies() == {slack: 1}  # critical's resolve


async def test_a_resolve_missed_stays_owed_when_another_severity_of_its_slo_fires_after_it(agent, receivers):
    """A medium alert, which goes to the bell only, opening after critical's clear: the channel that had the
    critical page still gets its resolve."""
    slack = await _channel("slack")
    await _fire(agent, _budget(severity="critical"))
    receivers.down.add(slack)
    await _clear(agent)
    await _fire(agent, _budget(severity="medium"))
    receivers.down.clear()

    await _resend(agent)

    assert sorted(open_burn_alerts(agent.memory)["slo-1"]) == ["medium"]
    assert receivers.copies() == {slack: 1}


# --- nothing to resolve -------------------------------------------------------------------------


async def test_no_resolve_without_an_alert_that_went_out(agent, receivers, published):
    await _channel("slack")
    agent.config = AgentConfig(policy="record-only")

    await _fire(agent)
    assert open_burn_alerts(agent.memory) == {}
    await _clear(agent)
    await _resend(agent)

    assert receivers.got == []
    assert RESOLVED not in await _bell()
    assert _events(published, EventType.SLO_BURN_CLEARED) == []
    assert _events(published, EventType.SLO_BURN_ALERT_FIRED) == []


async def test_record_only_sends_no_resolve_again(agent, receivers):
    email = await _channel("email")
    await _fire(agent)
    receivers.down.add(email)
    await _clear(agent)
    receivers.down.clear()
    agent.config = AgentConfig(policy="record-only")

    assert await _resend(agent) == []
    assert receivers.copies() == {}


# --- fire, clear, fire --------------------------------------------------------------------------


async def test_a_burn_that_comes_back_after_its_clear_is_a_new_alert_and_a_new_resolve(agent, receivers, published):
    slack = await _channel("slack")

    for _ in range(2):
        await _fire(agent)
        await _clear(agent)

    assert receivers.copies(PAGE) == {slack: 2} and receivers.copies() == {slack: 2}
    fired = [e.data["fired_at"] for e in _events(published, EventType.SLO_BURN_ALERT_FIRED)]
    cleared = [e.data["fired_at"] for e in _events(published, EventType.SLO_BURN_CLEARED)]
    assert len(set(fired)) == 2 and cleared == fired
    assert await _clear_rows() == 2


# --- tenants ------------------------------------------------------------------------------------


async def test_a_tenants_resolve_goes_to_its_own_channels_only(agent, receivers, published, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    set_tenant_id(second)
    theirs = await _channel("email")
    set_tenant_id(first)
    ours = await _channel("email")
    await _fire(agent)
    receivers.down.add(ours)
    await _clear(agent)

    set_tenant_id(second)
    receivers.down.clear()
    assert await _clear(agent) == [] and await _resend(agent) == []  # nothing of the first tenant's is open here
    assert open_burn_alerts(agent.memory) == {}
    assert await storage.list_notifications() == []
    set_tenant_id(first)
    await _resend(agent)

    assert (theirs, RESOLVED) not in receivers.tried
    assert receivers.copies() == {ours: 1}
    assert {e.tenant_id for e in published} == {first}


# --- a restart ----------------------------------------------------------------------------------


async def test_a_restart_remembers_who_has_the_resolve(agent, receivers):
    slack, email = await _channel("slack"), await _channel("email")
    await _fire(agent)
    receivers.down.add(email)
    await _clear(agent)
    receivers.down.clear()

    again = await _after_restart()
    await _resend(again)
    assert await _resend(again) == []

    assert receivers.copies() == {email: 1, slack: 1}
    assert (await _bell()).count(RESOLVED) == 1


async def test_a_clear_the_server_stopped_before_its_resolve_went_out_sends_it_after_the_restart(
    agent, receivers, published, monkeypatch,
):
    slack = await _channel("slack")
    await _fire(agent)

    send = slo_handlers._send_resolve

    async def stopped(action, delivery):
        return None

    monkeypatch.setattr(slo_handlers, "_send_resolve", stopped)
    await _clear(agent)
    monkeypatch.setattr(slo_handlers, "_send_resolve", send)
    monkeypatch.setattr(alert_delivery, "_FIRST_SEND_WAIT", timedelta(0))

    again = await _after_restart()
    assert await _clear(again) == []  # the clear ran: not decided again
    await _resend(again)
    assert await _resend(again) == []

    assert receivers.copies() == {slack: 1}
    assert (await _bell()).count(RESOLVED) == 1
    assert len(_events(published, EventType.SLO_BURN_CLEARED)) == 1


async def test_the_first_send_isnt_raced_by_a_resend(agent, receivers, monkeypatch):
    """A clear kept whose bell has no record yet may still be on its way: not sent again for a while."""
    await _channel("slack")
    await _fire(agent)

    async def stopped(action, delivery):
        return None

    monkeypatch.setattr(slo_handlers, "_send_resolve", stopped)
    await _clear(agent)

    assert await _resend(agent) == []


async def test_a_send_the_server_stopped_for_goes_out_after_the_restart(agent, receivers):
    slack, stuck = await _channel("slack"), await _channel("email")
    await _fire(agent)
    receivers.held[stuck] = asyncio.Event()
    await _clear(agent, settle=False)
    await asyncio.sleep(0.1)

    await notification_service.stop_background_sends(grace_seconds=0.01)
    receivers.held.clear()
    await _resend(await _after_restart())

    assert receivers.copies() == {slack: 1, stuck: 1}
    assert (await _bell()).count(RESOLVED) == 1



async def test_a_clear_with_nothing_open_sends_no_resolve(agent, receivers, published):
    await _channel("slack")

    assert await _clear(agent) == []
    assert receivers.got == [] and await _bell() == []
    assert published == []
