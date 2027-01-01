"""Which burn alerts are open, read from storage (platform/slo/burn_events.py: read_open_burn_alerts).

    the SLO agent saves open_burn_alerts and burn_cleared_* ──▶ agent_memory ──▶ read_open_burn_alerts(tenant)
    an alert listed whose clear wasn't decided ──▶ it, with its outage key (open_burn_alert_keys: those keys)
    each open alert's quiet_seconds ──▶ the wait note_quiet_time saved; None while none has started
    storage that can't answer, or a value that isn't a mapping ──▶ None, never "all cleared"
    burn_alert_clears(tenant) ──▶ each decided clear's alert (SLO, severity, fired_at) and time

The plain rules (what counts as open, the order of the two reads) are in tests/test_slo_burn_events.py.
"""

from __future__ import annotations

import uuid

from agenttel_server.agents.base import WOULD_HAVE_PREFIX
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.slo.handlers import QuietMark, note_quiet_time
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.burn_events import (
    BURN_AGENT,
    OPEN_BURN_ALERTS,
    burn_alert_clears,
    burn_cleared_stamp,
    open_burn_alert_keys,
    read_open_burn_alerts,
)

FIRED_AT = "2030-01-01T00:00:00+00:00"
DECIDED_AT = "2030-01-01T06:00:00+00:00"


def _open(slo_id: str, *severities: str, service: str = "checkout") -> dict:
    return {slo_id: {severity: {"fired_at": FIRED_AT, "slo_name": slo_id, "service": service} for severity in severities}}


async def _alerts(tenant: str) -> set[tuple[str, str]] | None:
    """The (SLO, severity) of each open alert ``read_open_burn_alerts`` reads; None when it can't."""
    alerts = await read_open_burn_alerts(tenant)
    return None if alerts is None else {(a["slo_id"], a["severity"]) for a in alerts}


async def test_an_alert_the_agent_saved_is_open():
    tenant = get_tenant_id()
    await storage.save_agent_memory(tenant, BURN_AGENT, {OPEN_BURN_ALERTS: _open("a", "critical")})

    assert await _alerts(tenant) == {("a", "critical")}
    assert await open_burn_alert_keys(tenant) == {f"{tenant}:checkout"}


async def test_an_alert_whose_clear_was_decided_or_ran_isnt_open():
    tenant = get_tenant_id()
    await storage.save_agent_memory(tenant, BURN_AGENT, {
        OPEN_BURN_ALERTS: {**_open("a", "critical", "high"), **_open("b", "medium")},
        burn_cleared_stamp("a", "high"): {"fired_at": FIRED_AT, "at": DECIDED_AT},
        burn_cleared_stamp("b", "medium"): {"fired_at": FIRED_AT, "at": DECIDED_AT, "ran": True},
    })

    assert await _alerts(tenant) == {("a", "critical")}


async def test_another_tenants_alerts_arent_read():
    tenant_a, tenant_b = f"test_{uuid.uuid4().hex[:8]}", f"test_{uuid.uuid4().hex[:8]}"
    await storage.save_agent_memory(tenant_a, BURN_AGENT, {OPEN_BURN_ALERTS: _open("a", "critical")})
    await storage.save_agent_memory(tenant_b, BURN_AGENT, {OPEN_BURN_ALERTS: _open("b", "high")})

    set_tenant_id(tenant_b)  # the argument decides whose alerts, not the context
    assert await _alerts(tenant_a) == {("a", "critical")}
    assert await _alerts(tenant_b) == {("b", "high")}
    assert await open_burn_alert_keys(tenant_a) == {f"{tenant_a}:checkout"}


async def test_only_the_slo_agents_real_state_counts():
    tenant = get_tenant_id()
    await storage.save_agent_memory(tenant, "error-budget-agent", {OPEN_BURN_ALERTS: _open("a", "critical")})
    await storage.save_agent_memory(tenant, BURN_AGENT, {f"{WOULD_HAVE_PREFIX}{OPEN_BURN_ALERTS}": _open("b", "high")})
    assert await _alerts(tenant) == set()

    # A clear only recorded (its would_have: stamp) doesn't hide the real open alert
    await storage.save_agent_memory(tenant, BURN_AGENT, {
        OPEN_BURN_ALERTS: _open("a", "critical"),
        f"{WOULD_HAVE_PREFIX}{burn_cleared_stamp('a', 'critical')}": {"fired_at": FIRED_AT, "at": DECIDED_AT},
    })
    assert await _alerts(tenant) == {("a", "critical")}


async def test_it_reads_storage_not_a_process_copy():
    tenant = get_tenant_id()
    memory = AgentMemory(BURN_AGENT)
    memory.set_sync(OPEN_BURN_ALERTS, _open("a", "critical"))
    assert await _alerts(tenant) == set()

    await memory.save()
    assert await _alerts(tenant) == {("a", "critical")}


