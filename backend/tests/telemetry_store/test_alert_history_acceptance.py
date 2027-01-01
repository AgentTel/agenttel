"""The SLO agent's burn alerts in the alert history, end to end, on each telemetry store.

    a burn-rate alert opens ──▶ one ``fired`` row   key <slo_id>:<severity>:<fired_at>, channel ''
        then clears ───────────▶ one ``cleared`` row, the same key
    each row is written just before its event goes out, so a subscriber reading the history finds it

Raised again while it burns, or for a channel that missed it, is the same alert: no second row. A clear run again
writes no second row. Record-only writes none. A write that fails changes nothing else.

The fixtures are the burn outage test's: each store behind the proxy, the pinned clock, the agent, what it
published, and stand-in receivers. Nothing leaves the process.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo.agent import SloAgent, cleared_burn_alerts
from agenttel_server.agents.slo.handlers import (
    execute_burn_rate_alert,
    execute_burn_rate_alert_cleared,
    open_burn_alerts,
    recorded_open_burns,
)
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.alert_history import AlertChange, AlertHistoryEntry
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.burn_events import outage_key
from tests.kit.receivers import Receivers as Down
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic
from tests.telemetry_store.test_slo_burn_outage_acceptance import (  # noqa: F401 - fixtures: each store, its clock, the agent, what it published, the receivers
    _nothing_left_running,
    agent,
    clock,
    published,
    receivers,
    store,
)

SOURCE = "slo-agent"
HISTORY_LOGGER = "agenttel_server.agents.slo.history"
FIRED, CLEARED = EventType.SLO_BURN_ALERT_FIRED, EventType.SLO_BURN_CLEARED
ROWS = {"critical": (1, 14.4), "high": (6, 6.0)}


def _key(data: dict) -> str:
    return f"{data['slo_id']}:{data['severity']}:{data['fired_at']}"


def _of(published: list[AgentEvent], event_type: EventType) -> list[AgentEvent]:  # noqa: F811
    return [e for e in published if e.event_type == event_type]


async def _history(**filters) -> list[AlertHistoryEntry]:
    return await storage.list_alert_history(source=SOURCE, **filters)


async def _alert_rows() -> list[tuple[str, str, str]]:
    return [(r.action_type, r.status, r.description) for r in await audit_logger.list_entries(agent_id=SOURCE)
            if r.action_type in ("burn_rate_alert", "burn_rate_alert_cleared")]


@pytest.fixture
def found_at_publish(monkeypatch, published) -> list[tuple[AgentEvent, list[AlertChange]]]:  # noqa: F811
    """A subscriber that reads the history of each burn event's alert when the event reaches it."""
    found: list[tuple[AgentEvent, list[AlertChange]]] = []
    deliver = coordinator.publish_event  # published's stand-in

    async def publish_event(event: AgentEvent) -> int:
        if event.event_type in (FIRED, CLEARED):
            found.append((event, [r.change for r in await _history(alert_key=_key(event.data))]))
        return await deliver(event)

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    return found


def _agent() -> SloAgent:
    fresh = SloAgent()
    fresh.status, fresh.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")
    return fresh


def _entry(slo_id: str, severity: str, operation: str = OPERATION) -> dict:
    hours, _ = ROWS[severity]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": SERVICE, "operation": operation, "slo_type": "availability",
        "severity": severity, "burn_rate": 20.0, "budget_remaining": 0.5,
        "alert_window": {"long_window_hours": hours, "short_window_minutes": 5,
                         "long_avg_burn_rate": 21.0, "short_avg_burn_rate": 22.0},
    }


def _budget(slo_id: str = "pay", severity: str = "critical") -> dict:
    """What observe() hands the alert decision for an SLO burning at this severity."""
    hours, threshold = ROWS[severity]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": SERVICE, "operation": OPERATION, "slo_type": "availability",
        "burn_rate": 20.0, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": severity, "threshold": threshold, "long_window_hours": hours,
                         "short_window_minutes": 5, "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }


