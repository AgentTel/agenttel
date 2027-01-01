"""What the SLO agent's burn alerts promise, end to end: from traffic in the store to the events, the open alerts
read back and the resolve message.

    a quiet route (10 requests a minute) ── 5 minutes failing ──▶ critical fires     key <tenant>:checkout
        then 1 bad request in 6 minutes ──▶ the 5-minute window empties, 5 minutes of quiet ──▶ it clears, once,
                                            on every store; then it never fires again on the same traffic
    one SLO going high ─▶ critical, a second SLO on the service ──▶ one outage key; the last clear ends it
    the agent restarts ──▶ the open alerts read back the same, with their fields, and clear as before
    the clear ──▶ the resolve reaches the bell and every channel that's on, once each
    the clear's runner ──▶ only inside the action gate

1 bad request in 6 minutes is too few to fire the critical row (2 in its 5 minutes), though 1 in 50 burns at 20x,
over its 14.4: a row that couldn't fire doesn't hold the alert open either. The route's first request is 70
minutes before the outage, so only the 1-hour row is held and can fire: the 6-hour and 3-day rows would keep the
burn on for hours after an outage this short.

The traffic is timed 3 hours back, and the SLO agent's and the SLO maths' clocks are pinned to it, moved a minute
per cycle (``Clock``). Receivers are stood in for: nothing leaves the process.
"""

from __future__ import annotations

import importlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ulid import ULID

import agenttel_server
from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo.agent import SloAgent, cleared_burn_alerts
from agenttel_server.agents.slo.handlers import (
    execute_burn_rate_alert,
    execute_burn_rate_alert_cleared,
    open_burn_alerts,
)
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.gate_scope import OutsideTheGateError, in_the_gate
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.burn_events import (
    burn_alert_clears,
    open_burn_alert_keys,
    outage_key,
    read_open_burn_alerts,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from tests.alert_text import figures_of
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic

SERVER_ROOT = Path(agenttel_server.__file__).parent
# Every module of the SLO agent and the SLO maths whose source reads datetime.now, and the others a cycle's
# reads reach: they all read the pinned clock.
EXTRA_CLOCKED = (
    "agenttel_server.models.slo",
    "agenttel_server.platform.telemetry_store.series",
    "agenttel_server.platform.telemetry_store.base",
)


def _clocked_modules() -> list[str]:
    names = []
    for folder in ("agents/slo", "platform/slo"):
        for path in sorted((SERVER_ROOT / folder).glob("*.py")):
            if re.search(r"\bdatetime\.now\(", path.read_text()):
                names.append("agenttel_server." + str(path.relative_to(SERVER_ROOT).with_suffix("")).replace("/", "."))
    return [*names, *EXTRA_CLOCKED]


class Clock:
    """The time the SLO agent and the SLO maths read: T0 is 3 hours back, on the minute; ``at(m)`` is m minutes
    after it, and ``to(m)`` moves the clock there."""

    def __init__(self) -> None:
        self.t0 = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)
        self.now = self.t0

    def at(self, minutes: float) -> datetime:
        return self.t0 + timedelta(minutes=minutes)

    def to(self, minutes: float) -> None:
        self.now = self.at(minutes)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    pinned = Clock()

    class PinnedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return pinned.now if tz is not None else pinned.now.replace(tzinfo=None)

    for name in _clocked_modules():
        module = importlib.import_module(name)
        if getattr(module, "datetime", None) is datetime:
            monkeypatch.setattr(module, "datetime", PinnedDatetime)
    return pinned


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def store(request, clock):
    """Each store, behind the proxy the SLO agent reads."""
    if request.param == "memory":
        chosen = MemoryTelemetryStore(now=lambda: clock.now)
    elif request.param == "postgres":
        chosen = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        chosen = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(chosen)
    yield chosen
    telemetry_store.set_backend(previous)


@pytest.fixture
def agent() -> SloAgent:
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


@pytest.fixture
def published(monkeypatch) -> list[AgentEvent]:
    events: list[AgentEvent] = []

    async def publish_event(event: AgentEvent) -> int:
        events.append(event)
        return 0

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    return events


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


