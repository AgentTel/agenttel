"""PagerDuty gets burn alerts, and nothing else, through the delivery every channel has.

    a burn alert fires (critical or high) ──▶ send_alert ──▶ the bell, every channel, and PagerDuty: one keyed trigger per service
    it turns from high to critical ─────────▶ a trigger with the same key: the same PagerDuty alert
    another SLO on the service fires ───────▶ a trigger with the same key: the same PagerDuty alert
    the service's last open alert clears ───▶ a resolve with the same key: the PagerDuty alert closes
    a clear that leaves one open ───────────▶ nothing to PagerDuty: the page stays open
    a request for approval, a paused agent ─▶ never PagerDuty

PagerDuty here is a stand-in on loopback (tests/fake_pagerduty.py), which checks each body against the Events API
v2 request rules; nothing calls the real one. The SLO agent sends through the real ``send_alert``, its records,
its resends and the dispatcher's own retries: only the waits between tries are skipped.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agenttel_server.agents.error_budget import warning_delivery
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalStatus
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloType
from agenttel_server.platform import approval_delivery
from agenttel_server.platform.alert_events import sent_dedup_key
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.notifications import Alert, notification_service
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS, outage_key
from tests.alert_text import figures_of
from tests.fake_pagerduty import KEY, FakePagerDuty, fake_pagerduty
from tests.kit.receivers import (  # noqa: F401 - receivers is the kit's fixture
    Receivers,
    add_channel,
    receivers,
)
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic
from tests.test_alert_events import _budget, _restarted, _settled
from tests.test_slo_burn_lifecycle import _cycle as _full_cycle
from tests.test_slo_burn_lifecycle import _wait_out
from tests.test_slo_burn_lifecycle import execute_burn_rate_alert as _gated_alert

NEW_KEY = "Fake" * 7 + "wxyz"
SLACK = {"webhook_url": "https://hooks.slack.com/services/T0/B0/slack-secret"}


@pytest.fixture
def agent() -> SloAgent:
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


@pytest.fixture(autouse=True)
def _tried_every_cycle(monkeypatch):
    """The cycles here run within milliseconds: whoever missed is due again at the next one."""
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))


@pytest.fixture(autouse=True)
def _no_waits_between_tries() -> Iterator[list[float]]:
    waited: list[float] = []

    async def sleep(seconds: float) -> None:
        waited.append(seconds)

    with patch.object(dispatchers_base, "asyncio", SimpleNamespace(sleep=sleep)):
        yield waited


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


@pytest.fixture
def published(monkeypatch) -> list:
    """The agent's events, kept here rather than sent."""
    from agenttel_server.agents.coordinator import coordinator

    events: list = []

    async def publish_event(event) -> int:
        events.append(event)
        return 0

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    return events


@pytest.fixture
def pd() -> Iterator[FakePagerDuty]:
    with fake_pagerduty() as fake:
        yield fake


@pytest.fixture
def slack(monkeypatch) -> list[str]:
    """Slack, stood in for: the subjects it got."""
    got: list[str] = []

    async def deliver(channel, recipient, subject, body, max_retries=3, still_wanted=None):
        got.append(subject)
        return dispatchers_base.DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service._dispatchers["slack"], "deliver_with_retry", deliver)
    return got


async def _pagerduty_channel(*, enabled: bool = True, key: str = KEY) -> str:
    channel_id = f"pd-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type="pagerduty", enabled=enabled, config={"routing_key": key, "region": "us"},
    ))
    return channel_id


async def _slack_channel() -> str:
    channel_id = f"slack-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="slack", config=SLACK))
    return channel_id


async def _fire(agent: SloAgent, *budgets: dict) -> list:
    done = await agent.act_on_decided(await agent._decide_burn_rate_alerts(list(budgets)))
    await _settled()
    return done