async def _settled() -> None:
    await notification_service.stop_background_sends(grace_seconds=5)


async def _fire(agent: SloAgent, *budgets: dict) -> list[AgentAction]:  # noqa: F811
    """A cycle's alert decision and its actions, through the gate."""
    done = await agent.act_on_decided(await agent._decide_burn_rate_alerts(list(budgets) or [_budget()]))
    await _settled()
    return done


async def _raise(agent: SloAgent, *entries: dict) -> AgentAction:  # noqa: F811
    """A new burn-rate alert action for these SLOs, run in the gate: one raised after its window is a new action."""
    action = AgentAction(
        id=str(ULID()), agent_id=SOURCE, action_type="burn_rate_alert", description="burning",
        params={**entries[0], "slos": list(entries)}, tenant_id=get_tenant_id(),
    )
    with in_the_gate(SOURCE):
        done = await execute_burn_rate_alert(agent.id, agent.memory, action)
    await _settled()
    return done


def _stopped(agent: SloAgent, slo_id: str, *severities: str, opened=None) -> dict:  # noqa: F811
    """What observe() hands the clear decision once these severities of ``slo_id`` stopped burning."""
    opened = (opened if opened is not None else open_burn_alerts(agent.memory))[slo_id]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": opened[severities[0]]["service"],
        "operation": opened[severities[0]]["operation"], "slo_type": "availability", "budget_remaining": 0.4,
        "reason": "stopped_firing", "severities": [{"severity": s, "fired_at": opened[s]["fired_at"]} for s in severities],
    }


async def _decide_and_act(agent: SloAgent, *entries: dict) -> list[AgentAction]:  # noqa: F811
    done = await agent.act_on_decided(await agent._decide_cleared_burn_alerts(list(entries)))
    await _settled()
    return done


async def _run_clear(agent: SloAgent, stopped: dict) -> AgentAction:  # noqa: F811
    """A clear action carried out, in the gate, as an approved one is."""
    action = AgentAction(
        id=str(ULID()), agent_id=SOURCE, action_type="burn_rate_alert_cleared", description="cleared",
        params=stopped, tenant_id=get_tenant_id(),
    )
    with in_the_gate(SOURCE):
        done = await execute_burn_rate_alert_cleared(agent.id, agent.memory, action)
    await _settled()
    return done


async def _slack() -> str:
    channel_id = f"slack-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/T0/B0/h"},
    ))
    return channel_id


# --- a real burn on a quiet route: it fires, then clears --------------------------------------------------------


async def _minute(store, clock, minute: int, *, errors: float) -> None:  # noqa: F811
    await write_traffic(store, SERVICE, OPERATION, requests=10, errors=errors, at=clock.at(minute) + timedelta(seconds=30))


async def _cycle(agent: SloAgent, clock, minutes: float) -> None:  # noqa: F811
    clock.to(minutes)
    agent._last_fingerprint_by_tenant.clear()
    await agent.run_cycle()
    await _settled()


@pytest.mark.timeout(120)  # about 15 agent cycles over a real store
async def test_a_burn_alert_that_fires_and_clears_leaves_one_fired_and_one_cleared_row(
    store, clock, agent, published, receivers, found_at_publish,  # noqa: F811
):
    await seed_operation(history=False)
    for minute in range(-70, 0):  # 70 minutes of a quiet route, every request failing in the last 5
        await _minute(store, clock, minute, errors=10 if minute >= -5 else 0)
    await save_slo(SloType.AVAILABILITY, 0.999)

    await _cycle(agent, clock, 0)
    for minute in range(0, 14):  # one bad request in 6 minutes: too few to fire, so it clears
        await _minute(store, clock, minute, errors=1 if minute % 6 == 5 else 0)
        await _cycle(agent, clock, minute + 1)

    [fired] = _of(published, FIRED)
    [cleared] = _of(published, CLEARED)
    key = _key(fired.data)
    assert _key(cleared.data) == key
    rows = await _history()
    assert [(r.change, r.alert_key) for r in rows] == [(AlertChange.CLEARED, key), (AlertChange.FIRED, key)]
    cleared_row, fired_row = rows
    for row, event, at in ((fired_row, fired, "fired_at"), (cleared_row, cleared, "cleared_at")):
        assert (row.source, row.channel, row.service, row.severity) == (SOURCE, "", SERVICE, "critical")
        assert row.changed_at == datetime.fromisoformat(event.data[at])
        assert row.details == event.data
    assert fired_row.cycle_id is not None  # written in the agent's cycle
    assert [(event.event_type, changes) for event, changes in found_at_publish] == [
        (FIRED, [AlertChange.FIRED]), (CLEARED, [AlertChange.CLEARED, AlertChange.FIRED]),
    ]


