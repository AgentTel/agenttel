"""The burn-alert events: their names and what they carry, and which burn alerts are open
(platform/slo/burn_events.py).

Plain tests: no database. Reading the open alerts from storage is tests/test_slo_open_burn_alert_keys.py.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.reactive import (
    REACTIVE_EVENT_POLICIES,
    EventReactivity,
    ReactiveEventHandler,
)
from agenttel_server.models.events import AgentEvent, EventType, all_event_types
from agenttel_server.platform.slo.burn_events import (
    BURN_AGENT,
    BURN_CLEARED_PREFIX,
    LAST_QUIET_AT,
    OPEN_BURN_ALERTS,
    QUIET_SECONDS,
    BurnAlertFired,
    BurnCleared,
    _read_clears,
    _read_open,
    burn_alert_fired_data,
    burn_cleared_data,
    burn_cleared_stamp,
    clear_decided,
    clear_times,
    open_alert_list,
    open_alerts,
    outage_key,
    still_open_since,
)

FIRED_AT = "2030-01-01T00:00:00+00:00"
EARLIER = "2029-12-31T00:00:00+00:00"
DECIDED_AT = "2030-01-01T06:00:00+00:00"


def _fired(**overrides: object) -> BurnAlertFired:
    args: dict = {
        "tenant_id": "t1",
        "slo_id": "slo-1",
        "slo_name": "checkout availability",
        "service": "checkout",
        "operation": "POST /pay",
        "slo_type": "availability",
        "severity": "critical",
        "long_window_hours": 1,
        "short_window_minutes": 5,
        "long_burn_rate": 15,
        "short_burn_rate": 16.5,
        "burn_rate": 15,
        "budget_remaining": 0.62,
        "projected_exhaustion_hours": 41.3,
        "fired_at": "2030-01-01T00:00:00+00:00",
    }
    return burn_alert_fired_data(**{**args, **overrides})


def _cleared(**overrides: object) -> BurnCleared:
    args: dict = {
        "tenant_id": "t1",
        "slo_id": "slo-1",
        "slo_name": "checkout availability",
        "service": "checkout",
        "operation": "POST /pay",
        "slo_type": "availability",
        "severity": "critical",
        "reason": "stopped_firing",
        "budget_remaining": 0.55,
        "fired_at": "2030-01-01T00:00:00+00:00",
        "cleared_at": "2030-01-01T02:00:00+00:00",
        "ends_outage": True,
    }
    return burn_cleared_data(**{**args, **overrides})


def test_event_names() -> None:
    assert EventType.SLO_BURN_ALERT_FIRED.value == "slo.burn_alert_fired"
    assert EventType.SLO_BURN_CLEARED.value == "slo.burn_cleared"
    # Core events: the event bridge forwards them with the rest.
    assert EventType.SLO_BURN_ALERT_FIRED in all_event_types()
    assert EventType.SLO_BURN_CLEARED in all_event_types()


def test_subscribers_act_on_them_at_once() -> None:
    for event_type in (EventType.SLO_BURN_ALERT_FIRED, EventType.SLO_BURN_CLEARED):
        assert REACTIVE_EVENT_POLICIES[event_type].reactivity == EventReactivity.REACTIVE


async def _reacted_to(event_type: EventType, events: list[dict]) -> list[dict]:
    """What a subscriber's reactive action was handed, of ``events`` published one after another."""
    handler = ReactiveEventHandler()
    handler.id = "subscriber"
    handler.__init_reactive__()
    action = AsyncMock()
    handler._register_reactive_action(event_type, action)
    wrapped = handler._wrap_subscription_reactive(event_type, AsyncMock())
    with patch("agenttel_server.config.settings") as settings:
        settings.reactive_events_enabled = True
        for data in events:
            await wrapped(AgentEvent(event_type=event_type, source_agent=BURN_AGENT, data=dict(data)))
        await asyncio.gather(*handler._reactive_tasks)
    return [call.args[0].data for call in action.call_args_list]


@pytest.mark.parametrize("event_type, events", [
    # One clear of two alerts on a service, back to back: the last one ends its outage.
    (EventType.SLO_BURN_CLEARED, [_cleared(severity="critical", ends_outage=False), _cleared(severity="high")]),
    # High becoming critical on the same service, then another SLO there.
    (EventType.SLO_BURN_ALERT_FIRED, [_fired(severity="high"), _fired(), _fired(slo_id="slo-2", operation="GET /cart")]),
])
async def test_a_subscriber_acts_on_every_burn_event_none_held_back_by_its_service(event_type, events) -> None:
    assert await _reacted_to(event_type, events) == events


