"""An action that failed gives its cadence stamps back: nothing was sent, so nothing may hold
the next one back. An action that ran, or waits for a person, keeps them."""

from __future__ import annotations

import asyncio
import uuid
from functools import partial

import pytest

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform import approval as approval_module
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.notifications import notification_service


def _budget(slo_id: str) -> dict:
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": "checkout", "operation": "POST /pay",
        "burn_rate": 20.0, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }


BUDGETS = [_budget("slo-1"), _budget("slo-2")]  # one service: one action, stamping both


@pytest.fixture
def agent() -> SloAgent:
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


def _stamps(agent: SloAgent) -> list[object]:
    return [agent.memory.get(f"alert_fired_{budget['slo_id']}_critical") for budget in BUDGETS]


async def _down(*args, **kwargs):
    raise RuntimeError("down")


def _act_ends_as(monkeypatch, agent, status: str) -> None:
    async def act(action: AgentAction) -> AgentAction:
        action.status = status
        return action

    monkeypatch.setattr(agent, "act", act)


async def test_an_action_that_fails_is_decided_again_with_a_failed_row_each_time(agent, monkeypatch):
    monkeypatch.setattr(slo_agent_module, "execute_burn_rate_alert", _down)

    for attempt in (1, 2):
        decided = await agent._decide_burn_rate_alerts(BUDGETS)
        assert len(decided) == 1, "the stamps were kept although nothing was sent"
        assert all(_stamps(agent))

        [done] = await agent.act_on_decided(decided)

        assert done.status == "failed"
        assert _stamps(agent) == [None, None]  # every SLO in the service's action
        rows = await audit_logger.list_entries(agent_id=agent.id)
        assert [row.status for row in rows] == ["failed"] * attempt


async def test_an_action_that_raises_is_decided_again(agent, monkeypatch):
    monkeypatch.setattr(agent, "act", _down)

    decided = await agent._decide_burn_rate_alerts(BUDGETS)

    assert await agent.act_on_decided(decided) == []
    assert _stamps(agent) == [None, None]
    assert len(await agent._decide_burn_rate_alerts(BUDGETS)) == 1


async def test_a_stamp_that_cant_be_given_back_doesnt_stop_the_cycle(agent, monkeypatch):
    monkeypatch.setattr(agent, "act", _down)
    decided = await agent._decide_burn_rate_alerts(BUDGETS)
    monkeypatch.setattr(agent, "take_back_stamps", _down)

    assert await agent.act_on_decided(decided) == []


@pytest.mark.parametrize("status", ["executed", "pending_approval", "denied"])
async def test_an_action_that_didnt_fail_keeps_its_stamps(agent, monkeypatch, status):
    _act_ends_as(monkeypatch, agent, status)

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))

    assert all(_stamps(agent))
    assert await agent._decide_burn_rate_alerts(BUDGETS) == []


async def test_a_failure_after_the_action_ran_keeps_its_stamps(agent, monkeypatch):
    _act_ends_as(monkeypatch, agent, "executed")
    monkeypatch.setattr(agent, "action_handled", _down)

    [done] = await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))

    assert done.status == "executed"
    assert all(_stamps(agent))


async def test_a_failed_action_isnt_handled(agent, monkeypatch):
    """action_handled is where a stamp can go: one written after a failure would hold back the retry."""
    handled: list[str] = []

    async def action_handled(action: AgentAction) -> None:
        handled.append(action.status)

    monkeypatch.setattr(agent, "action_handled", action_handled)
    _act_ends_as(monkeypatch, agent, "failed")

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))

    assert handled == []