# --- the same alert again writes nothing ------------------------------------------------------------------------


async def test_an_alert_raised_again_while_it_burns_writes_no_second_row(store, agent, published, monkeypatch):  # noqa: F811
    down = Down()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", down)
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))
    slack = await _slack()
    down.down.add(slack)
    await _fire(agent, _budget())
    down.down.clear()

    await _fire(agent, _budget())  # held back, and raised again for the channel that missed it
    assert down.copies() == {slack: 1}
    await _raise(agent, _entry("pay", "critical"))  # past its window, while it still burns: the same alert

    [fired] = _of(published, FIRED)
    assert [(r.change, r.alert_key) for r in await _history()] == [(AlertChange.FIRED, _key(fired.data))]


async def test_a_clear_that_runs_again_writes_one_cleared_row(store, clock, agent, published, receivers):  # noqa: F811
    await _raise(agent, _entry("pay", "critical"))
    stopped = _stopped(agent, "pay", "critical")

    await _run_clear(agent, stopped)
    clock.to(1)
    await _run_clear(agent, stopped)  # the same clear carried out a second time
    assert await _decide_and_act(agent, stopped) == []  # and handed once more: it ran

    first, second = _of(published, CLEARED)  # each run sent its event
    [row] = [r for r in await _history() if r.change == AlertChange.CLEARED]
    assert row.alert_key == _key(first.data) == _key(second.data)
    assert row.changed_at == datetime.fromisoformat(first.data["cleared_at"]) != datetime.fromisoformat(
        second.data["cleared_at"],
    )  # the first write's


async def test_after_a_restart_the_clear_is_written_for_the_alert_that_fired_before_it(
    store, agent, published, receivers,  # noqa: F811
):
    await _raise(agent, _entry("pay", "critical"))
    fresh = restarted(agent)  # a new process: only what's in Postgres
    await fresh.memory.load()

    [clear] = await _decide_and_act(fresh, _stopped(fresh, "pay", "critical"))

    assert clear.status == "executed"
    [fired] = _of(published, FIRED)
    assert [(r.change, r.alert_key) for r in await _history()] == [
        (AlertChange.CLEARED, _key(fired.data)), (AlertChange.FIRED, _key(fired.data)),
    ]


async def test_high_becoming_critical_is_two_alerts_of_one_outage(store, agent, published, receivers):  # noqa: F811
    await _raise(agent, _entry("pay", "high"))
    await _raise(agent, _entry("pay", "critical"))  # the same burn, now critical

    rows = await _history()
    assert sorted((r.severity, r.alert_key) for r in rows) == sorted(
        (e.data["severity"], _key(e.data)) for e in _of(published, FIRED)
    )
    assert len({r.alert_key for r in rows}) == 2
    assert {r.details["dedup_key"] for r in rows} == {outage_key(get_tenant_id(), SERVICE)}