async def test_a_second_outage_on_a_service_reaches_a_subscriber_too() -> None:
    first = _cleared(cleared_at="2030-01-01T02:00:00+00:00")
    second = _cleared(fired_at="2030-01-01T02:01:00+00:00", cleared_at="2030-01-01T02:07:00+00:00")
    assert [data["ends_outage"] for data in await _reacted_to(EventType.SLO_BURN_CLEARED, [first, second])] == [True, True]


def test_the_dedup_key_is_the_outage_on_a_service() -> None:
    assert outage_key("t1", "checkout") == "t1:checkout"


def test_every_alert_on_a_service_shares_its_outages_key() -> None:
    assert _fired()["dedup_key"] == _cleared()["dedup_key"] == "t1:checkout"
    # high becoming critical, another SLO, another severity: the same outage
    assert _fired(severity="high")["dedup_key"] == _fired(slo_id="slo-2", operation="GET /cart")["dedup_key"] == "t1:checkout"
    assert _fired(service="search")["dedup_key"] != _cleared()["dedup_key"]
    assert _fired(tenant_id="t2")["dedup_key"] != _cleared()["dedup_key"]


def test_fired_data() -> None:
    data = _fired()
    assert data == {
        "slo_id": "slo-1",
        "slo_name": "checkout availability",
        "service": "checkout",
        "operation": "POST /pay",
        "slo_type": "availability",
        "severity": "critical",
        "long_window_hours": 1.0,
        "short_window_minutes": 5.0,
        "long_burn_rate": 15.0,
        "short_burn_rate": 16.5,
        "burn_rate": 15.0,
        "budget_remaining": 0.62,
        "projected_exhaustion_hours": 41.3,
        "fired_at": "2030-01-01T00:00:00+00:00",
        "link": "/slos/slo-1",
        "dedup_key": "t1:checkout",
    }


def test_fired_data_without_last_hour_or_operation() -> None:
    data = _fired(burn_rate=None, operation=None, projected_exhaustion_hours=None)
    assert data["burn_rate"] is None
    assert data["operation"] == ""
    assert data["projected_exhaustion_hours"] is None


def test_cleared_data() -> None:
    data = _cleared()
    assert data == {
        "slo_id": "slo-1",
        "slo_name": "checkout availability",
        "service": "checkout",
        "operation": "POST /pay",
        "slo_type": "availability",
        "severity": "critical",
        "reason": "stopped_firing",
        "budget_remaining": 0.55,
        "fired_at": "2030-01-01T00:00:00+00:00",
        "cleared_at": "2030-01-01T02:00:00+00:00",
        "link": "/slos/slo-1",
        "dedup_key": "t1:checkout",
        "ends_outage": True,
    }


def test_cleared_data_for_a_removed_slo() -> None:
    data = _cleared(reason="slo_removed", budget_remaining=None, operation="")
    assert data["reason"] == "slo_removed"
    assert data["budget_remaining"] is None
    assert data["operation"] == ""


def test_the_open_alerts_live_under_the_slo_agents_keys() -> None:
    assert BURN_AGENT == "slo-agent"
    assert OPEN_BURN_ALERTS == "open_burn_alerts"
    assert burn_cleared_stamp("slo-1", "high") == "burn_cleared_slo-1_high"
    assert burn_cleared_stamp("slo-1", "high").startswith(BURN_CLEARED_PREFIX)


def test_a_stamp_is_a_decided_clear_only_of_the_alert_it_names() -> None:
    stamp = {"fired_at": FIRED_AT, "at": DECIDED_AT}
    assert clear_decided(stamp, FIRED_AT)
    assert not clear_decided(stamp, EARLIER)
    assert not clear_decided(None, FIRED_AT)
    assert not clear_decided(FIRED_AT, FIRED_AT)  # not a stamp the agent writes
    assert clear_decided({"fired_at": None, "at": DECIDED_AT}, "")  # one kept without its time, held the same


def _stamps(values: dict):
    return values.get


def test_an_open_alert_firing_again_carries_its_first_time() -> None:
    opened = {"slo-1": {"high": {"fired_at": FIRED_AT}}}
    assert still_open_since(opened, "slo-1", "high", _stamps({})) == FIRED_AT
    assert still_open_since(opened, "slo-1", "critical", _stamps({})) == ""
    assert still_open_since(opened, "slo-2", "high", _stamps({})) == ""


def test_an_alert_whose_clear_was_decided_opens_anew() -> None:
    opened = {"slo-1": {"high": {"fired_at": FIRED_AT}}}
    stamp = burn_cleared_stamp("slo-1", "high")
    assert still_open_since(opened, "slo-1", "high", _stamps({stamp: {"fired_at": FIRED_AT, "at": DECIDED_AT}})) == ""
    # An earlier alert's clear
    assert still_open_since(
        opened, "slo-1", "high", _stamps({stamp: {"fired_at": EARLIER, "at": DECIDED_AT}}),
    ) == FIRED_AT