async def test_alerts_on_one_service_share_its_outage_key_and_each_carries_its_fields():
    tenant = get_tenant_id()
    await storage.save_agent_memory(tenant, BURN_AGENT, {OPEN_BURN_ALERTS: {
        "a": {"high": {"fired_at": FIRED_AT, "slo_name": "pay", "service": "checkout", "operation": "POST /pay",
                       "slo_type": "availability"}},
        "b": {"critical": {"fired_at": DECIDED_AT, "slo_name": "cart", "service": "checkout", "operation": "GET /cart",
                           "slo_type": "latency"}},
        **_open("c", "medium", service="search"),
    }})

    alerts = await read_open_burn_alerts(tenant)
    assert [(a["dedup_key"], a["slo_id"], a["operation"], a["slo_type"], a["severity"], a["fired_at"]) for a in alerts or []] == [
        (f"{tenant}:checkout", "a", "POST /pay", "availability", "high", FIRED_AT),
        (f"{tenant}:search", "c", "", "", "medium", FIRED_AT),
        (f"{tenant}:checkout", "b", "GET /cart", "latency", "critical", DECIDED_AT),
    ]
    assert await open_burn_alert_keys(tenant) == {f"{tenant}:checkout", f"{tenant}:search"}


async def test_an_open_alert_carries_the_quiet_time_it_has_counted_toward_its_clear():
    tenant = get_tenant_id()
    memory = AgentMemory(BURN_AGENT)
    memory.set_sync(OPEN_BURN_ALERTS, _open("a", "critical"))
    await memory.save()

    async def _quiet() -> float | None:
        [alert] = await read_open_burn_alerts(tenant) or []
        return alert["quiet_seconds"]

    async def _run(seen: tuple, counted: float | None, last: str | None, *, restarts: bool = False) -> None:
        mark = QuietMark("a", "critical", FIRED_AT, seen, counted, last, restarts)
        await note_quiet_time(memory, [mark], records_only=False)

    assert await _quiet() is None  # it fired: no wait has started
    first, second = "2030-01-01T01:00:00+00:00", "2030-01-01T01:01:00+00:00"
    await _run((None, None), 0.0, first)
    assert await _quiet() == 0.0  # the first quiet run: waiting, nothing counted yet
    await _run((0.0, first), 60.0, second)
    assert await _quiet() == 60.0
    await _run((60.0, second), None, None)
    assert await _quiet() == 60.0  # a run with no data keeps the count: still waiting
    await _run((60.0, None), None, None, restarts=True)
    assert await _quiet() is None  # it burned again


async def test_storage_that_cant_answer_is_none(monkeypatch):
    async def _unavailable(*_args, **_kwargs):
        raise TimeoutError("pool timeout")

    monkeypatch.setattr(storage, "load_agent_memory_prefix", _unavailable)
    assert await read_open_burn_alerts(get_tenant_id()) is None
    assert await open_burn_alert_keys(get_tenant_id()) is None


async def test_a_stored_value_that_isnt_a_mapping_is_none():
    tenant = get_tenant_id()
    assert await _alerts(tenant) == set()  # nothing stored

    await storage.save_agent_memory(tenant, BURN_AGENT, {OPEN_BURN_ALERTS: ["x"]})
    assert await _alerts(tenant) is None

    await storage.save_agent_memory(tenant, BURN_AGENT, {OPEN_BURN_ALERTS: None})
    assert await _alerts(tenant) == set()


async def test_the_clears_give_when_each_burn_stopped():
    tenant = get_tenant_id()
    await storage.save_agent_memory(tenant, BURN_AGENT, {
        OPEN_BURN_ALERTS: _open("a", "critical"),
        burn_cleared_stamp("b", "high"): {"fired_at": FIRED_AT, "at": DECIDED_AT, "ran": True},
        f"{WOULD_HAVE_PREFIX}{burn_cleared_stamp('c', 'high')}": {"fired_at": FIRED_AT, "at": DECIDED_AT},
    })

    assert await burn_alert_clears(tenant) == [
        {"slo_id": "b", "severity": "high", "fired_at": FIRED_AT, "cleared_at": DECIDED_AT},
    ]


async def test_another_tenants_clears_arent_read():
    tenant_a, tenant_b = f"test_{uuid.uuid4().hex[:8]}", f"test_{uuid.uuid4().hex[:8]}"
    await storage.save_agent_memory(tenant_b, BURN_AGENT, {
        burn_cleared_stamp("b", "high"): {"fired_at": FIRED_AT, "at": DECIDED_AT},
    })

    set_tenant_id(tenant_b)
    assert await burn_alert_clears(tenant_a) == []
    assert [(c["slo_id"], c["severity"]) for c in await burn_alert_clears(tenant_b) or []] == [("b", "high")]


async def test_clears_from_storage_that_cant_answer_are_none(monkeypatch):
    async def _unavailable(*_args, **_kwargs):
        raise TimeoutError("pool timeout")

    monkeypatch.setattr(storage, "load_agent_memory_prefix", _unavailable)
    assert await burn_alert_clears(get_tenant_id()) is None
