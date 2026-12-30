"""What a burn-rate alert's fired event carries for each SLO, and the open alerts it leaves in the agent's memory.

Plain tests: no database. The agent's memory is stood in for by a dict.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agenttel_server.agents.slo.handlers import (
    _remember_open_burns,
    _save_open,
    burn_alert_fired,
    open_burn_alerts,
)
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS

FIRED_AT = "2030-01-01T00:00:00+00:00"
LATER = "2030-01-01T02:00:00+00:00"


class _Memory:
    """AgentMemory's write order: the copy changes, then the save, which raises when ``fails``."""

    def __init__(self, values: dict | None = None, fails: bool = False) -> None:
        self.values = dict(values or {})
        self.fails = fails
        self.unsaved: set[str] = set()

    def get(self, key, default=None):
        return self.values.get(key, default)

    async def set(self, key, value):
        self.values[key] = value
        if self.fails:
            raise RuntimeError("down")

    def set_sync(self, key, value):
        self.values[key] = value
        self.unsaved.add(key)


def _entry(**overrides: object) -> dict:
    return {
        "slo_id": "slo-1", "slo_name": "checkout-availability-POST /pay", "service": "checkout",
        "operation": "POST /pay", "slo_type": "availability", "severity": "high", "burn_rate": 2.5,
        "budget_remaining": 0.62, "projected_exhaustion_hours": 41.3,
        "alert_window": {"long_window_hours": 6, "short_window_minutes": 30, "long_avg_burn_rate": 7.25,
                         "short_avg_burn_rate": 8.0},
        **overrides,
    }


def test_the_fired_event_carries_the_window_that_fired():
    assert burn_alert_fired("t1", _entry(), "high", FIRED_AT) == {
        "slo_id": "slo-1", "slo_name": "checkout-availability-POST /pay", "service": "checkout",
        "operation": "POST /pay", "slo_type": "availability", "severity": "high",
        "long_window_hours": 6.0, "short_window_minutes": 30.0, "long_burn_rate": 7.25, "short_burn_rate": 8.0,
        "burn_rate": 2.5, "budget_remaining": 0.62, "projected_exhaustion_hours": 41.3, "fired_at": FIRED_AT,
        "link": "/slos/slo-1", "dedup_key": "t1:checkout",
    }


def test_a_whole_service_slo_and_a_last_hour_with_no_requests():
    data = burn_alert_fired("t1", _entry(operation=None, burn_rate=None, projected_exhaustion_hours=None), "high", FIRED_AT)
    assert (data["operation"], data["burn_rate"], data["projected_exhaustion_hours"]) == ("", None, None)


def test_an_entry_without_its_type_takes_the_stored_one():
    stored = {"slo-1": SimpleNamespace(slo_type=SimpleNamespace(value="latency"), statement_short="99% under 250 ms")}
    data = burn_alert_fired("t1", _entry(slo_type=None), "high", FIRED_AT, stored)  # type: ignore[arg-type]
    assert data["slo_type"] == "latency"
    assert burn_alert_fired("t1", _entry(slo_type=None), "high", FIRED_AT)["slo_type"] == ""


def test_an_entry_decided_before_it_carried_its_window_has_its_severitys_row():
    entry = _entry(burn_rate=20.0)
    del entry["alert_window"]
    data = burn_alert_fired("t1", entry, "critical", FIRED_AT)
    assert (data["long_window_hours"], data["short_window_minutes"], data["long_burn_rate"], data["short_burn_rate"]) == (
        1.0, 5.0, 20.0, 20.0,
    )


async def test_each_slo_and_severity_is_kept_open():
    memory = _Memory()
    await _remember_open_burns(memory, [
        burn_alert_fired("t1", _entry(), "high", FIRED_AT),
        burn_alert_fired("t1", _entry(slo_id="slo-2", operation=""), "critical", FIRED_AT),
    ])
    assert memory.values[OPEN_BURN_ALERTS] == {
        "slo-1": {"high": {"fired_at": FIRED_AT, "slo_name": "checkout-availability-POST /pay", "service": "checkout",
                           "operation": "POST /pay", "slo_type": "availability"}},
        "slo-2": {"critical": {"fired_at": FIRED_AT, "slo_name": "checkout-availability-POST /pay", "service": "checkout",
                               "operation": "", "slo_type": "availability"}},
    }


async def test_each_is_kept_at_the_time_its_event_carried_and_another_severity_is_its_own():
    """The event carries the first fired_at while the alert is open (still_open_since): what it carried is kept."""
    memory = _Memory()
    await _remember_open_burns(memory, [burn_alert_fired("t1", _entry(), "high", FIRED_AT)])
    await _remember_open_burns(memory, [
        burn_alert_fired("t1", _entry(), "high", FIRED_AT), burn_alert_fired("t1", _entry(), "critical", LATER),
    ])
    opened = open_burn_alerts(memory)  # type: ignore[arg-type]
    assert {sev: alert["fired_at"] for sev, alert in opened["slo-1"].items()} == {"high": FIRED_AT, "critical": LATER}


async def test_a_memory_that_cant_be_written_is_only_logged():
    memory = _Memory(fails=True)
    await _remember_open_burns(memory, [burn_alert_fired("t1", _entry(), "high", FIRED_AT)])
    assert set(open_burn_alerts(memory)) == {"slo-1"}  # type: ignore[arg-type]
    assert memory.unsaved == {OPEN_BURN_ALERTS}  # saved again at the end of the run


async def test_an_open_set_that_cant_be_saved_is_marked_to_save_again():
    memory = _Memory(fails=True)
    with pytest.raises(RuntimeError):
        await _save_open(memory, OPEN_BURN_ALERTS, {"a": {}})  # type: ignore[arg-type]
    assert memory.values[OPEN_BURN_ALERTS] == {"a": {}}
    assert memory.unsaved == {OPEN_BURN_ALERTS}


async def test_an_open_set_that_is_saved_isnt_marked():
    memory = _Memory()
    await _save_open(memory, OPEN_BURN_ALERTS, {"a": {}})  # type: ignore[arg-type]
    assert memory.values[OPEN_BURN_ALERTS] == {"a": {}}
    assert memory.unsaved == set()
