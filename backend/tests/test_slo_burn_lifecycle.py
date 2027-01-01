"""The SLO agent's burn events, as it runs: fired when a burn-rate alert goes out, cleared when it stops.

    burn_rate_alert executes ──▶ open_burn_alerts in the agent's memory (the first fired_at kept), then
                                 SLO_BURN_ALERT_FIRED for each SLO it names, correlation_id its dedup_key
    no row of the SLO fires ───▶ measured quiet runs count quiet_seconds; once they reach its severity's short window
                                 burn_rate_alert_cleared (one per service a run) ──▶ SLO_BURN_CLEARED per
                                 severity, open_burn_alerts emptied, the resolve message to the bell and, for a
                                 critical or high alert, every channel that's on (resolve_delivery tests)
    a clear that left its alert listed ──▶ firing again opens a new alert; with no fire, decided again later
    the SLO is removed ────────▶ the same, reason "slo_removed"
    a row still fires ─────────▶ nothing, and the wait starts again
    no data, not measured ─────▶ nothing: no time counted toward the wait, and none it counted lost
    an open severity's row with no requests in its short or long window ──▶ nothing, until it's measured under
    record-only ──▶ the same, recorded only, from its own copy of the open alerts
"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from ulid import ULID

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.handlers import (
    RECORDED_OPEN_BURN_ALERTS,
    _forget_open_burns,
    open_burn_alerts,
)
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert as _execute_burn_rate_alert
from agenttel_server.agents.slo.handlers import (
    execute_burn_rate_alert_cleared as _execute_burn_rate_alert_cleared,
)
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import BurnWindow, SloBudget, SloType
from agenttel_server.platform.context import dry_run, get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.burn_events import (
    BURN_AGENT,
    LAST_QUIET_AT,
    OPEN_BURN_ALERTS,
    QUIET_SECONDS,
    burn_cleared_stamp,
    open_burn_alert_keys,
    read_open_burn_alerts,
)
from agenttel_server.platform.slo.measure import ALERT_WINDOWS, SloStatus, clear_wait
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from tests.alert_text import figures_of
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic


async def execute_burn_rate_alert(agent_id, memory, action):
    """The runner, through the gate as the agent's act() calls it."""
    with in_the_gate("slo-agent"):
        return await _execute_burn_rate_alert(agent_id, memory, action)


async def execute_burn_rate_alert_cleared(agent_id, memory, action):
    with in_the_gate("slo-agent"):
        return await _execute_burn_rate_alert_cleared(agent_id, memory, action)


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


def _entry(slo_id: str, severity: str = "critical", **overrides: object) -> dict:
    hours, minutes = {"critical": (1, 5), "high": (6, 30)}[severity]
    return {
        "slo_id": slo_id, "slo_name": f"name-{slo_id}", "service": "checkout", "operation": f"POST /{slo_id}",
        "slo_type": "availability", "severity": severity, "burn_rate": 20.0, "budget_remaining": 0.5,
        "projected_exhaustion_hours": 12.0,
        "alert_window": {"long_window_hours": hours, "short_window_minutes": minutes,
                         "long_avg_burn_rate": 21.0, "short_avg_burn_rate": 22.0},
        **overrides,
    }


def _alert(*entries: dict) -> AgentAction:
    return AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert", description="burning",
        params={**entries[0], "slos": list(entries)}, tenant_id=get_tenant_id(),
    )


def _fired(events: list[AgentEvent]) -> list[AgentEvent]:
    return [e for e in events if e.event_type == EventType.SLO_BURN_ALERT_FIRED]


def _storage_refuses(monkeypatch, *keys: str) -> set[str]:
    """Storage refuses to save agent memory that names one of ``keys``, as a database that's down would; empty the
    set returned to let saves through again. AgentMemory changes its copy before it saves, so the agent goes on
    with what it wrote, and storage keeps what it had."""
    down = set(keys)
    save = storage.save_agent_memory

    async def refusing(tenant_id, agent_id, items):
        if down & set(items):
            raise RuntimeError("down")
        await save(tenant_id, agent_id, items)

    monkeypatch.setattr(storage, "save_agent_memory", refusing)
    return down


async def _stored_open(tenant_id: str | None = None) -> object:
    """The open alerts as storage holds them."""
    tenant = tenant_id or get_tenant_id()
    return (await storage.load_agent_memory_prefix(BURN_AGENT, tenant, OPEN_BURN_ALERTS)).get(OPEN_BURN_ALERTS)


async def test_one_fired_event_per_slo_it_names(agent, published):
    action = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a"), _entry("b", "high")))

    tenant = get_tenant_id()
    fired = _fired(published)
    assert [(e.source_agent, e.tenant_id, e.correlation_id) for e in fired] == [
        ("slo-agent", tenant, f"{tenant}:checkout"), ("slo-agent", tenant, f"{tenant}:checkout"),
    ]
    assert fired[1].data == {
        "slo_id": "b", "slo_name": "name-b", "service": "checkout", "operation": "POST /b", "slo_type": "availability",
        "severity": "high", "long_window_hours": 6.0, "short_window_minutes": 30.0, "long_burn_rate": 21.0,
        "short_burn_rate": 22.0, "burn_rate": 20.0, "budget_remaining": 0.5, "projected_exhaustion_hours": 12.0,
        "fired_at": action.executed_at.isoformat(), "link": "/slos/b", "dedup_key": f"{tenant}:checkout",
    }


async def test_the_open_set_keeps_the_first_fired_at(agent, published):
    first = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    second = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a"), _entry("b", "high")))

    opened = agent.memory.get(OPEN_BURN_ALERTS)
    assert opened["a"]["critical"]["fired_at"] == first.executed_at.isoformat()
    assert set(opened) == {"a", "b"} and set(opened["b"]) == {"high"}
    # One event per alert opened: firing again while open publishes nothing more
    assert [(e.data["slo_id"], e.data["fired_at"]) for e in _fired(published)] == [
        ("a", first.executed_at.isoformat()), ("b", second.executed_at.isoformat()),
    ]
    # Its row carries each SLO's first fired_at, so a timeline can match the repeat with the alert it repeats
    rows = await audit_logger.list_entries(agent_id=agent.id)
    [repeat] = [row for row in rows if row.input_data.get("slos") and len(row.input_data["slos"]) == 2]
    assert [(e["slo_id"], e["fired_at"]) for e in repeat.input_data["slos"]] == [
        ("a", first.executed_at.isoformat()), ("b", second.executed_at.isoformat()),
    ]
    assert repeat.input_data["fired_at"] == first.executed_at.isoformat()


async def test_an_event_that_cant_go_out_leaves_the_alert_done(agent, monkeypatch):
    async def down(event):
        raise RuntimeError("down")

    monkeypatch.setattr(coordinator, "publish_event", down)

    action = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a"), _entry("b")))

    assert action.status == "executed"
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {"a", "b"}  # each event's failure stops only itself
    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows] == [("burn_rate_alert", "executed")]


async def test_the_event_and_open_set_dont_wait_for_a_notice_that_fails(agent, published, monkeypatch):
    from agenttel_server.platform.notifications import notification_service

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(notification_service, "send_alert", down)

    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))

    assert len(_fired(published)) == 1
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {"a"}


async def test_a_run_decided_alert_publishes_and_opens(agent, published):
    """Through decide and act, as a cycle does it."""
    budget = {
        "slo_id": "a", "slo_name": "name-a", "service": "checkout", "operation": "POST /a", "slo_type": "latency",
        "burn_rate": 20.0, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }

    await agent.act_on_decided(await agent._decide_burn_rate_alerts([budget]))

    [event] = _fired(published)
    assert (event.data["slo_type"], event.data["long_burn_rate"]) == ("latency", 20.0)
    assert set(agent.memory.get(OPEN_BURN_ALERTS)["a"]) == {"critical"}


def _burning_budget(slo_id: str = "a") -> dict:
    return {
        "slo_id": slo_id, "slo_name": f"name-{slo_id}", "service": "checkout", "operation": f"POST /{slo_id}",
        "slo_type": "availability", "burn_rate": 20.0, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "critical", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }


async def test_an_alert_held_back_publishes_nothing(agent, published):
    """The same page within its long window is held back (_alert_held_back): no second fired event."""
    for _ in range(2):
        await agent.act_on_decided(await agent._decide_burn_rate_alerts([_burning_budget()]))

    assert len(_fired(published)) == 1


# --- clearing ----------------------------------------------------------------------------------------