def test_an_open_alert_kept_without_its_time_counts_as_none() -> None:
    assert still_open_since({"slo-1": {"high": {"fired_at": None}}}, "slo-1", "high", _stamps({})) == ""


def test_a_clear_stamp_that_cant_be_read_is_no_clear_decided() -> None:
    def unreadable(key: str) -> object:
        raise RuntimeError("down")

    assert still_open_since({"slo-1": {"high": {"fired_at": FIRED_AT}}}, "slo-1", "high", unreadable) == FIRED_AT


def test_what_isnt_an_open_alert_is_left_out() -> None:
    value = {"slo-1": {"high": {"fired_at": FIRED_AT}, "x": "y"}, "slo-2": "no"}
    assert open_alerts(value) == {"slo-1": {"high": {"fired_at": FIRED_AT}}}
    assert open_alerts(["no"]) == {}
    assert open_alerts(None) == {}


def _open(value: object, stamps: dict) -> set[tuple[str, str]] | None:
    """The (SLO, severity) of each alert ``open_alert_list`` lists; None when it can't read them."""
    alerts = open_alert_list("t1", value, stamps)
    return None if alerts is None else {(a["slo_id"], a["severity"]) for a in alerts}


def test_an_open_alert_has_its_outage_slo_service_operation_type_severity_and_time() -> None:
    value = {
        "a": {"high": {"fired_at": FIRED_AT, "slo_name": "pay", "service": "checkout", "operation": "POST /pay",
                       "slo_type": "availability", QUIET_SECONDS: 60.0}},
        "b": {"critical": {"fired_at": EARLIER, "service": "checkout"}},  # saved without the rest
    }
    assert open_alert_list("t1", value, {}) == [
        {"dedup_key": "t1:checkout", "slo_id": "b", "slo_name": "", "service": "checkout", "operation": "",
         "slo_type": "", "severity": "critical", "fired_at": EARLIER, "link": "/slos/b",
         "quiet_seconds": None},
        {"dedup_key": "t1:checkout", "slo_id": "a", "slo_name": "pay", "service": "checkout", "operation": "POST /pay",
         "slo_type": "availability", "severity": "high", "fired_at": FIRED_AT, "link": "/slos/a",
         "quiet_seconds": 60.0},
    ]


@pytest.mark.parametrize("stored", ["60", None, True, [], float("nan"), float("inf")])
def test_a_quiet_time_that_isnt_a_number_reads_as_none(stored: object) -> None:
    [alert] = open_alert_list("t1", {"a": {"high": {"fired_at": FIRED_AT, QUIET_SECONDS: stored}}}, {}) or []
    assert alert["quiet_seconds"] is None


def test_the_quiet_time_reads_the_same_beside_an_alert_whose_clear_was_decided() -> None:
    value = {"a": {"critical": {"fired_at": FIRED_AT, QUIET_SECONDS: 300.0},
                   "high": {"fired_at": FIRED_AT, QUIET_SECONDS: 120.0}}}
    stamps = {burn_cleared_stamp("a", "critical"): {"fired_at": FIRED_AT, "at": DECIDED_AT}}
    alerts = open_alert_list("t1", value, stamps) or []
    assert [(a["severity"], a["quiet_seconds"]) for a in alerts] == [("high", 120.0)]


def test_the_open_alerts_are_those_whose_clear_wasnt_decided() -> None:
    value = {
        "a": {"critical": {"fired_at": FIRED_AT}, "high": {"fired_at": FIRED_AT}},
        "b": {"medium": {"fired_at": FIRED_AT}},
    }
    stamps = {
        burn_cleared_stamp("a", "high"): {"fired_at": FIRED_AT, "at": DECIDED_AT},  # decided, not ran yet
        burn_cleared_stamp("b", "medium"): {"fired_at": FIRED_AT, "at": DECIDED_AT, "ran": True},
    }
    assert _open(value, stamps) == {("a", "critical")}
    assert _open(value, {}) == {("a", "critical"), ("a", "high"), ("b", "medium")}


def test_a_clear_decided_for_an_earlier_alert_leaves_the_new_one_open() -> None:
    value = {"a": {"high": {"fired_at": FIRED_AT}}}
    stamps = {burn_cleared_stamp("a", "high"): {"fired_at": EARLIER, "at": DECIDED_AT, "ran": True}}
    assert _open(value, stamps) == {("a", "high")}


def test_an_alert_kept_without_its_time_is_open_until_its_clear_is_decided() -> None:
    value = {"a": {"high": {"fired_at": None}}}
    assert _open(value, {}) == {("a", "high")}
    decided = {burn_cleared_stamp("a", "high"): {"fired_at": None, "at": DECIDED_AT}}
    assert _open(value, decided) == set()


def test_nothing_stored_is_nothing_open() -> None:
    assert _open(None, {}) == set()
    assert _open({}, {}) == set()