class Receivers:
    """Every Slack, webhook and mail server, stood in for: what each channel was sent."""

    def __init__(self) -> None:
        self.got: list[tuple[str, str]] = []

    async def __call__(self, channel, recipient, subject, body, max_retries=3) -> DeliveryOutcome:
        self.got.append((channel.id, subject))
        return DeliveryOutcome(delivered=True)

    def copies(self, words: str) -> dict[str, int]:
        ids = [channel_id for channel_id, subject in self.got if words in subject]
        return {channel_id: ids.count(channel_id) for channel_id in sorted(set(ids))}


@pytest.fixture
def receivers(monkeypatch) -> Receivers:
    stand_in = Receivers()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", stand_in)
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))
    return stand_in


def _of(published: list[AgentEvent], event_type: EventType) -> list[AgentEvent]:
    return [e for e in published if e.event_type == event_type]


async def _alert_rows() -> list[str]:
    return [r.action_type for r in await audit_logger.list_entries(agent_id="slo-agent")
            if r.action_type in ("burn_rate_alert", "burn_rate_alert_cleared")]


# --- a quiet route, its outage, and the trickle after it ----------------------------------------------------

REQUESTS_A_MINUTE = 10
HISTORY_MINUTES = 70  # the route's first request, before T0: only the 1-hour row is held
OUTAGE_MINUTES = 5  # every request fails in the 5 minutes up to T0
BAD_EVERY = 6  # after T0, one request in each 6 minutes fails


async def _minute(store, clock: Clock, minute: int, *, errors: float) -> None:
    await write_traffic(store, SERVICE, OPERATION, requests=REQUESTS_A_MINUTE, errors=errors,
                        at=clock.at(minute) + timedelta(seconds=30))


async def _quiet_route_with_an_outage(store, clock: Clock) -> SloDefinition:
    await seed_operation(history=False)
    for minute in range(-HISTORY_MINUTES, 0):
        await _minute(store, clock, minute, errors=REQUESTS_A_MINUTE if minute >= -OUTAGE_MINUTES else 0)
    return await save_slo(SloType.AVAILABILITY, 0.999)


async def _cycle(agent: SloAgent, clock: Clock, minutes: float) -> list[AgentAction]:
    clock.to(minutes)
    agent._last_fingerprint_by_tenant.clear()
    done = await agent.run_cycle()
    await notification_service.stop_background_sends(grace_seconds=5)
    return done


async def _trickle_until(agent: SloAgent, store, clock: Clock, start: int, end: int) -> dict[int, list[str]]:
    """Minute by minute from ``start`` to ``end``: the minute's traffic (1 bad request in each 6 minutes), then a
    cycle at its end. What each cycle did with burn alerts, by its minute."""
    did: dict[int, list[str]] = {}
    for minute in range(start, end):
        await _minute(store, clock, minute, errors=1 if minute % BAD_EVERY == BAD_EVERY - 1 else 0)
        actions = await _cycle(agent, clock, minute + 1)
        alerts = [a.action_type for a in actions if a.action_type.startswith("burn_rate_alert")]
        if alerts:
            did[minute + 1] = alerts
    return did


@pytest.mark.timeout(120)  # about 30 agent cycles over a real store: 10 s on a laptop, more on CI
async def test_a_quiet_route_clears_once_its_burn_stops_and_never_fires_again_on_the_same_traffic(
    store, clock, agent, published, receivers,
):
    slo = await _quiet_route_with_an_outage(store, clock)
    tenant = get_tenant_id()

    [fired_action] = [a for a in await _cycle(agent, clock, 0) if a.action_type == "burn_rate_alert"]
    assert (fired_action.status, fired_action.params["severity"]) == ("executed", "critical")
    [fired] = _of(published, EventType.SLO_BURN_ALERT_FIRED)
    assert (fired.data["slo_id"], fired.data["severity"], fired.data["dedup_key"]) == (slo.id, "critical", f"{tenant}:{SERVICE}")
    assert [(a["slo_id"], a["severity"]) for a in await read_open_burn_alerts(tenant) or []] == [(slo.id, "critical")]

    # The 5-minute window empties of the outage at T0+5m; 5 minutes of measured quiet after that, it clears.
    did = await _trickle_until(agent, store, clock, 0, 14)

    assert list(did.values()) == [["burn_rate_alert_cleared"]], f"what each minute's cycle did: {did}"
    [cleared_at] = did
    assert 10 <= cleared_at <= 12, did
    [cleared] = _of(published, EventType.SLO_BURN_CLEARED)
    assert cleared.data["dedup_key"] == fired.data["dedup_key"]
    assert (cleared.data["fired_at"], cleared.data["reason"], cleared.data["ends_outage"]) == (
        fired.data["fired_at"], "stopped_firing", True,
    )
    assert await read_open_burn_alerts(tenant) == []
    assert [(c["slo_id"], c["severity"], c["fired_at"]) for c in await burn_alert_clears(tenant) or []] == [
        (slo.id, "critical", fired.data["fired_at"]),
    ]
    resolves = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    assert [(n.channel_type, n.severity) for n in resolves] == [("in_app", "info")]

    # The same trickle for another 12 minutes, two of its bad requests: no row can fire on it, so nothing more.
    assert await _trickle_until(agent, store, clock, 14, 26) == {}
    assert len(_of(published, EventType.SLO_BURN_ALERT_FIRED)) == 1
    assert len(_of(published, EventType.SLO_BURN_CLEARED)) == 1
    assert await _alert_rows() == ["burn_rate_alert_cleared", "burn_rate_alert"]