def _open_entry(agent: SloAgent, slo_id: str, *severities: str) -> dict:
    """What observe() hands the clear for these open severities of an SLO (cleared_burn_alerts' shape)."""
    opened = agent.memory.get(OPEN_BURN_ALERTS)[slo_id]
    return {
        "slo_id": slo_id, "slo_name": f"name-{slo_id}", "service": "checkout", "operation": "POST /pay",
        "slo_type": "availability", "budget_remaining": 0.4, "reason": "stopped_firing",
        "severities": [{"severity": severity, "fired_at": opened[severity]["fired_at"]} for severity in severities],
    }


async def _clear(agent: SloAgent, slo_id: str, *severities: str) -> list:
    done = await agent.act_on_decided(await agent._decide_cleared_burn_alerts([_open_entry(agent, slo_id, *severities)]))
    await _settled()
    return done


async def _records(channel_type: str) -> list[tuple[str, str]]:
    return [(n.subject, n.status) for n in await storage.list_notifications(limit=None) if n.channel_type == channel_type]


# --- fire, resolve, fire again -------------------------------------------------------------------------------


async def test_a_burn_alert_sends_one_keyed_trigger_and_its_clear_the_resolve(agent, pd, slack):
    await _pagerduty_channel()
    await _slack_channel()

    await _fire(agent, _budget("s1"))

    [trigger] = pd.of("trigger")
    key = sent_dedup_key(outage_key(get_tenant_id(), "checkout"))
    assert trigger["dedup_key"] == key and len(key) == 64
    assert trigger["payload"]["severity"] == "critical"
    assert figures_of(trigger["payload"]["summary"]) == (
        "POST /pay on checkout is burning its availability budget (99.9%): "
        "Burning at 20× over the last hour, with 50.0% of its budget left. Severity: critical."
    )
    assert (trigger["payload"]["source"], trigger["payload"]["component"], trigger["payload"]["class"]) == (
        "checkout", "POST /pay", "slo_burn_rate",
    )
    assert trigger["client"] == "AgentTel" and "links" not in trigger  # no FRONTEND_URL, no link
    assert slack == ["POST /pay on checkout is burning its availability budget (99.9%)"]  # Slack still gets the words

    await _clear(agent, "s1", "critical")

    [resolve] = pd.of("resolve")
    assert resolve == {"routing_key": KEY, "event_action": "resolve", "dedup_key": key}
    assert pd.open == {}  # the PagerDuty alert is closed
    assert len(pd.events) == 2  # one trigger, one resolve, nothing else ever
    assert [status for _, status in await _records("pagerduty")] == ["sent", "sent"]