async def test_removing_an_slo_writes_its_cleared_rows_with_the_reason(store, agent, published, receivers):  # noqa: F811
    await _raise(agent, _entry("pay", "critical"), _entry("pay", "high"))
    [removed] = cleared_burn_alerts(open_burn_alerts(agent.memory), set(), {}, {}, now=datetime.now(timezone.utc))

    await _decide_and_act(agent, removed)

    cleared = [r for r in await _history() if r.change == AlertChange.CLEARED]
    assert sorted(r.severity for r in cleared) == ["critical", "high"]
    assert {r.details["reason"] for r in cleared} == {"slo_removed"}
    fired = {r.alert_key for r in await _history() if r.change == AlertChange.FIRED}
    assert {r.alert_key for r in cleared} == fired


async def test_record_only_writes_no_history(store, agent, published, receivers):  # noqa: F811
    agent.config = AgentConfig(policy="record-only")

    await _fire(agent, _budget())
    opened = recorded_open_burns(agent.memory)
    assert "pay" in opened  # it recorded the alert
    await _decide_and_act(agent, _stopped(agent, "pay", "critical", opened=opened))

    assert await storage.list_alert_history() == []
    assert _of(published, FIRED) == _of(published, CLEARED) == []


# --- a write that fails ------------------------------------------------------------------------------------------


async def _fire_and_clear(agent: SloAgent) -> list[tuple[str, str, str]]:  # noqa: F811
    """One tenant's alert fired and cleared, with a Slack channel on: its audit rows."""
    await _slack()
    await _fire(agent, _budget())
    await _decide_and_act(agent, _stopped(agent, "pay", "critical"))
    return await _alert_rows()


async def test_a_history_write_that_fails_changes_nothing_else(
    store, agent, published, receivers, monkeypatch, caplog,  # noqa: F811
):
    def seen(tenant_id: str) -> tuple[list, list[str]]:
        """The tenant's events (but their outage key, which names the tenant) and the subjects channels got."""
        events = [(e.event_type, {k: v for k, v in e.data.items() if k != "dedup_key"})
                  for e in published if e.tenant_id == tenant_id]
        return events, [subject for _, subject in receivers.got]

    async def refuse(entry: AlertHistoryEntry) -> bool:
        raise RuntimeError("the database said something about hunter2")

    working = get_tenant_id()
    rows_working = await _fire_and_clear(agent)
    events_working, sent_working = seen(working)
    receivers.got.clear()
    assert len(await _history()) == 2

    failing = f"hist-{uuid.uuid4().hex[:10]}"
    set_tenant_id(failing)
    try:
        with monkeypatch.context() as patched, caplog.at_level(logging.WARNING, logger=HISTORY_LOGGER):
            patched.setattr(storage, "record_alert_change", refuse)
            rows_failing = await _fire_and_clear(_agent())
        events_failing, sent_failing = seen(failing)
        assert await _history() == []
    finally:
        set_tenant_id(working)

    assert rows_failing == rows_working
    assert events_failing == events_working and [t for t, _ in events_failing] == [FIRED, CLEARED]
    assert sent_failing == sent_working and sent_working
    warnings = [r for r in caplog.records if r.name == HISTORY_LOGGER]
    assert len(warnings) == 2
    for record in warnings:
        text = record.getMessage()
        assert "RuntimeError" in text and "hunter2" not in text and record.exc_info is None


async def test_two_tenants_outages_are_each_their_own_history(store, agent, published, receivers):  # noqa: F811
    first = get_tenant_id()
    await _raise(agent, _entry("pay", "critical"))
    second = f"hist-{uuid.uuid4().hex[:10]}"
    set_tenant_id(second)
    try:
        other = _agent()
        await _raise(other, _entry("pay", "critical"))
        await _decide_and_act(other, _stopped(other, "pay", "critical"))
        theirs = await _history()
    finally:
        set_tenant_id(first)
    mine = await _history()

    assert [r.change for r in mine] == [AlertChange.FIRED]
    assert [r.change for r in theirs] == [AlertChange.CLEARED, AlertChange.FIRED]
    assert {r.details["dedup_key"] for r in mine} == {outage_key(first, SERVICE)}
    assert {r.details["dedup_key"] for r in theirs} == {outage_key(second, SERVICE)}