@pytest.mark.timeout(120)  # as above
async def test_after_its_clear_only_a_burn_that_comes_back_fires_again_as_a_new_alert_of_the_same_outage(
    store, clock, agent, published, receivers,
):
    await _quiet_route_with_an_outage(store, clock)
    await _cycle(agent, clock, 0)
    await _trickle_until(agent, store, clock, 0, 14)
    [first] = _of(published, EventType.SLO_BURN_ALERT_FIRED)

    for minute in range(14, 19):  # a second outage
        await _minute(store, clock, minute, errors=REQUESTS_A_MINUTE)
    await _cycle(agent, clock, 19)

    [_, again] = _of(published, EventType.SLO_BURN_ALERT_FIRED)
    assert again.data["dedup_key"] == first.data["dedup_key"]
    assert again.data["fired_at"] == clock.at(19).isoformat() != first.data["fired_at"]


# --- one outage, one key ---------------------------------------------------------------------------------------


def _entry(slo_id: str, severity: str, operation: str) -> dict:
    hours, minutes = {"critical": (1, 5), "high": (6, 30)}[severity]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": SERVICE, "operation": operation, "slo_type": "availability",
        "severity": severity, "burn_rate": 20.0, "budget_remaining": 0.5,
        "alert_window": {"long_window_hours": hours, "short_window_minutes": minutes,
                         "long_avg_burn_rate": 21.0, "short_avg_burn_rate": 22.0},
    }


async def _raise(agent: SloAgent, *entries: dict) -> AgentAction:
    action = AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert", description="burning",
        params={**entries[0], "slos": list(entries)}, tenant_id=get_tenant_id(),
    )
    with in_the_gate("slo-agent"):
        return await execute_burn_rate_alert(agent.id, agent.memory, action)


def _stopped(agent: SloAgent, slo_id: str, *severities: str) -> dict:
    """What observe() hands decide once these severities of ``slo_id`` have stopped burning, past their wait."""
    opened = open_burn_alerts(agent.memory)[slo_id]
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": opened[severities[0]]["service"],
        "operation": opened[severities[0]]["operation"],
        "slo_type": "availability", "budget_remaining": 0.4, "reason": "stopped_firing",
        "severities": [{"severity": s, "fired_at": opened[s]["fired_at"]} for s in severities],
    }


async def _decide_and_act(agent: SloAgent, *entries: dict) -> list[AgentAction]:
    return await agent.act_on_decided(await agent._decide_cleared_burn_alerts(list(entries)))


async def _clear(agent: SloAgent, slo_id: str, *severities: str) -> list[AgentAction]:
    return await _decide_and_act(agent, _stopped(agent, slo_id, *severities))


