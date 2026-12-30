"""When a clear already decided holds back deciding it again, and what record-only reads of the open alerts.

    a clear decided for this fired_at ──▶ held back: under record-only while the alert stays open (one row),
                                           when acting for its severity's short window (clear_wait: then decided
                                           again, so it still goes out), or while the alert stays open once that
                                           clear ran
    a memory that can't be read ──▶ nothing open, no clear decided
    record-only ──▶ its own copy of the open alerts, from the real set until it records something

Plain tests: no database. The agent's memory is stood in for by a dict.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.agents.slo.handlers import (
    RECORDED_OPEN_BURN_ALERTS,
    clear_held_back,
    open_burn_alerts,
    recorded_open_burns,
)
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS
from agenttel_server.platform.slo.measure import clear_wait

FIRED_AT = "2030-01-01T00:00:00+00:00"
EARLIER = "2029-12-31T00:00:00+00:00"
NOW = datetime(2030, 1, 1, 6, tzinfo=timezone.utc)


class _Memory:
    def __init__(self, values: dict | None = None) -> None:
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)


def test_acting_holds_an_unrun_clear_for_its_severitys_window():
    """A clear decided that never ran is decided again after its severity's short window: 5 min, 30 min, 2 h."""
    for severity in ("critical", "high", "medium"):
        wait = clear_wait(severity)
        just_now = {"fired_at": FIRED_AT, "at": (NOW - wait + timedelta(minutes=1)).isoformat()}
        held_long_enough = {"fired_at": FIRED_AT, "at": (NOW - wait).isoformat()}
        assert clear_held_back(just_now, FIRED_AT, NOW, records_only=False, wait=wait), severity
        assert not clear_held_back(held_long_enough, FIRED_AT, NOW, records_only=False, wait=wait), severity
        assert not clear_held_back(just_now, EARLIER, NOW, records_only=False, wait=wait)  # another alert's clear
    wait = clear_wait("critical")
    assert not clear_held_back({"fired_at": FIRED_AT, "at": "no"}, FIRED_AT, NOW, records_only=False, wait=wait)
    assert not clear_held_back({"fired_at": FIRED_AT}, FIRED_AT, NOW, records_only=False, wait=wait)
    naive = {"fired_at": FIRED_AT, "at": NOW.replace(tzinfo=None).isoformat()}
    assert clear_held_back(naive, FIRED_AT, NOW, records_only=False, wait=wait)


def test_record_only_holds_a_clear_back_while_its_alert_stays_open():
    long_ago = {"fired_at": FIRED_AT, "at": (NOW - timedelta(days=30)).isoformat()}
    wait = clear_wait("medium")
    assert clear_held_back(long_ago, FIRED_AT, NOW, records_only=True, wait=wait)
    assert not clear_held_back(long_ago, EARLIER, NOW, records_only=True, wait=wait)  # another alert: its own clear


def test_acting_holds_a_clear_that_ran_back_while_its_alert_stays_listed():
    """A clear that ran (its cleared event and resolve message went out) but couldn't take its alert out isn't
    decided again, even after a restart and its wait: only an alert that fires again clears again."""
    ran = {"fired_at": FIRED_AT, "at": (NOW - timedelta(days=30)).isoformat(), "ran": True}
    wait = clear_wait("critical")
    assert clear_held_back(ran, FIRED_AT, NOW, records_only=False, wait=wait)
    assert not clear_held_back(ran, EARLIER, NOW, records_only=False, wait=wait)  # another alert: its own clear
    assert not clear_held_back({**ran, "ran": "yes"}, FIRED_AT, NOW, records_only=False, wait=wait)  # not a mark this writes


class _Unreadable:
    def get(self, key, default=None):
        raise RuntimeError("down")


def test_a_memory_that_cant_be_read_has_nothing_open():
    assert open_burn_alerts(_Unreadable()) == {}  # type: ignore[arg-type]
    assert open_burn_alerts(object()) == {}  # type: ignore[arg-type]  # not a memory at all
    assert recorded_open_burns(_Unreadable()) == {}  # type: ignore[arg-type]


def test_record_only_reads_the_real_set_until_it_has_its_own():
    real = {"slo-1": {"high": {"fired_at": FIRED_AT}}}
    assert recorded_open_burns(_Memory({OPEN_BURN_ALERTS: real})) == real  # type: ignore[arg-type]
    own = {"slo-2": {"critical": {"fired_at": EARLIER}}}
    assert recorded_open_burns(_Memory({OPEN_BURN_ALERTS: real, RECORDED_OPEN_BURN_ALERTS: own})) == own  # type: ignore[arg-type]
    assert recorded_open_burns(_Memory({OPEN_BURN_ALERTS: real, RECORDED_OPEN_BURN_ALERTS: {}})) == {}  # type: ignore[arg-type]
    assert RECORDED_OPEN_BURN_ALERTS == "would_have:open_burn_alerts"