async def test_a_burn_that_comes_back_after_its_resolve_opens_a_new_alert(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1"))
    await _clear(agent, "s1", "critical")
    await _fire(agent, _budget("s1"))

    assert [body["event_action"] for body in pd.taken] == ["trigger", "resolve", "trigger"]
    assert len({body["dedup_key"] for body in pd.taken}) == 1
    assert pd.alerts_opened == 2 and list(pd.open) == [pd.taken[0]["dedup_key"]]


async def test_a_burn_held_back_in_its_window_sends_no_second_trigger(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1"))
    await _fire(agent, _budget("s1"))

    assert len(pd.of("trigger")) == 1


# --- one key per outage: a severity change or another SLO updates the same alert ----------------------------------------------


async def test_high_turning_critical_updates_the_same_alert_and_one_resolve_closes_it(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1", "high"))
    await _fire(agent, _budget("s1", "critical"))

    triggers = pd.of("trigger")
    assert [t["payload"]["severity"] for t in triggers] == ["error", "critical"]
    assert triggers[0]["dedup_key"] == triggers[1]["dedup_key"]
    assert pd.alerts_opened == 1  # one PagerDuty alert, not two

    await _clear(agent, "s1", "critical")  # the high alert is still open: the page stays open
    assert pd.of("resolve") == [] and len(pd.open) == 1

    await _clear(agent, "s1", "high")  # the last one: now it closes
    assert len(pd.of("resolve")) == 1 and pd.open == {}


async def test_two_slos_on_one_service_are_one_alert_closed_by_the_last_to_clear(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1"), _budget("s2", "high"))

    [trigger] = pd.of("trigger")  # one for the service, from its worst SLO
    assert trigger["payload"]["severity"] == "critical" and trigger["payload"]["custom_details"]["slo"] == "name-s1"

    await _clear(agent, "s1", "critical")  # s2 still burns: the alert stays open
    assert pd.of("resolve") == [] and len(pd.open) == 1

    await _clear(agent, "s2", "high")
    assert len(pd.of("resolve")) == 1 and pd.open == {} and pd.alerts_opened == 1


async def test_an_slo_that_starts_burning_during_the_outage_joins_its_alert(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1", "high"))
    await _fire(agent, _budget("s2", "high"))

    assert len({t["dedup_key"] for t in pd.of("trigger")}) == 1 and pd.alerts_opened == 1


async def test_a_medium_alert_that_clears_last_still_closes_the_alert_critical_opened(agent, pd, slack):
    """The clear that ends the outage closes the page, however bad its own alert was: a medium one's resolve goes to
    no other channel."""
    await _pagerduty_channel()
    await _slack_channel()
    await _fire(agent, _budget("s1", "critical"))
    await _fire(agent, _budget("s2", "medium"))

    await _clear(agent, "s1", "critical")
    assert pd.of("resolve") == [] and len(pd.open) == 1  # s2 still burns
    told = len(slack)

    await _clear(agent, "s2", "medium")
    assert len(pd.of("resolve")) == 1 and pd.open == {}
    assert len(slack) == told


async def test_a_resolve_that_missed_is_dropped_once_another_slo_opens_a_new_outage(agent, pd):
    """Sent late, it would close the new outage's alert, which has the same key."""
    await _pagerduty_channel()
    await _fire(agent, _budget("s1"))
    pd.statuses = [503, 503, 503]
    await _clear(agent, "s1", "critical")
    assert pd.of("resolve") == [] and len(pd.open) == 1

    await _fire(agent, _budget("s2"))
    await agent.act_on_decided(await agent._decide_resolve_resends())
    await _settled()
    assert pd.of("resolve") == [] and len(pd.open) == 1  # s2 burns: the alert stays open

    await _clear(agent, "s2", "critical")
    assert len(pd.of("resolve")) == 1 and pd.open == {}


async def test_a_medium_burn_never_pages(agent, pd):
    await _pagerduty_channel()

    await _fire(agent, _budget("s1", "medium"))

    assert pd.events == []


# --- a quiet route ------------------------------------------------------------------------------------------


async def test_an_alert_on_a_quiet_route_is_resolved_when_1_request_in_10_fails(
    heuristic_slo_agent, memory_telemetry_store, published, pd,
):
    """Measured from the store: 1 bad request in 10 reads 100x, but on too few to fire, so the page closes."""
    agent = heuristic_slo_agent
    await _pagerduty_channel()
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10, errors=1)
    from tests.test_slo_burn_lifecycle import _alert, _entry

    await _gated_alert(agent.id, agent.memory, _alert(_entry(slo.id, slo_name=slo.name, operation=OPERATION)))
    await _settled()
    assert len(pd.of("trigger")) == 1

    await _full_cycle(agent)  # the first quiet run starts the wait
    await _wait_out(agent, slo.id, "critical")
    await _full_cycle(agent)
    await _settled()

    [resolve] = pd.of("resolve")
    assert resolve["dedup_key"] == pd.of("trigger")[0]["dedup_key"] and pd.open == {}


# --- a channel that's down, a restart ------------------------------------------------------------------------


async def test_a_trigger_owed_across_a_restart_goes_once_pagerduty_answers(agent, pd, _no_waits_between_tries):
    await _pagerduty_channel()
    pd.statuses = [500, 500, 500]  # the first send's three tries

    await _fire(agent, _budget("s1"))
    assert pd.taken == [] and len(pd.events) == 3
    assert _no_waits_between_tries == [1.0, 2.0]  # between its three tries
    assert await _records("pagerduty") == [("POST /pay on checkout is burning its availability budget (99.9%)", "failed")]

    fresh = await _restarted(agent)
    raised_again = await fresh._decide_burn_rate_alerts([_budget("s1")])
    assert [bool(action.finishes) for action in raised_again] == [True]  # for whoever missed it, not a new alert
    await fresh.act_on_decided(raised_again)
    await _settled()
    await _fire(fresh, _budget("s1"))

    assert len(pd.of("trigger")) == 1  # it went, once
    assert pd.alerts_opened == 1


async def test_a_resolve_owed_across_a_restart_goes_once_pagerduty_answers(agent, pd):
    await _pagerduty_channel()
    await _fire(agent, _budget("s1"))
    pd.statuses = [503, 503, 503]

    await _clear(agent, "s1", "critical")
    assert pd.of("resolve") == [] and len(pd.open) == 1

    fresh = await _restarted(agent)
    for _ in range(2):
        await fresh.act_on_decided(await fresh._decide_resolve_resends())
        await _settled()

    assert len(pd.of("resolve")) == 1 and pd.open == {}


async def test_a_rate_limited_trigger_waits_as_pagerduty_asks(agent, pd, _no_waits_between_tries):
    await _pagerduty_channel()
    pd.statuses = [429, 429]

    await _fire(agent, _budget("s1"))

    assert _no_waits_between_tries == [30.0, 60.0] and len(pd.of("trigger")) == 1


async def test_a_trigger_still_waiting_to_try_again_is_dropped_once_its_alert_cleared(agent, pd, monkeypatch):
    """PagerDuty asks for 30 s, then 60 s. An SLO removed meanwhile clears at once: a trigger after that would open
    an alert that nothing closes."""
    await _pagerduty_channel()
    pd.statuses = [429]

    async def cleared_meanwhile(_seconds: float) -> None:
        entry = {**_open_entry(agent, "s1", "critical"), "reason": "slo_removed"}
        await agent.act_on_decided(await agent._decide_cleared_burn_alerts([entry]))

    monkeypatch.setattr(dispatchers_base, "asyncio", SimpleNamespace(sleep=cleared_meanwhile))
    await _fire(agent, _budget("s1"))
    await _settled()

    assert pd.of("trigger") == [] and pd.open == {}


async def test_a_resolve_still_waiting_to_try_again_is_dropped_once_a_new_outage_opened(agent, pd, monkeypatch):
    """The new outage has the same key: the late resolve would close its alert."""
    await _pagerduty_channel()
    await _fire(agent, _budget("s1"))
    pd.statuses = [429]

    async def burning_again(_seconds: float) -> None:
        await agent.act_on_decided(await agent._decide_burn_rate_alerts([_budget("s2")]))

    monkeypatch.setattr(dispatchers_base, "asyncio", SimpleNamespace(sleep=burning_again))
    await _clear(agent, "s1", "critical")
    await _settled()

    assert pd.of("resolve") == [] and len(pd.open) == 1


# --- another key, or region, while an outage is on ------------------------------------------------------------


def _sent(pd: FakePagerDuty) -> list[tuple[str, str]]:
    return [(body["event_action"], body["routing_key"]) for body in pd.events]


async def _edit(client, channel_id: str, config: dict) -> None:
    answer = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": config})
    assert answer.status_code == 200, answer.text
    await _settled()


async def test_another_key_closes_the_old_services_alert_and_opens_the_new_ones(agent, client):
    """PagerDuty drops a resolve sent with another key than its trigger's: the old service's alert would stay open for
    good, and take in the service's next outage without telling anyone."""
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        await _fire(agent, _budget("s1"))

        await _edit(client, channel_id, {"routing_key": NEW_KEY})
        assert _sent(pd) == [("trigger", KEY), ("resolve", KEY)]

        await _fire(agent, _budget("s1"))  # the next cycle: the burn goes on
        await _fire(agent, _budget("s1"))
        await _clear(agent, "s1", "critical")

    assert _sent(pd) == [("trigger", KEY), ("resolve", KEY), ("trigger", NEW_KEY), ("resolve", NEW_KEY)]
    assert len({body["dedup_key"] for body in pd.events}) == 1


async def test_another_region_does_too(agent, client, pd):
    channel_id = await _pagerduty_channel()
    await _fire(agent, _budget("s1"))

    await _edit(client, channel_id, {"routing_key": KEY, "region": "eu"})
    await _fire(agent, _budget("s1"))

    assert [action for action, _ in _sent(pd)] == ["trigger", "resolve", "trigger"]


async def test_a_key_put_back_opens_the_alert_there_again(agent, client):
    """The first service's alert was resolved as its key went: having had it once isn't having it now."""
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        for key in (KEY, NEW_KEY, KEY):
            await _edit(client, channel_id, {"routing_key": key})
            await _fire(agent, _budget("s1"))

    assert _sent(pd) == [
        ("trigger", KEY), ("resolve", KEY), ("trigger", NEW_KEY), ("resolve", NEW_KEY), ("trigger", KEY),
    ]


@pytest.mark.parametrize("off_meanwhile", [False, True])
async def test_a_key_put_back_before_the_agent_looked_opens_it_again_too(agent, client, off_meanwhile):
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        await _fire(agent, _budget("s1"))

        await _edit(client, channel_id, {"routing_key": NEW_KEY})
        if off_meanwhile:
            await client.patch(f"/api/notifications/channels/{channel_id}", json={"enabled": False})
            await _fire(agent, _budget("s1"))
            await client.patch(f"/api/notifications/channels/{channel_id}", json={"enabled": True})
        await _edit(client, channel_id, {"routing_key": KEY})
        await _fire(agent, _budget("s1"))

    assert [sent for sent in _sent(pd) if sent[1] == KEY] == [("trigger", KEY), ("resolve", KEY), ("trigger", KEY)]
    assert len(pd.open) == 1


async def test_a_clear_decided_but_not_run_yet_is_closed_with_the_old_key_too(agent, client):
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        await _fire(agent, _budget("s1"))
        await agent._decide_cleared_burn_alerts([_open_entry(agent, "s1", "critical")])

        await _edit(client, channel_id, {"routing_key": NEW_KEY})

        assert pd.open == {}


@pytest.mark.parametrize("change", ["key", "removed"])
async def test_a_resolve_still_owed_goes_with_the_old_key(agent, client, change):
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        await _fire(agent, _budget("s1"))
        pd.statuses = [503, 503, 503]
        await _clear(agent, "s1", "critical")
        assert len(pd.open) == 1  # PagerDuty was down: the resolve is owed

        if change == "key":
            await _edit(client, channel_id, {"routing_key": NEW_KEY})
        else:
            assert (await client.delete(f"/api/notifications/channels/{channel_id}")).status_code == 200
            await _settled()

        assert pd.open == {} and [body["routing_key"] for body in pd.of("resolve")] == [KEY]


async def test_a_channel_removed_beside_another_with_its_key_closes_nothing(agent, client, pd):
    first, second = await _pagerduty_channel(), await _pagerduty_channel()
    await _fire(agent, _budget("s1"))

    assert (await client.delete(f"/api/notifications/channels/{first}")).status_code == 200
    await _settled()
    assert len(pd.open) == 1

    await _clear(agent, "s1", "critical")
    assert pd.open == {} and await storage.get_channel(second)


async def test_an_edit_that_keeps_the_key_changes_nothing_there(agent, client, pd):
    channel_id = await _pagerduty_channel()
    await _fire(agent, _budget("s1"))

    await _edit(client, channel_id, {"name": "Checkout on-call"})
    await _fire(agent, _budget("s1"))

    assert _sent(pd) == [("trigger", KEY)]


async def test_a_trigger_still_waiting_when_the_key_changes_goes_to_the_new_service_alone(agent, client, monkeypatch):
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel()
        pd.statuses = [429]

        async def edited_meanwhile(_seconds: float) -> None:
            channel = await storage.get_channel(channel_id)
            await storage.save_channel(channel.model_copy(update={"config": {**channel.config, "routing_key": NEW_KEY}}))

        monkeypatch.setattr(dispatchers_base, "asyncio", SimpleNamespace(sleep=edited_meanwhile))
        await _fire(agent, _budget("s1"))
        await _fire(agent, _budget("s1"))

    assert [(body["event_action"], body["routing_key"]) for body in pd.taken] == [("trigger", NEW_KEY)]


async def test_removing_the_channel_closes_what_it_has_open(agent, client, pd):
    channel_id = await _pagerduty_channel()
    await _fire(agent, _budget("s1"))
    await _fire(agent, _budget("s2", service="search"))

    answer = await client.delete(f"/api/notifications/channels/{channel_id}")
    assert answer.status_code == 200, answer.text
    await _settled()
    await _clear(agent, "s1", "critical")

    assert len(pd.of("trigger")) == len(pd.of("resolve")) == 2 and pd.open == {}


async def test_a_trigger_still_waiting_when_the_channel_is_removed_opens_nothing(agent, pd, monkeypatch):
    channel_id = await _pagerduty_channel()
    pd.statuses = [429]

    async def removed_meanwhile(_seconds: float) -> None:
        await storage.delete_channel(channel_id)

    monkeypatch.setattr(dispatchers_base, "asyncio", SimpleNamespace(sleep=removed_meanwhile))
    await _fire(agent, _budget("s1"))

    assert pd.taken == [] and pd.open == {}


async def test_what_the_agent_keeps_of_a_channel_never_holds_its_key(agent, pd):
    await _pagerduty_channel()
    await _fire(agent, _budget("s1"))

    kept = await storage.load_agent_memory_prefix("slo-agent", get_tenant_id(), "")
    assert any("_to_pd-" in key for key in kept)
    assert KEY not in json.dumps(kept, default=str)


# --- the channel off, a bad key -----------------------------------------------------------------------------


async def test_a_channel_turned_off_gets_nothing(agent, pd, slack):
    await _pagerduty_channel(enabled=False)
    await _slack_channel()

    await _fire(agent, _budget("s1"))
    await _clear(agent, "s1", "critical")

    assert pd.events == [] and len(slack) == 2


async def test_a_bad_routing_key_is_tried_once_and_its_record_says_so(agent, pd):
    await _pagerduty_channel(key="X" * 32)  # well formed, but PagerDuty doesn't know it

    await _fire(agent, _budget("s1"))

    assert len(pd.events) == 1  # a 400 gets the same answer every time: no second try
    [(subject, status)] = await _records("pagerduty")
    assert status == "failed"
    [record] = [n for n in await storage.list_notifications(limit=None) if n.channel_type == "pagerduty"]
    assert record.note == "PagerDuty refused the alert: check the integration key and the service region (400)"


# --- nothing but burn alerts --------------------------------------------------------------------------------


async def test_a_request_for_approval_never_pages(pd, slack):
    """Every request goes to every channel that's on (approval_delivery): PagerDuty is not one it reaches."""
    pd_id = await _pagerduty_channel()
    slack_id = await _slack_channel()
    from agenttel_server.platform.approval import approval_workflow

    request = await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_freeze",
        description="Freeze deploys to checkout", reasoning="The budget is spent", risk_level="critical",
        params={"service": "checkout"},
    )
    await _settled()
    await approval_delivery.send_owed()  # the sweep: anyone still owed it
    await _settled()

    assert pd.events == []
    assert slack == ["Freeze deploys to checkout"]
    from agenttel_server.platform.approval import waiting_handovers

    [waiting] = [one for one in await waiting_handovers() if one.request.id == request.id]
    assert waiting.request.status == ApprovalStatus.PENDING
    assert slack_id in waiting.handed and pd_id not in waiting.handed  # never put down as having it, or owed it


async def test_a_paused_agent_never_pages(pd, slack):
    await _pagerduty_channel()
    await _slack_channel()
    from agenttel_server.platform.notifications import Alert

    class Notice:
        def owed(self, to):
            return Alert(subject="slo-agent has stopped", body="paused", severity="critical", link="/agents/slo-agent")

        async def still_wanted(self, to):
            return True

        async def taken(self, to):
            return True

        async def not_sent(self, to):
            return None

    await notification_service.send_alert(Notice(), recipient="ops-team", event_type="agent_error", every_channel=True)
    await _settled()

    assert pd.events == [] and slack == ["slo-agent has stopped"]
    assert ("slo-agent has stopped", "sent") in await _records("in_app")


async def test_a_plain_message_to_pagerduty_is_not_sent(pd):
    await _pagerduty_channel()

    record = await notification_service.send("pagerduty", "ops", "Digest", "A digest")

    assert pd.events == []
    assert (record.status, record.note) == ("failed", "PagerDuty gets burn alerts only, so this wasn't sent there")


# --- what leaves -------------------------------------------------------------------------------------------


async def test_no_body_sent_to_pagerduty_holds_the_tenant_id_or_its_name(agent, pd):
    await _pagerduty_channel()
    tenant = get_tenant_id()

    await _fire(agent, _budget("s1"), _budget("s2", "high"))
    await _clear(agent, "s1", "critical")
    await _clear(agent, "s2", "high")

    assert len(pd.taken) == 2  # one alert for the service: its trigger, then the resolve once both cleared
    for body in pd.events:
        text = json.dumps(body)
        assert tenant not in text
        assert "tenant" not in text.lower()


async def test_a_trigger_links_back_to_the_slo_when_the_app_has_an_address(agent):
    with fake_pagerduty(frontend_url="https://app.example.com") as pd:
        await _pagerduty_channel()
        await _fire(agent, _budget("s1"))

    [trigger] = pd.of("trigger")
    assert trigger["client_url"] == "https://app.example.com/slos/s1"
    assert trigger["links"] == [{"href": "https://app.example.com/slos/s1", "text": "Open in AgentTel"}]



async def test_a_budget_warning_is_never_sent_to_pagerduty_nor_owed(pd, receivers: Receivers, monkeypatch):  # noqa: F811
    """A budget warning carries no page events, so PagerDuty never gets one. Were the channel owed it, the warning
    would be sent again every cycle for good; a webhook that was down is owed it until it has it."""
    monkeypatch.setattr(warning_delivery, "_LONGEST_WAIT", timedelta(0))
    await _pagerduty_channel()
    webhook = await add_channel("webhook")
    receivers.down.add(webhook)
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    warning = warning_delivery.KeptWarning(
        "checkout", "orange", datetime.now(timezone.utc), Alert("t", "b", "high", "/agents/error-budget-agent"),
    )

    async def send(*, first: bool) -> None:
        delivery = warning_delivery.WarningDelivery(agent.memory, warning, await warning_delivery.channels_now())
        if first:
            await delivery.keep()
        await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert")
        await _settled()

    zones = {"checkout": {"zone": "orange"}}
    await send(first=True)
    assert receivers.copies() == {} and pd.events == []
    assert [action.params["service"] for action in await agent._warnings_to_send_again(zones, [])] == ["checkout"]

    receivers.down.clear()
    await send(first=False)  # as the agent's resend does
    assert receivers.copies() == {webhook: 1} and pd.events == []
    assert await agent._warnings_to_send_again(zones, []) == []