def test_open_alerts_that_arent_a_mapping_cant_be_read() -> None:
    for value in ([], "x", 3):
        assert _open(value, {}) is None


def test_damaged_entries_are_left_out_and_other_fields_dont_count() -> None:
    value = {
        "bad": "no",
        "a": {"high": "x", "critical": {"fired_at": FIRED_AT, QUIET_SECONDS: 60.0, LAST_QUIET_AT: DECIDED_AT, "other": 1}},
    }
    assert _open(value, {}) == {("a", "critical")}


def test_a_stamp_that_isnt_one_holds_nothing() -> None:
    value = {"a": {"critical": {"fired_at": FIRED_AT}}}
    assert _open(value, {burn_cleared_stamp("a", "critical"): FIRED_AT}) == {("a", "critical")}


class _Load:
    """storage.load_agent_memory_prefix stood in for: answers in turn, records each call."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, str]] = []

    async def __call__(self, agent_id: str, tenant_id: str, prefix: str) -> object:
        self.calls.append((agent_id, tenant_id, prefix))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _listed(slo_id: str, severity: str) -> dict:
    return {OPEN_BURN_ALERTS: {slo_id: {severity: {"fired_at": FIRED_AT, "service": "checkout"}}}}


def _keys(alerts: list | None) -> set[tuple[str, str]] | None:
    return None if alerts is None else {(a["slo_id"], a["severity"]) for a in alerts}


def test_the_open_alerts_are_read_before_the_clear_stamps() -> None:
    load = _Load(_listed("a", "critical"), {})
    assert _keys(asyncio.run(_read_open("t1", load))) == {("a", "critical")}  # type: ignore[arg-type]
    assert load.calls == [("slo-agent", "t1", "open_burn_alerts"), ("slo-agent", "t1", "burn_cleared_")]


def test_a_clear_decided_between_the_two_reads_leaves_its_key_out() -> None:
    stamp = {burn_cleared_stamp("a", "critical"): {"fired_at": FIRED_AT, "at": DECIDED_AT}}
    assert asyncio.run(_read_open("t1", _Load(_listed("a", "critical"), stamp))) == []  # type: ignore[arg-type]


def test_a_clear_taken_back_between_the_two_reads_lists_its_key() -> None:
    taken_back = {burn_cleared_stamp("a", "critical"): None}
    load = _Load(_listed("a", "critical"), taken_back)
    assert _keys(asyncio.run(_read_open("t1", load))) == {("a", "critical")}  # type: ignore[arg-type]


def test_a_read_that_fails_is_none() -> None:
    assert asyncio.run(_read_open("t1", _Load(TimeoutError("pool timeout")))) is None  # type: ignore[arg-type]
    assert asyncio.run(_read_open("t1", _Load(_listed("a", "high"), TimeoutError("x")))) is None  # type: ignore[arg-type]
    assert asyncio.run(_read_open("t1", _Load(["not", "a", "mapping"], {}))) is None  # type: ignore[arg-type]


def test_a_clear_gives_its_alert_and_its_time() -> None:
    stamps = {
        burn_cleared_stamp("slo_with_underscores", "high"): {"fired_at": FIRED_AT, "at": DECIDED_AT, "ran": True},
        burn_cleared_stamp("b", "critical"): {"fired_at": FIRED_AT, "at": EARLIER},
    }
    assert clear_times(stamps) == [
        {"slo_id": "b", "severity": "critical", "fired_at": FIRED_AT, "cleared_at": EARLIER},
        {"slo_id": "slo_with_underscores", "severity": "high", "fired_at": FIRED_AT, "cleared_at": DECIDED_AT},
    ]


def test_what_isnt_a_clear_has_no_time() -> None:
    stamps = {
        burn_cleared_stamp("a", "high"): None,  # taken back
        burn_cleared_stamp("b", "high"): "2030-01-01T00:00:00+00:00",  # not a clear's shape
        burn_cleared_stamp("c", "high"): {"fired_at": FIRED_AT},  # no time
        "something_else": {"fired_at": FIRED_AT, "at": DECIDED_AT},
    }
    assert clear_times(stamps) == []


def test_the_clears_are_read_once_and_a_failed_read_is_none() -> None:
    load = _Load({burn_cleared_stamp("a", "critical"): {"fired_at": FIRED_AT, "at": DECIDED_AT}})
    assert asyncio.run(_read_clears("t1", load)) == [  # type: ignore[arg-type]
        {"slo_id": "a", "severity": "critical", "fired_at": FIRED_AT, "cleared_at": DECIDED_AT},
    ]
    assert load.calls == [("slo-agent", "t1", "burn_cleared_")]
    assert asyncio.run(_read_clears("t1", _Load(TimeoutError("pool timeout")))) is None  # type: ignore[arg-type]