async def test_a_custom_rule_that_fails_gets_its_cooldown_back_and_counts_no_fire(monkeypatch):
    agent = CustomAgent({
        "agent_id": "custom-failed", "rules": [
            {"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05, "cooldown_minutes": 10},
        ],
    })
    agent.config = AgentConfig(policy="auto-approve")
    analysis = {"llm_analysis": None, "violations": [{
        "rule_name": "errors", "service": "checkout", "operation": "POST /pay", "metric": "error_rate",
        "value": 0.2, "threshold": 0.05, "condition": "gt", "severity": "high",
        "action_type": "custom_alert", "cooldown_minutes": 10,
    }]}
    monkeypatch.setattr(agent, "act", _down)

    for _ in range(2):
        decided = await agent.decide(analysis)
        assert len(decided) == 1
        assert await agent.act_on_decided(decided) == []

    assert agent.get_rule_stats()["errors::checkout::POST /pay"]["fire_count"] == 0


# --- a request that is saved stays one request ------------------------------------------------


async def test_a_failure_after_a_request_is_saved_keeps_its_stamps(agent, monkeypatch):
    async def act(action: AgentAction) -> AgentAction:
        action.status = "pending_approval"
        raise RuntimeError("the audit write is down")

    monkeypatch.setattr(agent, "act", act)
    decided = await agent._decide_burn_rate_alerts(BUDGETS)

    await agent.act_on_decided(decided)

    assert all(_stamps(agent))
    assert await agent._decide_burn_rate_alerts(BUDGETS) == []


async def test_a_request_is_saved_even_if_telling_people_fails(monkeypatch):
    monkeypatch.setattr(approval_module.notification_service, "send", _down)

    request = await approval_module.approval_workflow.create_request(
        agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type="note", description="A note", reasoning="because",
    )

    assert (await storage.get_approval(request.id)).status.value == "pending"


# --- a page that didn't get out -----------------------------------------------------------------


async def _slack_channel() -> None:
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/x"}))


def _send_ends_as(monkeypatch, status: str) -> list[str]:
    sent: list[str] = []

    async def send(**kwargs) -> NotificationRecord:
        sent.append(kwargs["channel_type"])
        record = NotificationRecord(id=str(uuid.uuid4()), channel_type=kwargs["channel_type"], status=status)
        record.reached_nobody = status == "failed"
        return record

    monkeypatch.setattr(notification_service, "send", send)
    return sent


async def test_a_page_that_couldnt_be_started_is_decided_again(agent, monkeypatch):
    monkeypatch.setattr(notification_service, "send_later", _down)
    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))

    assert not any(_stamps(agent))
    assert len(await agent._decide_burn_rate_alerts(BUDGETS)) == 1


async def test_a_page_the_server_refused_in_the_background_is_decided_again(agent, monkeypatch):
    await _slack_channel()
    sent = _send_ends_as(monkeypatch, "failed")

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert sent == ["slack"]
    assert not any(_stamps(agent))
    assert len(await agent._decide_burn_rate_alerts(BUDGETS)) == 1


async def test_a_page_that_got_out_keeps_its_stamps(agent, monkeypatch):
    await _slack_channel()
    _send_ends_as(monkeypatch, "sent")

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert all(_stamps(agent))
    assert await agent._decide_burn_rate_alerts(BUDGETS) == []


async def test_a_page_past_what_can_wait_is_decided_again(agent, monkeypatch):
    await _slack_channel()
    monkeypatch.setattr(notification_service._background, "add", lambda *args: False)

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))

    assert not any(_stamps(agent))


async def test_a_page_that_reached_one_channel_of_two_keeps_its_stamps_and_goes_once(agent, monkeypatch):
    """One revoked channel mustn't send the healthy one the same page every cycle."""
    await _slack_channel()
    await _slack_channel()
    tried: list[str] = []

    async def dispatch(ends_at, channel, recipient, subject, body) -> DeliveryOutcome:
        tried.append(channel.id)
        return DeliveryOutcome(delivered=len(tried) == 1, problem=None if len(tried) == 1 else "unreachable")

    monkeypatch.setattr(notification_service, "_dispatch_until", dispatch)

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert len(tried) == 2
    assert [record.status for record in await storage.list_notifications()] == ["failed"]  # it still says one failed
    assert all(_stamps(agent))
    assert await agent._decide_burn_rate_alerts(BUDGETS) == []


async def test_a_page_that_reached_no_channel_of_two_is_decided_again(agent, monkeypatch):
    await _slack_channel()
    await _slack_channel()

    async def dispatch(ends_at, channel, recipient, subject, body) -> DeliveryOutcome:
        return DeliveryOutcome(delivered=False, problem="unreachable")

    monkeypatch.setattr(notification_service, "_dispatch_until", dispatch)

    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert not any(_stamps(agent))


async def test_a_page_a_shutdown_cut_off_or_never_started_is_decided_again(agent, monkeypatch):
    """A restart in the middle of an outage: the running sends are cancelled, the waiting ones never start, and neither holds anything back."""
    await _slack_channel()
    started = asyncio.Event()

    async def stuck(**kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(notification_service, "send", stuck)
    told: list[str] = []

    async def note(which: str) -> None:
        told.append(which)

    for which in ("running", "running too", "waiting"):
        await notification_service.send_later("slack", "ops-team", "S", "B", on_not_sent=partial(note, which))
    await started.wait()

    await notification_service.stop_background_sends(grace_seconds=0.01)

    assert sorted(told) == ["running", "running too", "waiting"]
    records = await storage.list_notifications()
    assert {record.note for record in records} == {notifications_module.SERVER_STOPPED_MESSAGE} and len(records) == 3


async def test_a_page_cut_off_by_a_shutdown_gives_its_stamps_back(agent, monkeypatch):
    await _slack_channel()

    async def stuck(**kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(notification_service, "send", stuck)
    await agent.act_on_decided(await agent._decide_burn_rate_alerts(BUDGETS))
    await asyncio.sleep(0)

    await notification_service.stop_background_sends(grace_seconds=0.01)

    assert not any(_stamps(agent))