async def test_high_becoming_critical_and_a_second_slo_on_the_service_are_one_outage_ended_by_its_last_clear(
    agent, published, receivers,
):
    tenant = get_tenant_id()
    key = outage_key(tenant, SERVICE)

    await _raise(agent, _entry("pay", "high", "POST /pay"))
    await _raise(agent, _entry("pay", "critical", "POST /pay"))  # the same burn, now critical
    await _raise(agent, _entry("cart", "high", "GET /cart"))  # another SLO on checkout

    fired = _of(published, EventType.SLO_BURN_ALERT_FIRED)
    assert [(e.data["slo_id"], e.data["severity"], e.data["dedup_key"], e.correlation_id) for e in fired] == [
        ("pay", "high", key, key), ("pay", "critical", key, key), ("cart", "high", key, key),
    ]
    assert await open_burn_alert_keys(tenant) == {key}
    assert sorted((a["slo_id"], a["severity"]) for a in await read_open_burn_alerts(tenant) or []) == [
        ("cart", "high"), ("pay", "critical"), ("pay", "high"),
    ]

    await _clear(agent, "pay", "critical", "high")
    assert [(e.data["severity"], e.data["dedup_key"], e.data["ends_outage"]) for e in _of(published, EventType.SLO_BURN_CLEARED)] == [
        ("critical", key, False), ("high", key, False),
    ]
    assert await open_burn_alert_keys(tenant) == {key}  # GET /cart still burns

    await _clear(agent, "cart", "high")
    last = _of(published, EventType.SLO_BURN_CLEARED)[-1]
    assert (last.data["slo_id"], last.data["dedup_key"], last.data["ends_outage"]) == ("cart", key, True)
    assert await open_burn_alert_keys(tenant) == set()


async def test_a_clear_ending_several_alerts_ends_the_outage_on_its_last_event_only(agent, published, receivers):
    await _raise(agent, _entry("pay", "critical", "POST /pay"), _entry("cart", "high", "GET /cart"))

    await _decide_and_act(agent, _stopped(agent, "pay", "critical"), _stopped(agent, "cart", "high"))

    assert [(e.data["slo_id"], e.data["ends_outage"]) for e in _of(published, EventType.SLO_BURN_CLEARED)] == [
        ("pay", False), ("cart", True),
    ]


async def test_when_the_open_alerts_cant_be_read_no_clear_ends_the_outage(agent, published, receivers, monkeypatch):
    await _raise(agent, _entry("pay", "critical", "POST /pay"))
    stopped = _stopped(agent, "pay", "critical")
    real_get = agent.memory.get

    def unreadable(key, *args, **kwargs):
        if key == "open_burn_alerts":
            raise RuntimeError("down")
        return real_get(key, *args, **kwargs)

    monkeypatch.setattr(agent.memory, "get", unreadable)
    await _decide_and_act(agent, stopped)

    [cleared] = _of(published, EventType.SLO_BURN_CLEARED)
    assert cleared.data["ends_outage"] is False


async def test_outages_on_two_services_have_two_keys(agent, published, receivers):
    tenant = get_tenant_id()
    await _raise(agent, _entry("pay", "critical", "POST /pay"))
    await _raise(agent, {**_entry("find", "critical", "GET /find"), "service": "search"})

    assert {e.data["dedup_key"] for e in _of(published, EventType.SLO_BURN_ALERT_FIRED)} == {
        f"{tenant}:checkout", f"{tenant}:search",
    }


async def test_each_services_outage_is_ended_by_its_own_last_clear_whatever_another_service_has_open(
    agent, published, receivers,
):
    tenant = get_tenant_id()
    checkout, search = outage_key(tenant, SERVICE), outage_key(tenant, "search")
    await _raise(agent, _entry("pay", "critical", "POST /pay"), _entry("cart", "high", "GET /cart"))
    await _raise(agent, {**_entry("find", "critical", "GET /find"), "service": "search"})

    def last_cleared() -> tuple[str, str, bool]:
        event = _of(published, EventType.SLO_BURN_CLEARED)[-1]
        return event.data["slo_id"], event.data["dedup_key"], event.data["ends_outage"]

    await _clear(agent, "pay", "critical")  # GET /cart still burns on checkout, though search has an alert too
    assert last_cleared() == ("pay", checkout, False)
    await _clear(agent, "find", "critical")  # search's last, while checkout's outage goes on
    assert last_cleared() == ("find", search, True)
    assert await open_burn_alert_keys(tenant) == {checkout}
    await _clear(agent, "cart", "high")  # checkout's last, with nothing open on search
    assert last_cleared() == ("cart", checkout, True)
    assert await open_burn_alert_keys(tenant) == set()


# --- the open alerts, read back after a restart -----------------------------------------------------------------