def _cleared(events: list[AgentEvent]) -> list[AgentEvent]:
    return [e for e in events if e.event_type == EventType.SLO_BURN_CLEARED]


async def _burning(store) -> None:
    """2% errors all hour against 0.1% allowed: a 20x burn, a critical page."""
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))


async def _fired_once(agent: SloAgent, store):
    """An availability SLO on checkout whose critical alert fired, through a cycle."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(store)
    await _cycle(agent)
    assert set(agent.memory.get(OPEN_BURN_ALERTS) or {}) == {slo.id}
    return slo


def _measured_as(monkeypatch, statuses) -> None:
    """This run's measure_slos: ``statuses(slos)``, or the error it raises."""

    async def measure(tenant_id, slos, now=None):
        if isinstance(statuses, Exception):
            raise statuses
        return statuses(slos)

    monkeypatch.setattr(slo_agent_module, "measure_slos", measure)


def _rows(rate: float | None = 0.5, **by_severity: tuple[float | None, float | None]) -> list[BurnWindow]:
    """budget.burn_windows: every row of the table burning ``rate`` in both windows, or (long, short) for a
    severity named (None: no requests in that window)."""
    return [
        BurnWindow(
            severity=w.severity, long_window_hours=w.long.total_seconds() / 3600,
            short_window_minutes=w.short.total_seconds() / 60, threshold=w.threshold, budget_consumed_pct=0.0,
            long_burn_rate=by_severity.get(w.severity, (rate, rate))[0],
            short_burn_rate=by_severity.get(w.severity, (rate, rate))[1], firing=False,
        )
        for w in ALERT_WINDOWS
    ]


def _status(slo_id: str, left: float = 0.4, alerts: list[dict] | None = None, has_data: bool = True,
            rows: list[BurnWindow] | None = None, covered_from: datetime | None = None) -> SloStatus:
    """Measured this run: every row under its threshold unless ``rows`` says otherwise, none firing."""
    budget = SloBudget(
        slo_id=slo_id, budget_remaining=left, burn_rate=0.5, has_data=has_data,
        burn_windows=(rows if rows is not None else _rows()) if has_data else None, covered_from=covered_from,
    )
    return SloStatus(budget=budget, alerts=alerts or [])


def _stopped(left: float = 0.4, alerts: list[dict] | None = None, has_data: bool = True,
             rows: list[BurnWindow] | None = None, covered_from: datetime | None = None):
    return lambda slos: {
        slo.id: _status(slo.id, left, alerts, has_data, rows, covered_from) for slo in slos
    }


async def _cycle(agent: SloAgent) -> list[AgentAction]:
    agent._last_fingerprint_by_tenant.clear()
    return await agent.run_cycle()


@pytest.fixture
def clearing(monkeypatch) -> list[tuple[dict, list[dict]]]:
    """Each run's open alerts and what observe() found to clear of them (cleared_burn_alerts): a run that clears
    nothing got that far and decided so, rather than stopping before it."""
    found: list[tuple[dict, list[dict]]] = []
    real = slo_agent_module.cleared_burn_alerts

    def spy(opened, *args, **kwargs):
        result = real(opened, *args, **kwargs)
        found.append((dict(opened), result))
        return result

    monkeypatch.setattr(slo_agent_module, "cleared_burn_alerts", spy)
    return found


def _decided_nothing(agent: SloAgent, clearing: list[tuple[dict, list[dict]]]) -> None:
    """The last run went through, read an open alert, and found nothing to clear."""
    assert agent.consecutive_failures == 0
    opened, found = clearing[-1]
    assert opened and found == []


def _clears(actions: list[AgentAction]) -> list[AgentAction]:
    return [a for a in actions if a.action_type == "burn_rate_alert_cleared"]


def _long_ago() -> str:
    """Longer ago than any severity's wait (clear_wait: 2 h at most)."""
    return (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()


# Measured quiet time enough for any severity's wait, in seconds
WAITED = timedelta(hours=3).total_seconds()


async def _wait_out(agent: SloAgent, slo_id: str, *severities: str, key: str = OPEN_BURN_ALERTS) -> None:
    """Each open alert's wait has passed: its measured quiet time counted a second past its severity's wait, in
    storage too. Its last quiet run stays as it was."""
    alerts = copy.deepcopy(agent.memory.get(key))
    for severity in severities:
        alerts[slo_id][severity][QUIET_SECONDS] = clear_wait(severity).total_seconds() + 1
    await agent.memory.set(key, alerts)


def _wait_of(entry: dict) -> tuple[object, object]:
    """An open alert's wait as kept: (quiet_seconds, last_quiet_at)."""
    return entry.get(QUIET_SECONDS), entry.get(LAST_QUIET_AT)


def _wait(agent: SloAgent, slo_id: str, severity: str = "critical", key: str = OPEN_BURN_ALERTS) -> tuple[object, object]:
    return _wait_of(agent.memory.get(key)[slo_id][severity])


def _recent(value: object) -> bool:
    return datetime.now(timezone.utc) - datetime.fromisoformat(str(value)) < timedelta(minutes=1)


def _started(wait: tuple[object, object]) -> bool:
    """A wait the last run started: nothing counted yet, and that run, just now, the last quiet one."""
    counted, last = wait
    return counted == 0.0 and _recent(last)


async def test_a_burn_that_stops_clears_once(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    [fired] = _fired(published)
    # The budget covers 5 of the SLO's 30 days: observe() hands that span to the clear, for its words
    _measured_as(monkeypatch, _stopped(covered_from=datetime.now(timezone.utc) - timedelta(days=5)))

    assert _clears(await _cycle(agent)) == []  # the first quiet run starts the wait
    assert _started(_wait(agent, slo.id))
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))
    again = _clears(await _cycle(agent))

    assert clear.status == "executed" and again == []
    [event] = _cleared(published)
    tenant = get_tenant_id()
    assert event.correlation_id == fired.correlation_id == f"{tenant}:{SERVICE}"
    assert event.data == {
        "slo_id": slo.id, "slo_name": slo.name, "service": SERVICE, "operation": OPERATION, "slo_type": "availability",
        "severity": "critical", "reason": "stopped_firing", "budget_remaining": 0.4, "fired_at": fired.data["fired_at"],
        "cleared_at": clear.executed_at.isoformat(), "link": f"/slos/{slo.id}", "dedup_key": fired.correlation_id,
        "ends_outage": True,
    }
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}
    rows = await audit_logger.list_entries(agent_id=agent.id)
    [row] = [r for r in rows if r.action_type == "burn_rate_alert_cleared"]
    assert row.description == "POST /pay availability (99.9%) has stopped burning, with 40.0% of its budget left (measured over 5 of 30 days)."
    [notice] = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    assert (notice.subject, notice.channel_type, notice.event_type, notice.severity, notice.link) == (
        "POST /pay on checkout has stopped burning its availability budget (99.9%)", "in_app", "slo_alert", "info", f"/slos/{slo.id}",
    )
    assert figures_of(notice.body) == "Its critical burn-rate alert cleared, with 40.0% of its budget left (measured over 5 of 30 days)."


async def test_the_resolve_message_goes_to_the_bell_and_every_channel_as_its_alert_did(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    await storage.save_channel(NotificationChannel(id=str(ULID()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/x"}))

    async def dispatch(ends_at, channel, recipient, subject, body) -> DeliveryOutcome:
        return DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service, "_dispatch_until", dispatch)
    slo = await _fired_once(agent, memory_telemetry_store)
    await _wait_out(agent, slo.id, "critical")
    _measured_as(monkeypatch, _stopped())

    await _cycle(agent)
    await notification_service.stop_background_sends(grace_seconds=5)

    notices = [n for n in await storage.list_notifications(limit=None) if "has stopped burning its availability budget" in n.subject]
    assert sorted((n.channel_type, n.status, n.severity) for n in notices) == [("in_app", "sent", "info"), ("slack", "sent", "info")]


async def test_nothing_clears_while_another_row_fires(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch, clearing):
    """The critical row stopped, the high row fires: the burn is still on."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    await _wait_out(agent, slo.id, "critical")
    high = {"severity": "high", "threshold": 6.0, "long_window_hours": 6, "short_window_minutes": 30,
            "long_burn_rate": 7.0, "short_burn_rate": 7.0}
    _measured_as(monkeypatch, _stopped(alerts=[high]))

    assert _clears(await _cycle(agent)) == []
    _decided_nothing(agent, clearing)
    assert _cleared(published) == []
    assert _wait(agent, slo.id) == (None, None)  # the burn is on: the wait starts again on the next quiet run


@pytest.mark.parametrize("measured", [
    _stopped(has_data=False), lambda slos: {}, TelemetryStoreUnavailableError("down"),
], ids=["no data", "not measured", "store unavailable"])
async def test_nothing_clears_without_a_measure(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch, measured, clearing):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)  # a measured quiet run: the last one
    await _wait_out(agent, slo.id, "critical")
    counted, _ = _wait(agent, slo.id)
    _measured_as(monkeypatch, measured)

    assert _clears(await _cycle(agent)) == []
    _decided_nothing(agent, clearing)
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {slo.id}
    # Neither counted nor started again: the time counted stays, and the next quiet run counts nothing before it
    assert _wait(agent, slo.id) == (counted, None)
    assert _wait_of((await _stored_open())[slo.id]["critical"]) == (counted, None)  # type: ignore[index]

    # Nothing ended or restarted the wait: the next measured quiet run clears
    _measured_as(monkeypatch, _stopped())
    [clear] = _clears(await _cycle(agent))
    assert clear.status == "executed"


async def test_a_burn_with_no_requests_in_its_short_window_clears_only_once_measured_under(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch, clearing,
):
    """The critical page went out, then the service stopped sending requests: its 5-minute window has none, so
    its row can't fire, but that's "No data", not a burn that stopped. The SLO's window still has requests. Once
    requests are back and the row reads under its threshold, the alert clears."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    _measured_as(monkeypatch, _stopped(rows=_rows(critical=(20.0, None))))

    assert _clears(await _cycle(agent)) == []
    _decided_nothing(agent, clearing)
    assert _cleared(published) == [] and set(agent.memory.get(OPEN_BURN_ALERTS)) == {slo.id}
    assert _wait(agent, slo.id) == (None, None)  # "No data" starts no wait

    _measured_as(monkeypatch, _stopped(rows=_rows(critical=(20.0, 0.5))))
    assert _clears(await _cycle(agent)) == []
    assert _started(_wait(agent, slo.id))
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    assert [(e.data["severity"], e.data["reason"]) for e in _cleared(published)] == [("critical", "stopped_firing")]
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}


async def test_a_removed_slo_clears_with_its_reason(client, heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200

    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    [event] = _cleared(published)
    assert (event.data["reason"], event.data["budget_remaining"]) == ("slo_removed", None)
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}
    [notice] = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    # Named with the target its alert named, though the SLO is gone
    assert (notice.subject, figures_of(notice.body)) == (
        "POST /pay on checkout has stopped burning its availability budget (99.9%)",
        "POST /pay availability (99.9%) was removed, so its critical burn-rate alert cleared.",
    )
    assert notice.link == f"/slos/{slo.id}"


def _open(slo_id: str, service: str = "checkout") -> dict:
    return {slo_id: {"critical": {"fired_at": "2030-01-01T00:00:00+00:00", "slo_name": slo_id, "service": service,
                                  "operation": "POST /pay", "slo_type": "availability"}}}


def _cleared_entry(slo_id: str, service: str = "checkout") -> dict:
    return {"slo_id": slo_id, "slo_name": slo_id, "service": service, "operation": "POST /pay", "slo_type": "availability",
            "budget_remaining": 0.4, "reason": "stopped_firing",
            "severities": [{"severity": "critical", "fired_at": "2030-01-01T00:00:00+00:00"}]}


async def test_one_clear_action_per_service(agent):
    actions = await agent._decide_cleared_burn_alerts([
        _cleared_entry("a"), _cleared_entry("b"), _cleared_entry("c", service="search"),
    ])
    assert [(a.params["service"], [e["slo_id"] for e in a.params["slos"]]) for a in actions] == [
        ("checkout", ["a", "b"]), ("search", ["c"]),
    ]


async def test_record_only_records_each_clear_once(agent, published):
    agent.config = AgentConfig(policy="record-only")
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))

    for _ in range(3):
        await agent.act_on_decided(await agent._decide_cleared_burn_alerts([_cleared_entry("a")]))

    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows] == [("burn_rate_alert_cleared", "skipped")]
    assert _cleared(published) == []
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {"a"}  # nothing happened


async def test_an_alert_that_fires_again_clears_again(agent, published):
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))
    await agent.act_on_decided(await agent._decide_cleared_burn_alerts([_cleared_entry("a")]))
    later = {**_cleared_entry("a"), "severities": [{"severity": "critical", "fired_at": "2030-01-02T00:00:00+00:00"}]}

    assert await agent._decide_cleared_burn_alerts([_cleared_entry("a")]) == []  # that one is cleared
    assert len(await agent._decide_cleared_burn_alerts([later])) == 1


async def test_one_tenants_run_never_clears_anothers_alert(
    heuristic_slo_agent, memory_telemetry_store, published, isolated_test_tenant, clearing,
):
    agent = heuristic_slo_agent
    theirs = _open("theirs")
    theirs["theirs"]["critical"][QUIET_SECONDS] = WAITED
    await agent.memory.set(OPEN_BURN_ALERTS, theirs)
    set_tenant_id(f"{isolated_test_tenant}-b")
    await seed_operation()  # tenant B has work and no SLOs: tenant A's SLO would read as removed here

    assert _clears(await _cycle(agent)) == []
    # B's run went through and got to clearing, with none of its own open (A's isn't B's)
    assert agent.consecutive_failures == 0
    assert clearing == [({}, [])]
    assert _cleared(published) == []
    set_tenant_id(isolated_test_tenant)
    assert agent.memory.get(OPEN_BURN_ALERTS) == theirs  # its wait untouched too


async def test_a_removed_slo_clears_while_the_store_is_down(client, heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200
    _measured_as(monkeypatch, TelemetryStoreUnavailableError("down"))

    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    assert [(e.data["slo_id"], e.data["reason"]) for e in _cleared(published)] == [(slo.id, "slo_removed")]


async def test_a_removed_slos_alert_clears_with_no_services_left(client, heuristic_slo_agent, published):
    """The tenant has no services at all: a removed SLO's alert still clears on the next run."""
    agent = heuristic_slo_agent
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await agent.memory.set(OPEN_BURN_ALERTS, _open(slo.id, service=SERVICE))
    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200

    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    assert [(e.data["slo_id"], e.data["reason"]) for e in _cleared(published)] == [(slo.id, "slo_removed")]
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}


async def test_a_live_slo_with_no_services_left_stays_open(heuristic_slo_agent, published):
    """Nothing was measured: "No data", so the alert stays as it was."""
    agent = heuristic_slo_agent
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    opened = _open(slo.id, service=SERVICE)
    opened[slo.id]["critical"][QUIET_SECONDS] = WAITED
    await agent.memory.set(OPEN_BURN_ALERTS, opened)

    assert _clears(await _cycle(agent)) == []

    assert agent.consecutive_failures == 0
    assert _cleared(published) == []
    assert agent.memory.get(OPEN_BURN_ALERTS) == opened


async def test_no_services_and_nothing_open_reads_no_slos(heuristic_slo_agent, monkeypatch):
    async def unreadable(*args, **kwargs):
        raise RuntimeError("not to be read")

    monkeypatch.setattr(storage, "list_slos", unreadable)

    assert await heuristic_slo_agent.observe() == {}


async def test_record_only_records_a_removed_slos_clear_with_no_services(client, heuristic_slo_agent, published):
    agent = heuristic_slo_agent
    agent.config = AgentConfig(policy="record-only")
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await agent.memory.set(RECORDED_OPEN_BURN_ALERTS, _open(slo.id, service=SERVICE))
    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200

    await _cycle(agent)
    await _cycle(agent)

    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows if r.action_type == "burn_rate_alert_cleared"] == [
        ("burn_rate_alert_cleared", "skipped"),
    ]
    assert _cleared(published) == []
    assert agent.memory.get(RECORDED_OPEN_BURN_ALERTS) == {}
    assert not agent.memory.get(OPEN_BURN_ALERTS)