async def test_the_open_alerts_read_back_the_same_after_a_restart_and_clear_as_before(agent, published, receivers):
    tenant = get_tenant_id()
    raised = await _raise(agent, _entry("pay", "critical", "POST /pay"))
    before = await read_open_burn_alerts(tenant)

    fresh = restarted(agent)  # a new process: only what's in Postgres
    await fresh.memory.load()

    assert open_burn_alerts(fresh.memory) == open_burn_alerts(agent.memory)
    assert await read_open_burn_alerts(tenant) == before == [{
        "dedup_key": f"{tenant}:{SERVICE}", "slo_id": "pay", "slo_name": "pay", "service": SERVICE,
        "operation": "POST /pay", "slo_type": "availability", "severity": "critical",
        "fired_at": raised.executed_at.isoformat(), "link": "/slos/pay",
        "quiet_seconds": None,
    }]

    stopped = _stopped(fresh, "pay", "critical")
    [clear] = await _decide_and_act(fresh, stopped)
    assert clear.status == "executed"
    [cleared] = _of(published, EventType.SLO_BURN_CLEARED)
    assert cleared.data["fired_at"] == raised.executed_at.isoformat()
    assert await read_open_burn_alerts(tenant) == []
    assert [(c["slo_id"], c["fired_at"]) for c in await burn_alert_clears(tenant) or []] == [("pay", cleared.data["fired_at"])]

    # Restarted once more, and handed the same clear: it ran, so it isn't run or sent again.
    again = restarted(fresh)
    await again.memory.load()
    assert open_burn_alerts(again.memory) == {}
    assert await _decide_and_act(again, stopped) == []
    assert await again.act_on_decided(await again._decide_resolve_resends()) == []
    assert len(_of(published, EventType.SLO_BURN_CLEARED)) == 1
    assert await _alert_rows() == ["burn_rate_alert_cleared", "burn_rate_alert"]


async def test_a_resolve_names_the_target_its_alert_named_also_once_its_slo_is_removed(agent, published, receivers):
    await _raise(agent, {**_entry("pay", "critical", "POST /pay"), "statement_short": "99.9%"})

    # No SLO is live any more: observe() finds the alert cleared, removed.
    [removed] = cleared_burn_alerts(open_burn_alerts(agent.memory), set(), {}, {}, now=datetime.now(timezone.utc))
    await _decide_and_act(agent, removed)

    [resolve] = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    assert (resolve.subject, figures_of(resolve.body)) == (
        "POST /pay on checkout has stopped burning its availability budget (99.9%)",
        "POST /pay availability (99.9%) was removed, so its critical burn-rate alert cleared.",
    )


# --- the resolve reaches every channel that's on --------------------------------------------------------------


async def _channel(channel_type: str, config: dict, *, enabled: bool = True) -> str:
    channel_id = f"{channel_type}-{'on' if enabled else 'off'}-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type=channel_type, config=config, enabled=enabled))
    return channel_id


async def test_the_resolve_reaches_the_bell_and_every_channel_thats_on_once(agent, published, receivers):
    slack = await _channel("slack", {"webhook_url": "https://hooks.slack.com/services/T0/B0/x"})
    webhook = await _channel("webhook", {"url": "https://hooks.example.com/burn"})
    await _channel("email", {"smtp_host": "mail.example.com", "to": "ops@example.com"}, enabled=False)
    await _raise(agent, _entry("pay", "critical", "POST /pay"))
    await notification_service.stop_background_sends(grace_seconds=5)

    await _clear(agent, "pay", "critical")
    await notification_service.stop_background_sends(grace_seconds=5)
    for _ in range(2):  # later cycles owe nobody anything
        assert await agent.act_on_decided(await agent._decide_resolve_resends()) == []
        await notification_service.stop_background_sends(grace_seconds=5)

    assert receivers.copies("stopped burning") == {slack: 1, webhook: 1}
    bell = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject and n.channel_type == "in_app"]
    assert len(bell) == 1


# --- the clear runs only through the action gate ----------------------------------------------------------------


async def test_the_clears_runner_refuses_outside_the_gate(agent):
    action = AgentAction(id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert_cleared", description="cleared",
                         params={"slo_id": "pay", "service": SERVICE, "slos": []}, tenant_id=get_tenant_id())
    with pytest.raises(OutsideTheGateError):
        await execute_burn_rate_alert_cleared(agent.id, agent.memory, action)