@pytest.mark.parametrize(("severity", "channels"), [("high", ["in_app", "slack"]), ("medium", ["in_app"])])
async def test_the_resolve_message_goes_where_its_alert_went(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch, severity, channels,
):
    agent = heuristic_slo_agent
    await storage.save_channel(NotificationChannel(id=str(ULID()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/x"}))

    async def dispatch(ends_at, channel, recipient, subject, body) -> DeliveryOutcome:
        return DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service, "_dispatch_until", dispatch)
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    opened = _open(slo.id, service=SERVICE)
    await agent.memory.set(OPEN_BURN_ALERTS, {slo.id: {severity: {**opened[slo.id]["critical"], QUIET_SECONDS: WAITED}}})
    _measured_as(monkeypatch, _stopped())

    assert len(_clears(await _cycle(agent))) == 1
    await notification_service.stop_background_sends(grace_seconds=5)

    assert [e.data["severity"] for e in _cleared(published)] == [severity]
    notices = [n for n in await storage.list_notifications(limit=None) if "has stopped burning its availability budget" in n.subject]
    assert sorted((n.channel_type, n.severity) for n in notices) == [(channel, "info") for channel in channels]


async def test_forgetting_keeps_an_alert_that_fired_again_meanwhile(agent):
    """Only the alert the clear named goes: one whose fired_at changed since is a new one."""
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))

    await _forget_open_burns(agent.memory, [("a", "critical", "2029-12-31T00:00:00+00:00")])

    assert agent.memory.get(OPEN_BURN_ALERTS) == _open("a")


def _stopped_now(*slo_ids: str) -> dict:
    return {slo_id: _status(slo_id) for slo_id in slo_ids}


async def _clear_what_stopped(agent: SloAgent) -> list[AgentAction]:
    """decide and act on what observe() would find cleared, with "a" measured and burning no more, and quiet for
    longer than its wait."""
    waited = {
        slo_id: {severity: {**alert, QUIET_SECONDS: WAITED} for severity, alert in severities.items()}
        for slo_id, severities in open_burn_alerts(agent.memory).items()
    }
    now = datetime.now(timezone.utc)
    cleared = slo_agent_module.cleared_burn_alerts(waited, {"a"}, _stopped_now("a"), {}, now=now)
    return await agent.act_on_decided(await agent._decide_cleared_burn_alerts(cleared))


async def test_a_clear_that_couldnt_forget_its_alert_lets_the_next_fire_clear(agent, published, monkeypatch):
    """Storage refuses the open alerts as the clear runs, so after a restart the cleared alert is still listed.
    Firing again opens a new alert, with its own fired_at, and that one clears too."""
    first = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    await _clear_what_stopped(agent)
    down.clear()
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}  # this process took it out

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert set(fresh.memory.get(OPEN_BURN_ALERTS)) == {"a"}  # still listed in storage
    again = await execute_burn_rate_alert(fresh.id, fresh.memory, _alert(_entry("a")))
    [clear] = await _clear_what_stopped(fresh)

    assert clear.status == "executed"
    assert [e.data["fired_at"] for e in _fired(published)] == [first.executed_at.isoformat(), again.executed_at.isoformat()]
    assert [e.data["fired_at"] for e in _cleared(published)] == [first.executed_at.isoformat(), again.executed_at.isoformat()]
    assert fresh.memory.get(OPEN_BURN_ALERTS) == {}


async def test_a_clear_that_never_ran_is_decided_again_later(agent, published):
    """Decided, then the cycle stopped before act: held back for critical's short window, then decided again."""
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))
    assert len(await agent._decide_cleared_burn_alerts([_cleared_entry("a")])) == 1  # never acted on
    assert await agent._decide_cleared_burn_alerts([_cleared_entry("a")]) == []

    stamp = burn_cleared_stamp("a", "critical")
    held_since = datetime.now(timezone.utc) - clear_wait("critical") - timedelta(minutes=1)
    await agent.memory.set(stamp, {**agent.memory.get(stamp), "at": held_since.isoformat()})
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts([_cleared_entry("a")]))

    assert clear.status == "executed"
    assert len(_cleared(published)) == 1
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}


async def _fired_anew(agent: SloAgent, *entries: dict) -> AgentAction:
    """The burn came back while its old alert's clear waited, and fired a new alert."""
    for entry in entries:
        [old] = agent.memory.get(OPEN_BURN_ALERTS)[entry["slo_id"]].values()
        stamp = burn_cleared_stamp(entry["slo_id"], entry["severity"])
        await agent.memory.set(stamp, {"fired_at": old["fired_at"], "at": datetime.now(timezone.utc).isoformat()})
    return await execute_burn_rate_alert(agent.id, agent.memory, _alert(*entries))


async def test_a_clear_run_late_leaves_the_alert_that_fired_since(agent, published):
    """A clear decided for one alert waits (for approval), and the burn comes back and fires a new alert under the
    same dedup_key. Run then, the old clear does nothing: no cleared event or message, the new alert stays open and
    keeps its stamp, and the action says it wasn't done."""
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))
    [clear] = await agent._decide_cleared_burn_alerts([_cleared_entry("a")])
    again = await _fired_anew(agent, _entry("a"))
    await agent.memory.set("alert_fired_a_critical", again.executed_at.isoformat())
    notices = len(await storage.list_notifications(limit=None))

    with in_the_gate("slo-agent"):
        done = await agent.execute(clear)

    assert (done.status, done.result) == (
        "failed", "The burn rate alert for SLO a fired again, so this wasn't done",
    )
    assert _cleared(published) == []
    assert len(await storage.list_notifications(limit=None)) == notices
    assert agent.memory.get(OPEN_BURN_ALERTS)["a"]["critical"]["fired_at"] == again.executed_at.isoformat()
    assert agent.memory.get("alert_fired_a_critical") == again.executed_at.isoformat()
    tenant = get_tenant_id()
    assert await open_burn_alert_keys(tenant) == {f"{tenant}:checkout"}
    [row] = [r for r in await audit_logger.list_entries(agent_id=agent.id) if r.action_type == "burn_rate_alert_cleared"]
    assert (row.status, row.output_data["result"]) == ("failed", done.result)


async def test_a_clear_run_late_clears_only_the_alerts_still_its_own(agent, published):
    """Of two SLOs in one clear, one fired a new alert since: the other clears, and the row, the event and the
    message name it alone."""
    await agent.memory.set(OPEN_BURN_ALERTS, {**_open("a"), **_open("b")})
    [clear] = await agent._decide_cleared_burn_alerts([_cleared_entry("a"), _cleared_entry("b")])
    again = await _fired_anew(agent, _entry("a"))

    with in_the_gate("slo-agent"):
        done = await agent.execute(clear)

    assert (done.status, done.result) == ("executed", "Burn rate alert cleared for SLO b")
    assert [e.data["slo_id"] for e in _cleared(published)] == ["b"]
    opened = agent.memory.get(OPEN_BURN_ALERTS)
    assert set(opened) == {"a"} and opened["a"]["critical"]["fired_at"] == again.executed_at.isoformat()
    [row] = [r for r in await audit_logger.list_entries(agent_id=agent.id) if r.action_type == "burn_rate_alert_cleared"]
    assert (row.input_data["slo_id"], [e["slo_id"] for e in row.input_data["slos"]]) == ("b", ["b"])
    [notice] = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    assert notice.link == "/slos/b"


async def test_a_late_clear_reads_the_open_alerts_another_process_saved(agent, published):
    """An approved clear can run in a process whose copy of the open alerts is from before the new alert fired."""
    await agent.memory.set(OPEN_BURN_ALERTS, _open("a"))
    [clear] = await agent._decide_cleared_burn_alerts([_cleared_entry("a")])
    other = restarted(agent)
    await other.memory.ensure_loaded()
    again = await _fired_anew(agent, _entry("a"))
    assert other.memory.get(OPEN_BURN_ALERTS) == _open("a")

    with in_the_gate("slo-agent"):
        done = await other.execute(clear)

    assert done.status == "failed"
    assert _cleared(published) == []
    assert (await _stored_open())["a"]["critical"]["fired_at"] == again.executed_at.isoformat()  # type: ignore[index]


async def _decided_long_ago(agent: SloAgent, slo_id: str, severity: str, ago: timedelta) -> None:
    """The clear of ``slo_id``'s ``severity`` decided ``ago``, and never run."""
    stamp = burn_cleared_stamp(slo_id, severity)
    await agent.memory.set(stamp, {**agent.memory.get(stamp), "at": (datetime.now(timezone.utc) - ago).isoformat()})


async def test_an_unrun_high_clear_waits_its_own_window(agent, published):
    about = _open("a")["a"]["critical"]
    await agent.memory.set(OPEN_BURN_ALERTS, {"a": {"high": about}})
    entry = {**_cleared_entry("a"), "severities": [{"severity": "high", "fired_at": about["fired_at"]}]}
    assert len(await agent._decide_cleared_burn_alerts([entry])) == 1  # never acted on

    await _decided_long_ago(agent, "a", "high", timedelta(minutes=29))
    assert await agent._decide_cleared_burn_alerts([entry]) == []
    await _decided_long_ago(agent, "a", "high", timedelta(minutes=30))
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts([entry]))

    assert clear.status == "executed"
    assert [e.data["severity"] for e in _cleared(published)] == ["high"]


async def test_a_removed_slos_unrun_clear_waits_its_severitys_window(agent, published):
    """A removed SLO clears at once, but a clear of it decided that never ran waits its severity's window like any
    other, rather than being decided again on every run."""
    about = _open("a")["a"]["critical"]
    await agent.memory.set(OPEN_BURN_ALERTS, {"a": {"medium": about}})
    entry = {**_cleared_entry("a"), "reason": "slo_removed", "budget_remaining": None,
             "severities": [{"severity": "medium", "fired_at": about["fired_at"]}]}
    assert len(await agent._decide_cleared_burn_alerts([entry])) == 1  # never acted on

    await _decided_long_ago(agent, "a", "medium", timedelta(minutes=119))
    assert await agent._decide_cleared_burn_alerts([entry]) == []
    await _decided_long_ago(agent, "a", "medium", timedelta(minutes=120))
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts([entry]))

    assert clear.status == "executed"
    assert [(e.data["severity"], e.data["reason"]) for e in _cleared(published)] == [("medium", "slo_removed")]


async def test_an_open_alert_without_its_time_clears_once(agent, published):
    """One kept without its fired_at (older or damaged memory) clears like the rest, and only once."""
    await agent.memory.set(OPEN_BURN_ALERTS, {"a": {"critical": {"slo_name": "a", "service": "checkout"}}})
    agent.config = AgentConfig(policy="record-only")
    for _ in range(3):
        await _clear_what_stopped(agent)
    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows] == [("burn_rate_alert_cleared", "skipped")]

    agent.config = AgentConfig(policy="auto-approve")
    [clear] = await _clear_what_stopped(agent)

    assert clear.status == "executed"
    assert [e.data["fired_at"] for e in _cleared(published)] == [""]
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}


async def test_a_burn_that_comes_back_after_its_clear_fires_again(agent, published):
    """Fired, stopped and cleared, then burning again within the alert's long window: the clear gave back the
    alert's stamps, so the burn pages again under the same dedup_key, with a new fired_at."""
    await agent.act_on_decided(await agent._decide_burn_rate_alerts([_burning_budget()]))
    [clear] = await _clear_what_stopped(agent)
    assert clear.status == "executed"
    assert agent.memory.get("alert_fired_a_critical") is None

    [again] = await agent.act_on_decided(await agent._decide_burn_rate_alerts([_burning_budget()]))

    assert again.status == "executed"
    first, second = _fired(published)
    assert first.correlation_id == second.correlation_id
    assert first.data["fired_at"] != second.data["fired_at"] == again.executed_at.isoformat()
    assert agent.memory.get(OPEN_BURN_ALERTS)["a"]["critical"]["fired_at"] == second.data["fired_at"]


# --- what read_open_burn_alerts reads while a clear is decided, runs or fails --------------------------------


async def test_the_agent_keeps_its_burn_alerts_under_its_own_id(agent):
    assert agent.id == agent.memory.agent_id == BURN_AGENT


def _clear_of(fired: AgentAction, slo_id: str = "a") -> dict:
    """What observe() would hand decide to clear the alert ``fired`` opened."""
    return {**_cleared_entry(slo_id), "severities": [{"severity": "critical", "fired_at": fired.executed_at.isoformat()}]}


async def test_a_decided_clear_takes_its_key_out_until_it_is_taken_back(agent, published):
    fired = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    key = f"{get_tenant_id()}:checkout"
    assert await open_burn_alert_keys(get_tenant_id()) == {key}

    [action] = await agent._decide_cleared_burn_alerts([_clear_of(fired)])

    assert await open_burn_alert_keys(get_tenant_id()) == set()
    assert _cleared(published) == []
    await agent.take_back_stamps(action)
    assert await open_burn_alert_keys(get_tenant_id()) == {key}


async def test_a_clear_that_fails_lists_its_key_again(agent, published, monkeypatch):
    fired = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))

    async def fails(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(slo_agent_module, "execute_burn_rate_alert_cleared", fails)
    [done] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts([_clear_of(fired)]))

    assert done.status == "failed"
    assert await open_burn_alert_keys(get_tenant_id()) == {f"{get_tenant_id()}:checkout"}
    assert _cleared(published) == []


async def test_a_decided_clear_that_never_runs_keeps_its_key_out(agent, published):
    """The cycle stopped between decide and act: the key is out with nothing published, though the agent still
    lists the alert (it decides the clear again later)."""
    fired = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))

    assert len(await agent._decide_cleared_burn_alerts([_clear_of(fired)])) == 1  # never acted on

    assert await open_burn_alert_keys(get_tenant_id()) == set()
    assert _cleared(published) == []
    assert set(open_burn_alerts(agent.memory)) == {"a"}


# --- order, several severities, record-only, a lost page, a restart, a memory that can't be read --------------


async def test_the_fired_event_goes_after_the_audit_row_and_the_open_state_and_before_the_notice(agent, monkeypatch):
    order: list[str] = []
    log_action, send_alert = audit_logger.log_action, notification_service.send_alert
    save = storage.save_agent_memory

    async def audited(*args, **kwargs):
        order.append("audit")
        return await log_action(*args, **kwargs)

    async def saved(tenant_id, agent_id, items):
        if OPEN_BURN_ALERTS in items:
            order.append("open")
        await save(tenant_id, agent_id, items)

    async def publish_event(event: AgentEvent) -> int:
        if event.event_type == EventType.SLO_BURN_ALERT_FIRED:
            order.append("fired")
        return 0

    async def sent(*args, **kwargs):
        order.append("send_alert")
        return await send_alert(*args, **kwargs)

    monkeypatch.setattr(audit_logger, "log_action", audited)
    monkeypatch.setattr(storage, "save_agent_memory", saved)
    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    monkeypatch.setattr(notification_service, "send_alert", sent)

    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))

    assert order == ["audit", "open", "fired", "send_alert"]


async def test_a_fired_events_alert_is_open_when_it_goes_out(agent, monkeypatch):
    seen: list[tuple[str, str, bool]] = []

    async def publish_event(event: AgentEvent) -> int:
        if event.event_type == EventType.SLO_BURN_ALERT_FIRED:
            alerts = await read_open_burn_alerts(get_tenant_id()) or []
            mine = [a for a in alerts if (a["slo_id"], a["severity"]) == (event.data["slo_id"], event.data["severity"])]
            seen.append((event.data["slo_id"], event.data["dedup_key"], [a["dedup_key"] for a in mine] == [event.data["dedup_key"]]))
        return 0

    monkeypatch.setattr(coordinator, "publish_event", publish_event)

    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a"), _entry("b", "high")))

    tenant = get_tenant_id()
    assert seen == [("a", f"{tenant}:checkout", True), ("b", f"{tenant}:checkout", True)]


async def test_an_open_state_that_cant_be_saved_still_announces_and_is_saved_later(agent, published, monkeypatch):
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)

    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))

    tenant = get_tenant_id()
    assert len(_fired(published)) == 1
    assert [n.event_type for n in await storage.list_notifications(limit=None)] == ["slo_alert"]
    assert await open_burn_alert_keys(tenant) == set()
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {"a"}  # the agent holds it
    down.clear()
    await agent.memory.save()  # what learn() does at the end of each run
    assert await open_burn_alert_keys(tenant) == {f"{tenant}:checkout"}


async def test_the_agent_clears_an_alert_whose_open_state_wasnt_saved(agent, published, monkeypatch):
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    fired = await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    down.clear()

    [clear] = await _clear_what_stopped(agent)

    assert clear.status == "executed"
    assert [e.data["fired_at"] for e in _cleared(published)] == [fired.executed_at.isoformat()]


async def test_an_alert_lost_with_its_unsaved_open_state_never_clears(agent, published, monkeypatch):
    """Storage refused the open alerts as the alert fired, and the agent restarted before saving them: the alert
    is lost, and no cleared event ever carries its fired_at."""
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    down.clear()

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()

    assert await _clear_what_stopped(fresh) == []
    assert _cleared(published) == []
    assert await open_burn_alert_keys(get_tenant_id()) == set()


async def test_a_forget_that_couldnt_be_saved_is_saved_at_the_runs_end(agent, published, monkeypatch):
    await execute_burn_rate_alert(agent.id, agent.memory, _alert(_entry("a")))
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    [clear] = await _clear_what_stopped(agent)
    down.clear()
    assert clear.status == "executed"
    assert set(await _stored_open()) == {"a"}  # type: ignore[arg-type]

    await agent.memory.save()

    assert await _stored_open() == {}


async def test_one_slo_with_two_open_severities_clears_both(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    """High and medium both open for one SLO: one clear ends both, with one event each, and its message goes
    where the more urgent one's went."""
    agent = heuristic_slo_agent
    await storage.save_channel(NotificationChannel(id=str(ULID()), channel_type="slack", config={"webhook_url": "https://hooks.slack.com/services/x"}))

    async def dispatch(ends_at, channel, recipient, subject, body) -> DeliveryOutcome:
        return DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service, "_dispatch_until", dispatch)
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    about = _open(slo.id, service=SERVICE)[slo.id]["critical"]
    await agent.memory.set(OPEN_BURN_ALERTS, {slo.id: {
        "medium": {**about, "fired_at": "2030-01-02T00:00:00+00:00", QUIET_SECONDS: WAITED},
        "high": {**about, "fired_at": "2030-01-01T00:00:00+00:00", QUIET_SECONDS: WAITED},
    }})
    _measured_as(monkeypatch, _stopped())

    [clear] = _clears(await _cycle(agent))
    await notification_service.stop_background_sends(grace_seconds=5)

    assert clear.status == "executed"
    assert [(e.data["severity"], e.data["fired_at"]) for e in _cleared(published)] == [
        ("high", "2030-01-01T00:00:00+00:00"), ("medium", "2030-01-02T00:00:00+00:00"),
    ]
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}
    notices = [n for n in await storage.list_notifications(limit=None) if "has stopped burning its availability budget" in n.subject]
    assert sorted((n.channel_type, n.severity) for n in notices) == [("in_app", "info"), ("slack", "info")]
    assert all(n.body.startswith("Its high burn-rate alert cleared at ") for n in notices)


async def test_record_only_records_an_alert_its_clear_and_its_return(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    """Record-only from the start: the burn's alert, its clear when it stops and its alert when it comes back are
    each recorded once, as an agent that acts would page, clear and page; nothing is published or kept as real."""
    agent = heuristic_slo_agent
    agent.config = AgentConfig(policy="record-only")
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)
    measure = slo_agent_module.measure_slos

    await _cycle(agent)
    assert set(agent.memory.get(RECORDED_OPEN_BURN_ALERTS)) == {slo.id}
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)  # the first quiet run starts the wait, in the copy
    assert _started(_wait(agent, slo.id, key=RECORDED_OPEN_BURN_ALERTS))
    await _wait_out(agent, slo.id, "critical", key=RECORDED_OPEN_BURN_ALERTS)
    await _cycle(agent)
    await _cycle(agent)
    assert agent.memory.get(RECORDED_OPEN_BURN_ALERTS) == {}
    assert agent.memory.get(f"would_have:alert_fired_{slo.id}_critical") is None  # given back, as a clear does
    monkeypatch.setattr(slo_agent_module, "measure_slos", measure)
    await _cycle(agent)  # burning again, within the alert's long window

    assert agent.consecutive_failures == 0
    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in reversed(rows) if r.action_type.startswith("burn_rate_alert")] == [
        ("burn_rate_alert", "skipped"), ("burn_rate_alert_cleared", "skipped"), ("burn_rate_alert", "skipped"),
    ]
    assert _fired(published) == [] and _cleared(published) == []
    assert not agent.memory.get(OPEN_BURN_ALERTS)  # nothing happened
    assert set(agent.memory.get(RECORDED_OPEN_BURN_ALERTS)) == {slo.id}

    # Acting again: the copy goes, and the burn pages for real
    agent.config = AgentConfig(policy="require-approval")
    await _cycle(agent)

    assert agent.memory.get(RECORDED_OPEN_BURN_ALERTS) is None
    assert [e.data["slo_id"] for e in _fired(published)] == [slo.id]
    assert set(agent.memory.get(OPEN_BURN_ALERTS)) == {slo.id}


async def test_a_clear_that_ran_but_couldnt_forget_isnt_repeated_after_a_restart(agent, published, monkeypatch):
    """The clear's events and message went out, but its alert couldn't be taken out of the open ones. After a
    restart, and past its wait, it isn't decided again: no second cleared event or message."""
    await agent.act_on_decided(await agent._decide_burn_rate_alerts([_burning_budget()]))
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    [clear] = await _clear_what_stopped(agent)
    down.clear()
    assert clear.status == "executed" and len(_cleared(published)) == 1
    stamp = burn_cleared_stamp("a", "critical")
    assert agent.memory.get(stamp)["ran"] is True

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert set(fresh.memory.get(OPEN_BURN_ALERTS)) == {"a"}  # still listed in storage
    long_ago = (datetime.now(timezone.utc) - clear_wait("critical") - timedelta(minutes=1)).isoformat()
    await fresh.memory.set(stamp, {**fresh.memory.get(stamp), "at": long_ago})

    assert await _clear_what_stopped(fresh) == []
    assert len(_cleared(published)) == 1
    assert len([n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]) == 1


async def test_an_alert_whose_memory_cant_be_read_still_publishes_and_pages(agent, published):
    """A memory that can't be read has nothing open: the alert's event and notice still go out."""
    done = await execute_burn_rate_alert(agent.id, SimpleNamespace(), _alert(_entry("a")))  # type: ignore[arg-type]

    assert done.status == "executed"
    assert [e.data["fired_at"] for e in _fired(published)] == [done.executed_at.isoformat()]
    assert [n.event_type for n in await storage.list_notifications(limit=None)] == ["slo_alert"]


async def test_a_clear_whose_memory_cant_be_read_still_goes_out(agent, published):
    entry = _cleared_entry("a")
    action = AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert_cleared", description="cleared",
        params={**entry, "slos": [entry]}, tenant_id=get_tenant_id(),
    )

    done = await execute_burn_rate_alert_cleared(agent.id, SimpleNamespace(), action)  # type: ignore[arg-type]

    assert done.status == "executed"
    assert [e.data["slo_id"] for e in _cleared(published)] == ["a"]
    assert [n.severity for n in await storage.list_notifications(limit=None)] == ["info"]


# --- the wait before a clear: one short window of quiet runs per severity ------------------------------------


async def test_the_first_quiet_run_never_clears(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    """However long ago the alert fired, its wait starts on the first quiet run."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    opened = agent.memory.get(OPEN_BURN_ALERTS)
    opened[slo.id]["critical"]["fired_at"] = hour_ago
    await agent.memory.set(OPEN_BURN_ALERTS, opened)
    await agent.memory.set(f"alert_fired_{slo.id}_critical", hour_ago)
    _measured_as(monkeypatch, _stopped())

    assert _clears(await _cycle(agent)) == []

    assert _cleared(published) == []
    assert _started(_wait(agent, slo.id))


async def test_a_burn_that_returns_within_the_wait_stays_the_same_alert(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    measure = slo_agent_module.measure_slos
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    assert _started(_wait(agent, slo.id))

    monkeypatch.setattr(slo_agent_module, "measure_slos", measure)  # burning again: held back, no new alert
    assert _clears(await _cycle(agent)) == []
    assert _wait(agent, slo.id) == (None, None)

    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(agent)) == []  # the wait starts again
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    [fired] = _fired(published)
    assert [e.data["fired_at"] for e in _cleared(published)] == [fired.data["fired_at"]]


async def _last_quiet_run_ago(agent: SloAgent, slo_id: str, minutes: int) -> None:
    """The last measured quiet run moved back ``minutes``, as though it ran then: in storage too."""
    alerts = copy.deepcopy(agent.memory.get(OPEN_BURN_ALERTS))
    alerts[slo_id]["critical"][LAST_QUIET_AT] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    await agent.memory.set(OPEN_BURN_ALERTS, alerts)


async def test_only_time_between_measured_quiet_runs_counts(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    """A quiet run ten minutes ago, then a run with no requests, then a quiet run: past critical's 5 minutes by the
    clock, but no measured quiet time counted, so nothing clears. With no run between them that said otherwise,
    ten minutes between two quiet runs count, the agent's downtime included, and the alert clears."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    await _last_quiet_run_ago(agent, slo.id, 10)

    _measured_as(monkeypatch, _stopped(has_data=False))
    assert _clears(await _cycle(agent)) == []
    assert _wait(agent, slo.id) == (0.0, None)
    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(agent)) == []
    assert _started(_wait(agent, slo.id))
    assert _started(_wait_of((await _stored_open())[slo.id]["critical"]))  # type: ignore[index]

    await _last_quiet_run_ago(agent, slo.id, 10)
    [clear] = _clears(await _cycle(agent))
    assert clear.status == "executed"
    assert [e.data["severity"] for e in _cleared(published)] == ["critical"]


def _escalated(critical: float, high: float) -> dict:
    """SLO "a" with a high alert, then a critical one, each with the measured quiet time (seconds) given counted."""
    about = _open("a")["a"]["critical"]
    return {"a": {
        "critical": {**about, "fired_at": "2030-01-01T01:00:00+00:00", QUIET_SECONDS: critical},
        "high": {**about, "fired_at": "2030-01-01T00:00:00+00:00", QUIET_SECONDS: high},
    }}


def _high_burn() -> dict:
    return {**_burning_budget(), "burn_alerts": [{"severity": "high", "threshold": 6.0, "long_window_hours": 6,
                                                  "short_window_minutes": 30, "long_burn_rate": 7.0,
                                                  "short_burn_rate": 7.0}]}


async def test_each_severity_clears_after_its_own_wait(agent, published):
    """After an escalation, critical clears after its 5 minutes and high after its 30: high's alert stays open,
    and its stamp keeps holding back its rows, while it waits. A new critical alert that opens meanwhile keeps
    high open until it clears too."""
    now = datetime.now(timezone.utc)
    await agent.memory.set(OPEN_BURN_ALERTS, _escalated(WAITED, 0.0))
    for severity in ("critical", "high"):
        await agent.memory.set(f"alert_fired_a_{severity}", now.isoformat())

    cleared = slo_agent_module.cleared_burn_alerts(open_burn_alerts(agent.memory), {"a"}, _stopped_now("a"), {}, now=now)
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts(cleared))

    assert clear.status == "executed"
    assert [e.data["severity"] for e in _cleared(published)] == ["critical"]
    assert set(agent.memory.get(OPEN_BURN_ALERTS)["a"]) == {"high"}
    assert agent.memory.get("alert_fired_a_critical") is None
    assert agent.memory.get("alert_fired_a_high") == now.isoformat()

    assert await agent._decide_burn_rate_alerts([_high_burn()]) == []  # held back by the open high alert
    [again] = await agent.act_on_decided(await agent._decide_burn_rate_alerts([_burning_budget()]))
    assert again.status == "executed"
    assert [e.data["severity"] for e in _fired(published)] == ["critical"]  # a new critical alert

    await _wait_out(agent, "a", "high")
    later = datetime.now(timezone.utc)
    # The new critical alert hasn't waited yet: high clears only with it or after it
    assert slo_agent_module.cleared_burn_alerts(
        open_burn_alerts(agent.memory), {"a"}, _stopped_now("a"), {}, now=later,
    ) == []
    await _wait_out(agent, "a", "critical")
    cleared = slo_agent_module.cleared_burn_alerts(
        open_burn_alerts(agent.memory), {"a"}, _stopped_now("a"), {}, now=datetime.now(timezone.utc),
    )
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts(cleared))
    assert [e.data["severity"] for e in _cleared(published)] == ["critical", "critical", "high"]
    assert agent.memory.get(OPEN_BURN_ALERTS) == {}


async def test_high_never_clears_while_critical_is_open(agent, published):
    """After an escalation, high's wait passed but critical's rows burn without firing: nothing clears, so no
    resolve message says high stopped while the critical stamp would hold back a high burn. A high burn that
    returns is the same open alert. Once critical has waited too, both clear, and a high burn that returns then
    fires a new alert."""
    now = datetime.now(timezone.utc)
    await agent.memory.set(OPEN_BURN_ALERTS, _escalated(WAITED, WAITED))
    for severity in ("critical", "high"):
        await agent.memory.set(f"alert_fired_a_{severity}", now.isoformat())
    critical_burning = {"a": _status("a", rows=_rows(critical=(20.0, 20.0)))}

    assert await agent._burn_alert_clears(now, critical_burning, {}, {"a"}) == []
    assert _wait(agent, "a") == (None, None) and _wait(agent, "a", "high") == (WAITED, now.isoformat())
    assert await agent._decide_burn_rate_alerts([_high_burn()]) == []  # held back: the high alert is still open
    assert _cleared(published) == [] and _fired(published) == []

    assert await agent._burn_alert_clears(datetime.now(timezone.utc), _stopped_now("a"), {}, {"a"}) == []
    await _wait_out(agent, "a", "critical")  # critical's wait starts again, and passes
    cleared = await agent._burn_alert_clears(datetime.now(timezone.utc), _stopped_now("a"), {}, {"a"})
    [clear] = await agent.act_on_decided(await agent._decide_cleared_burn_alerts(cleared))

    assert clear.status == "executed"
    assert [e.data["severity"] for e in _cleared(published)] == ["critical", "high"]
    assert agent.memory.get("alert_fired_a_critical") is agent.memory.get("alert_fired_a_high") is None
    [again] = await agent.act_on_decided(await agent._decide_burn_rate_alerts([_high_burn()]))
    assert again.status == "executed"
    assert [e.data["severity"] for e in _fired(published)] == ["high"]  # a new high alert


def _clear_action(slo_id: str, severity: str, fired_at: str) -> AgentAction:
    entry = {**_cleared_entry(slo_id), "severities": [{"severity": severity, "fired_at": fired_at}]}
    return AgentAction(
        id=str(ULID()), agent_id="slo-agent", action_type="burn_rate_alert_cleared", description="cleared",
        params={**entry, "slos": [entry]}, tenant_id=get_tenant_id(),
    )


async def test_a_partial_clear_gives_back_a_stamp_whose_clear_already_ran(agent, published):
    """High is still listed, but its clear already ran (it couldn't be taken out): its alert is over, so a clear
    of critical gives back both stamps. A high alert still open and undecided keeps its own."""
    opened = _escalated(WAITED, WAITED)
    critical_at, high_at = opened["a"]["critical"]["fired_at"], opened["a"]["high"]["fired_at"]
    await agent.memory.set(OPEN_BURN_ALERTS, opened)
    for severity in ("critical", "high"):
        await agent.memory.set(f"alert_fired_a_{severity}", datetime.now(timezone.utc).isoformat())
    await agent.memory.set(burn_cleared_stamp("a", "high"), {"fired_at": high_at, "at": _long_ago(), "ran": True})

    await execute_burn_rate_alert_cleared(agent.id, agent.memory, _clear_action("a", "critical", critical_at))

    assert agent.memory.get("alert_fired_a_critical") is None
    assert agent.memory.get("alert_fired_a_high") is None

    # Counterpart: high listed with no clear decided keeps its stamp
    await agent.memory.set(OPEN_BURN_ALERTS, opened)
    await agent.memory.set(burn_cleared_stamp("a", "high"), None)
    for severity in ("critical", "high"):
        await agent.memory.set(f"alert_fired_a_{severity}", datetime.now(timezone.utc).isoformat())
    await agent.memory.set(burn_cleared_stamp("a", "critical"), None)

    await execute_burn_rate_alert_cleared(agent.id, agent.memory, _clear_action("a", "critical", critical_at))

    assert agent.memory.get("alert_fired_a_critical") is None
    assert agent.memory.get("alert_fired_a_high") is not None


async def _record_only_spell_that_burns(agent: SloAgent, monkeypatch, measure) -> None:
    """A record-only run while the burn is on: held back by the real stamp, it drops the wait in its copy only."""
    agent.config = AgentConfig(policy="record-only")
    monkeypatch.setattr(slo_agent_module, "measure_slos", measure)
    await _cycle(agent)
    agent.config = AgentConfig(policy="require-approval")


async def test_a_wait_measured_before_record_only_starts_again(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    measure = slo_agent_module.measure_slos
    await _wait_out(agent, slo.id, "critical")
    waited = _wait(agent, slo.id)

    await _record_only_spell_that_burns(agent, monkeypatch, measure)
    assert _wait(agent, slo.id, key=RECORDED_OPEN_BURN_ALERTS) == (None, None)
    assert _wait(agent, slo.id) == waited  # the real set as the acting agent left it

    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(agent)) == []
    assert _started(_wait(agent, slo.id))
    assert agent.memory.get(RECORDED_OPEN_BURN_ALERTS) is None
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))
    assert clear.status == "executed"


async def test_a_record_only_copy_is_dropped_only_after_the_real_waits_are_saved(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    measure = slo_agent_module.measure_slos
    await _wait_out(agent, slo.id, "critical")
    waited = _wait(agent, slo.id)
    await _record_only_spell_that_burns(agent, monkeypatch, measure)

    _measured_as(monkeypatch, _stopped())
    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    assert _clears(await _cycle(agent)) == []
    down.clear()
    stored = await storage.load_agent_memory(BURN_AGENT, tenant_id=get_tenant_id())
    assert stored[get_tenant_id()][RECORDED_OPEN_BURN_ALERTS] is not None  # the copy stays
    assert _wait_of((await _stored_open())[slo.id]["critical"]) == waited  # type: ignore[index]

    fresh = restarted(agent)
    assert _clears(await _cycle(fresh)) == []

    stored = await storage.load_agent_memory(BURN_AGENT, tenant_id=get_tenant_id())
    assert stored[get_tenant_id()][RECORDED_OPEN_BURN_ALERTS] is None
    assert _started(_wait_of((await _stored_open())[slo.id]["critical"]))  # type: ignore[index]


async def test_an_alert_opened_while_acting_clears_for_real_after_record_only(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    """Record-only records the clear of an alert opened while acting, and holds a returning burn back behind the
    real stamp. Acting again, the agent clears the real alert after its own wait."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    [fired] = _fired(published)
    real_open, real_stamp = agent.memory.get(OPEN_BURN_ALERTS), agent.memory.get(f"alert_fired_{slo.id}_critical")
    measure = slo_agent_module.measure_slos

    agent.config = AgentConfig(policy="record-only")
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    await _wait_out(agent, slo.id, "critical", key=RECORDED_OPEN_BURN_ALERTS)
    await _cycle(agent)
    assert agent.memory.get(RECORDED_OPEN_BURN_ALERTS) == {}  # its clear recorded
    monkeypatch.setattr(slo_agent_module, "measure_slos", measure)
    await _cycle(agent)  # burning again: held back by the real stamp
    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows if r.status == "skipped"] == [("burn_rate_alert_cleared", "skipped")]
    assert agent.memory.get(OPEN_BURN_ALERTS) == real_open
    assert agent.memory.get(f"alert_fired_{slo.id}_critical") == real_stamp

    agent.config = AgentConfig(policy="require-approval")
    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(agent)) == []
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))

    assert clear.status == "executed"
    assert [e.data["fired_at"] for e in _cleared(published)] == [fired.data["fired_at"]]


# --- the wait across a restart, a save that fails, and a dry run ---------------------------------------------


async def test_a_wait_noted_before_a_restart_still_counts(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    [fired] = _fired(published)
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    noted = _wait(agent, slo.id)
    assert _started(noted)

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert _wait(fresh, slo.id) == noted  # read back from storage
    await _wait_out(fresh, slo.id, "critical")
    [clear] = _clears(await _cycle(fresh))

    assert clear.status == "executed"
    assert [e.data["fired_at"] for e in _cleared(published)] == [fired.data["fired_at"]]


async def test_a_dropped_wait_stays_dropped_after_a_restart(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    await _wait_out(agent, slo.id, "critical")
    await _cycle(agent)  # burning: held back, and the wait dropped

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert _wait(fresh, slo.id) == (None, None)
    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(fresh)) == []
    assert _started(_wait(fresh, slo.id))


async def test_the_record_only_copys_wait_survives_a_restart(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    agent.config = AgentConfig(policy="record-only")
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)
    await _cycle(agent)
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    noted = _wait(agent, slo.id, key=RECORDED_OPEN_BURN_ALERTS)
    assert _started(noted)

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert _wait(fresh, slo.id, key=RECORDED_OPEN_BURN_ALERTS) == noted  # read back from storage
    await _wait_out(fresh, slo.id, "critical", key=RECORDED_OPEN_BURN_ALERTS)
    await _cycle(fresh)

    rows = await audit_logger.list_entries(agent_id=agent.id)
    assert [(r.action_type, r.status) for r in rows if r.action_type == "burn_rate_alert_cleared"] == [
        ("burn_rate_alert_cleared", "skipped"),
    ]
    assert not fresh.memory.get(OPEN_BURN_ALERTS)  # the real set never written
    assert _cleared(published) == []


async def test_a_wait_that_couldnt_be_saved_is_saved_at_the_runs_end(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    _measured_as(monkeypatch, _stopped())
    save = storage.save_agent_memory
    refused: list[bool] = []

    async def refuses_once(tenant_id, agent_id, items):
        if OPEN_BURN_ALERTS in items and not refused:
            refused.append(True)
            raise RuntimeError("down")
        await save(tenant_id, agent_id, items)

    monkeypatch.setattr(storage, "save_agent_memory", refuses_once)
    await _cycle(agent)

    assert refused
    noted = _wait(agent, slo.id)
    assert _started(noted)
    assert _wait_of((await _stored_open())[slo.id]["critical"]) == noted  # type: ignore[index]


async def test_a_drop_lost_with_a_restart_brings_the_old_wait_back(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    """Storage fails through a firing run and the agent restarts before it saves: the wait comes back as it was
    before that run (events.md names this)."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    await _wait_out(agent, slo.id, "critical")
    waited = _wait(agent, slo.id)

    down = _storage_refuses(monkeypatch, OPEN_BURN_ALERTS)
    await _cycle(agent)  # burning
    down.clear()
    assert _wait(agent, slo.id) == (None, None)  # this process dropped it

    fresh = restarted(agent)
    await fresh.memory.ensure_loaded()
    assert _wait(fresh, slo.id) == waited


@pytest.mark.parametrize("fails", ["list_slos", "list_services"])
async def test_a_failed_run_ends_the_quiet_stretch_in_storage_too(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch, fails,
):
    """The database fails a read before the run measured anything: the last quiet run goes, the count stays, and a
    restart reads that back."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    _measured_as(monkeypatch, _stopped())
    await _cycle(agent)
    counted, last = _wait(agent, slo.id)
    assert last is not None

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as broken:
        broken.setattr(slo_agent_module.query_engine if fails == "list_services" else storage, fails, down)
        assert await _cycle(agent) == []
    assert agent.consecutive_failures == 1
    assert _wait(agent, slo.id) == (counted, None)
    assert _wait_of((await _stored_open())[slo.id]["critical"]) == (counted, None)  # type: ignore[index]


async def test_a_firing_run_whose_budget_cant_be_saved_still_starts_the_wait_again(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,
):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    await _wait_out(agent, slo.id, "critical")

    async def down(*args, **kwargs):
        raise RuntimeError("down")

    with monkeypatch.context() as broken:
        broken.setattr(storage, "save_slo_budget", down)
        assert await _cycle(agent) == []  # burning
    assert agent.consecutive_failures == 1
    assert _wait_of((await _stored_open())[slo.id]["critical"]) == (None, None)  # type: ignore[index]

    _measured_as(monkeypatch, _stopped())
    assert _clears(await _cycle(agent)) == [] and _cleared(published) == []


async def _dry_run(agent: SloAgent) -> None:
    """What the dry-run route does (api/agents.py): observe, reason and decide, nothing kept."""
    with dry_run():
        observed = await agent.observe()
        await agent.decide(await agent.reason(observed))


async def test_a_dry_run_keeps_the_waits_out_of_storage(heuristic_slo_agent, memory_telemetry_store, published, monkeypatch):
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    before = await _stored_open()
    _measured_as(monkeypatch, _stopped())

    await _dry_run(agent)

    assert await _stored_open() == before
    assert _wait_of(before[slo.id]["critical"]) == (None, None)  # type: ignore[index]
    assert agent.memory.get(OPEN_BURN_ALERTS) == before

    # Acting, with a record-only copy left and an old real wait: the dry run strips nothing and drops nothing
    await _wait_out(agent, slo.id, "critical")
    await agent.memory.set(RECORDED_OPEN_BURN_ALERTS, {})
    before = await _stored_open()

    await _dry_run(agent)

    assert await _stored_open() == before
    stored = await storage.load_agent_memory(BURN_AGENT, tenant_id=get_tenant_id())
    assert stored[get_tenant_id()][RECORDED_OPEN_BURN_ALERTS] == {}
    assert agent.memory.get(OPEN_BURN_ALERTS) == before
