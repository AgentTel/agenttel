"""How long an open burn alert waits before it clears, and what moves the wait.

    clear_wait ──▶ the severity's shortest short window: critical 5 min, high 30 min, medium 2 h, the same figure
                   for the measured quiet time before a clear and for deciding again a clear that never ran
    a measured quiet run ──────────▶ quiet_seconds += the time since last_quiet_at, when it's set; last_quiet_at = now
                                     (burn_quiet_marks, note_quiet_time)
    a run that measures a burn ────▶ both dropped: the wait starts again
    no data, not measured ─────────▶ last_quiet_at dropped, quiet_seconds kept: neither counts nor starts again
    observe() raises or is ────────▶ before the waits moved: as not measured, and the same error is raised; after:
    cancelled                        as measured
    a measured quiet run that brings quiet_seconds to the wait ──▶ that severity clears (cleared_burn_alerts),
                                                                 with every more severe open one or after it
    acting again after record-only ──▶ the real waits start again, and the clears recorded for alerts still open go
                                       (forget_recorded_open_burns)

The runs below go through the agent's own clear step (SloAgent._burn_alert_clears), run after run, and those that
fail through observe() itself, with its reads stood in for.

Plain tests: no database. The agent's memory is stood in for by a dict.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable, Collection
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import NamedTuple

from agenttel_server.agents.slo import agent as slo_agent
from agenttel_server.agents.slo.agent import SloAgent, burn_quiet_marks, cleared_burn_alerts
from agenttel_server.agents.slo.handlers import (
    RECORDED_OPEN_BURN_ALERTS,
    QuietMark,
    _remember_open_burns,
    forget_recorded_open_burns,
    note_quiet_time,
    record_burn_alert_cleared,
)
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction, AgentConfig
from agenttel_server.models.slo import BurnWindow, SloBudget
from agenttel_server.platform.slo.burn_events import (
    LAST_QUIET_AT,
    OPEN_BURN_ALERTS,
    QUIET_SECONDS,
    burn_cleared_stamp,
)
from agenttel_server.platform.slo.measure import ALERT_WINDOWS, SloStatus, burn_quiet, clear_wait
from agenttel_server.platform.slo.windows import burn_rows
from agenttel_server.platform.storage import storage
from tests.test_slo_burn_lifecycle import (  # noqa: F401 — shared helpers and a fixture
    _cleared,
    _clears,
    _cycle,
    _fired_once,
    _measured_as,
    _wait_out,
    published,
)


class _Counts(NamedTuple):
    total: float
    bad: float


def test_the_wait_is_the_severitys_shortest_short_window():
    assert clear_wait("critical") == timedelta(minutes=5)
    assert clear_wait("high") == timedelta(minutes=30)
    assert clear_wait("medium") == timedelta(hours=2)  # the shorter of medium's two rows
    for severity in {row.severity for row in ALERT_WINDOWS}:
        assert clear_wait(severity) == min(row.short for row in ALERT_WINDOWS if row.severity == severity)


def test_a_severity_not_in_the_table_waits_the_longest():
    assert clear_wait("x") == timedelta(hours=2)


# --- whether a run reads an open severity's rows quiet (burn_quiet) ------------------------------------------


def _rows(rate: float | None = 0.5, **by_severity: tuple[float | None, float | None]) -> list[BurnWindow]:
    """The alert table's rows, each burning ``rate`` in both windows, or (long, short) for a severity named."""
    return [
        BurnWindow(
            severity=w.severity, long_window_hours=w.long.total_seconds() / 3600,
            short_window_minutes=w.short.total_seconds() / 60, threshold=w.threshold, budget_consumed_pct=0.0,
            long_burn_rate=by_severity.get(w.severity, (rate, rate))[0],
            short_burn_rate=by_severity.get(w.severity, (rate, rate))[1], firing=False,
        )
        for w in ALERT_WINDOWS
    ]


def _medium(one: tuple[float | None, float | None], other: tuple[float | None, float | None]) -> list[BurnWindow]:
    """Medium's two rows (24 h / 2 h, then 72 h / 6 h) burning as given, every other row quiet."""
    table, seen = _rows(), 0
    for i, row in enumerate(table):
        if row.severity == "medium":
            long_burn, short_burn = (one, other)[seen]
            table[i] = row.model_copy(update={"long_burn_rate": long_burn, "short_burn_rate": short_burn})
            seen += 1
    return table


def test_rows_read_quiet_burning_or_no_data():
    assert burn_quiet(_rows(), {"critical", "high", "medium"}) is True
    assert burn_quiet(_rows(critical=(0.5, None)), {"critical"}) is None  # a window with no requests
    assert burn_quiet(_rows(critical=(20.0, 20.0)), {"critical"}) is False  # over in both windows
    assert burn_quiet(_medium((20.0, 20.0), (None, None)), {"medium"}) is False  # one row burning wins
    assert burn_quiet(_medium((0.5, 0.5), (None, 0.5)), {"medium"}) is None
    assert burn_quiet(None, {"critical"}) is None  # no data in the SLO's window
    assert burn_quiet(_rows(critical=(None, None)), set()) is True


# --- the wait each run moves (burn_quiet_marks) and what clears (cleared_burn_alerts) ------------------------

FIRED_AT = "2030-01-01T00:00:00+00:00"
NOW = datetime(2030, 1, 1, 6, tzinfo=timezone.utc)


def _status(rows: list[BurnWindow] | None = None, alerts: list[dict] | None = None, has_data: bool = True) -> SloStatus:
    budget = SloBudget(slo_id="a", budget_remaining=0.4, burn_rate=0.5, has_data=has_data,
                       burn_windows=(rows if rows is not None else _rows()) if has_data else None)
    return SloStatus(budget=budget, alerts=alerts or [])


def _entry(counted: object = None, last: object = None) -> dict:
    """An open alert of SLO "a" that has counted ``counted`` seconds of measured quiet time, the last quiet run at
    ``last`` (None: absent)."""
    entry: dict = {"fired_at": FIRED_AT, "slo_name": "a", "service": "checkout", "operation": "POST /pay",
                   "slo_type": "availability"}
    if counted is not None:
        entry[QUIET_SECONDS] = counted
    if last is not None:
        entry[LAST_QUIET_AT] = last
    return entry


def _ago(**delta: float) -> str:
    return (NOW - timedelta(**delta)).isoformat()


def _opened(**severities: dict) -> dict:
    return {"a": severities}


FIRING = [{"severity": "high", "long_window_hours": 6}]
QUIET = {"a": _status()}
NO_DATA = {"a": _status(has_data=False)}  # no requests in the SLO's window
UNMEASURED: dict = {}  # not measured this run: the store down, or its read failed
NO_SHORT = {"a": _status(_rows(critical=(0.5, None)))}  # critical's 5 minutes had no requests
BURNING = {"a": _status(alerts=FIRING)}  # a row of the SLO fires
OVER = {"a": _status(_rows(critical=(20.0, 20.0)))}  # critical's row over its threshold, though it doesn't fire


def _mark(severity: str, seen: tuple, counted: float | None, last: str | None, restarts: bool = False) -> QuietMark:
    return QuietMark("a", severity, FIRED_AT, seen, counted, last, restarts)


def test_the_first_quiet_run_of_a_stretch_counts_nothing_and_notes_itself():
    assert burn_quiet_marks(_opened(critical=_entry()), {"a"}, QUIET, NOW) == [
        _mark("critical", (None, None), 0.0, NOW.isoformat()),
    ]
    after_no_data = _opened(critical=_entry(60.0))  # counted a minute, then a run without data
    assert burn_quiet_marks(after_no_data, {"a"}, QUIET, NOW) == [
        _mark("critical", (60.0, None), 60.0, NOW.isoformat()),
    ]


def test_a_quiet_run_after_a_quiet_run_counts_the_time_between():
    last = _ago(minutes=2)
    assert burn_quiet_marks(_opened(critical=_entry(60.0, last)), {"a"}, QUIET, NOW) == [
        _mark("critical", (60.0, last), 180.0, NOW.isoformat()),
    ]


def test_a_run_that_measures_a_burn_drops_both():
    last = _ago(minutes=1)
    for statuses in (BURNING, OVER):
        assert burn_quiet_marks(_opened(critical=_entry(240.0, last)), {"a"}, statuses, NOW) == [
            _mark("critical", (240.0, last), None, None, restarts=True),
        ]
        assert burn_quiet_marks(_opened(critical=_entry(240.0)), {"a"}, statuses, NOW) == [
            _mark("critical", (240.0, None), None, None, restarts=True),
        ]
        assert burn_quiet_marks(_opened(critical=_entry()), {"a"}, statuses, NOW) == []  # nothing to change


def test_no_data_or_no_measure_drops_the_last_quiet_run_and_keeps_the_count():
    last = _ago(minutes=1)
    for statuses in (NO_DATA, UNMEASURED, NO_SHORT):
        assert burn_quiet_marks(_opened(critical=_entry(240.0, last)), {"a"}, statuses, NOW) == [
            _mark("critical", (240.0, last), None, None),  # the count is left as it is
        ]
        assert burn_quiet_marks(_opened(critical=_entry(240.0)), {"a"}, statuses, NOW) == []
        assert burn_quiet_marks(_opened(critical=_entry()), {"a"}, statuses, NOW) == []


def test_a_last_quiet_run_ahead_of_the_clock_or_unreadable_counts_nothing():
    for last in (_ago(minutes=-5), "not a time"):
        assert burn_quiet_marks(_opened(critical=_entry(60.0, last)), {"a"}, QUIET, NOW) == [
            _mark("critical", (60.0, last), 60.0, NOW.isoformat()),
        ]
    for counted in ("lots", -5.0, True, float("nan")):  # a count that can't be read is none
        assert burn_quiet_marks(_opened(critical=_entry(counted)), {"a"}, QUIET, NOW) == [
            _mark("critical", (counted, None), 0.0, NOW.isoformat()),
        ]


def test_a_removed_slo_has_no_wait():
    assert burn_quiet_marks(_opened(critical=_entry(60.0, _ago(minutes=1))), set(), {}, NOW) == []


def test_each_severity_reads_its_own_rows():
    last = _ago(minutes=1)
    marks = burn_quiet_marks(_opened(critical=_entry(0.0, last), high=_entry(0.0, last)), {"a"}, NO_SHORT, NOW)
    assert marks == [_mark("critical", (0.0, last), None, None), _mark("high", (0.0, last), 60.0, NOW.isoformat())]


def _severities(cleared: list[dict]) -> list[str]:
    return [one["severity"] for entry in cleared for one in entry["severities"]]


def test_a_severity_clears_on_the_measured_quiet_run_that_brings_its_count_to_the_wait():
    wait = clear_wait("critical").total_seconds()
    counted = _opened(critical=_entry(wait - 60.0, _ago(minutes=1)))
    [entry] = cleared_burn_alerts(counted, {"a"}, QUIET, {}, now=NOW)
    assert (entry["reason"], _severities([entry])) == ("stopped_firing", ["critical"])
    assert cleared_burn_alerts(_opened(critical=_entry(wait)), {"a"}, QUIET, {}, now=NOW) != []

    almost = _opened(critical=_entry(wait - 61.0, _ago(minutes=1)))
    assert cleared_burn_alerts(almost, {"a"}, QUIET, {}, now=NOW) == []
    no_last = _opened(critical=_entry(wait - 1.0))  # the run before had no data: nothing since it counts
    assert cleared_burn_alerts(no_last, {"a"}, QUIET, {}, now=NOW) == []
    assert cleared_burn_alerts(_opened(critical=_entry()), {"a"}, QUIET, {}, now=NOW) == []


def test_nothing_clears_while_burning_or_without_data_whatever_the_count():
    counted = _opened(critical=_entry(86400.0, _ago(minutes=1)))
    for statuses in (BURNING, OVER, NO_DATA, UNMEASURED, NO_SHORT):
        assert cleared_burn_alerts(counted, {"a"}, statuses, {}, now=NOW) == []


def test_each_severity_waits_its_own_window():
    ten_minutes, forty_minutes = _entry(600.0), _entry(2400.0)
    both = _opened(critical=ten_minutes, high=ten_minutes)
    assert _severities(cleared_burn_alerts(both, {"a"}, QUIET, {}, now=NOW)) == ["critical"]

    high_and_medium = _opened(high=forty_minutes, medium=forty_minutes)
    assert _severities(cleared_burn_alerts(high_and_medium, {"a"}, QUIET, {}, now=NOW)) == ["high"]


def test_a_severity_never_clears_before_a_more_severe_open_one():
    """After an escalation, high's count reached its wait but critical's rows burn without firing, or have no
    requests in their 5 minutes: high stays open with critical, whose stamp would hold back a high burn that
    returned."""
    hour = _entry(3600.0)
    escalated = _opened(critical=hour, high=hour)
    for statuses in (OVER, NO_SHORT):
        assert cleared_burn_alerts(escalated, {"a"}, statuses, {}, now=NOW) == []
    not_counted_yet = _opened(critical=_entry(), high=hour)
    assert cleared_burn_alerts(not_counted_yet, {"a"}, QUIET, {}, now=NOW) == []

    assert _severities(cleared_burn_alerts(escalated, {"a"}, QUIET, {}, now=NOW)) == ["critical", "high"]
    medium_burning = {"a": _status(_medium((20.0, 20.0), (0.5, 0.5)))}  # a less severe one never holds it
    assert _severities(cleared_burn_alerts(
        _opened(high=hour, medium=hour), {"a"}, medium_burning, {}, now=NOW,
    )) == ["high"]


def test_a_removed_slo_clears_every_severity_at_once():
    [entry] = cleared_burn_alerts(_opened(critical=_entry(), medium=_entry()), set(), {}, {}, now=NOW)
    assert (entry["reason"], _severities([entry])) == ("slo_removed", ["critical", "medium"])


# --- run after run, through the agent's clear step ---------------------------------------------------------


class _SavingMemory:
    """AgentMemory's write order: the copy changes, then the save, which raises for a key in ``down``."""

    def __init__(self, values: dict | None = None, down: Collection[str] = ()) -> None:
        self.values, self.down, self.unsaved = dict(values or {}), set(down), set()
        self.writes: list[str] = []

    def get(self, key, default=None):
        return copy.deepcopy(self.values.get(key, default))

    async def set(self, key, value):
        self.values[key] = value
        if key in self.down:
            raise RuntimeError("down")
        self.writes.append(key)

    def set_sync(self, key, value):
        self.values[key] = value
        self.unsaved.add(key)


T0 = datetime(2030, 1, 1, 6, tzinfo=timezone.utc)


class _Runs:
    """An agent with SLO "a"'s ``severities`` open since FIRED_AT, whose clear step (``_burn_alert_clears``, as
    observe() calls it) runs at T0 plus the minutes given. ``down``: keys whose saves fail."""

    def __init__(self, *severities: str, records_only: bool = False, down: Collection[str] = ()) -> None:
        self.memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(**{s: _entry() for s in severities})}, down)
        self.agent = SloAgent()
        self.agent.memory = self.memory  # type: ignore[assignment]
        if records_only:
            self.agent.config = AgentConfig(policy="record-only")

    def at(self, minutes: float, statuses: dict) -> list[str]:
        """The severities this run clears."""
        now = T0 + timedelta(minutes=minutes)
        return _severities(asyncio.run(self.agent._burn_alert_clears(now, statuses, {}, {"a"})))

    def wait(self, severity: str = "critical", key: str = OPEN_BURN_ALERTS) -> tuple[object, object]:
        """The open alert's wait as kept: (quiet_seconds, last_quiet_at)."""
        entry = self.memory.values[key]["a"][severity]
        return entry.get(QUIET_SECONDS), entry.get(LAST_QUIET_AT)


def _at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat()


def test_no_data_time_never_counts_toward_the_wait():
    """Medium (2 h): one quiet run, two hours of runs with no requests, then a quiet run. Wall-clock time from the
    first quiet run is past the wait, but no measured quiet time has been counted: no clear until measured quiet
    runs have counted two hours."""
    runs = _Runs("medium")
    assert runs.at(0, QUIET) == []
    for minute in range(1, 121):
        assert runs.at(minute, NO_DATA) == []
    assert runs.at(121, QUIET) == []
    assert runs.wait("medium") == (0.0, _at(121))
    for minute in range(131, 241, 10):
        assert runs.at(minute, QUIET) == []
    assert runs.at(241, QUIET) == ["medium"]


def test_a_run_without_a_measure_neither_counts_nor_restarts_the_wait():
    """Critical (5 min): three measured quiet minutes, then a run with no requests, not measured, or with no
    requests in critical's own 5 minutes. The six minutes after it don't count, and the three before it still do."""
    for gap in (NO_DATA, UNMEASURED, NO_SHORT):
        runs = _Runs("critical")
        assert runs.at(0, QUIET) == [] and runs.at(3, QUIET) == []
        assert runs.at(4, gap) == []
        assert runs.wait() == (180.0, None)
        assert runs.at(10, QUIET) == []
        assert runs.wait() == (180.0, _at(10))
        assert runs.at(11, QUIET) == []
        assert runs.at(12, QUIET) == ["critical"]  # 3 + 2 measured quiet minutes


def test_downtime_between_two_measured_quiet_runs_counts():
    """High (30 min): no run between two measured quiet runs said otherwise, so the time between them counts,
    however long the agent was down. A run with no data before the first one still counts nothing."""
    runs = _Runs("high")
    assert runs.at(0, QUIET) == [] and runs.at(1, NO_DATA) == []
    assert runs.at(40, QUIET) == []  # the first measured quiet run since the run with no data
    assert runs.at(70, QUIET) == ["high"]  # the agent was down for 30 minutes in between


def test_a_burn_restarts_the_wait():
    """A row of the SLO fires, or critical's rows are measured over their threshold in both windows: the counted
    time and the last quiet run go, and the wait starts again on the next measured quiet run."""
    for burn in (BURNING, OVER):
        runs = _Runs("critical")
        assert runs.at(0, QUIET) == [] and runs.at(4, QUIET) == []
        assert runs.wait() == (240.0, _at(4))
        assert runs.at(4.5, burn) == []
        assert runs.wait() == (None, None)
        assert runs.at(5, QUIET) == [] and runs.at(9, QUIET) == []
        assert runs.at(10, QUIET) == ["critical"]


def _measured(counts: Callable[[timedelta], tuple[float, float]], held: timedelta | None = None) -> dict:
    """SLO "a", at 99.9%, as a run reads it with these (requests, bad) in each window, over ``held`` of history (None:
    every window is held)."""
    windows = {one for w in ALERT_WINDOWS for one in (w.short, w.long)}
    read = burn_rows(
        {window: _Counts(*counts(window)) for window in windows}, 0.999, ALERT_WINDOWS,
        None if held is None else {window for window in windows if window <= held},
    )
    return {"a": _status([
        BurnWindow(
            severity=row.window.severity, long_window_hours=row.window.long.total_seconds() / 3600,
            short_window_minutes=row.window.short.total_seconds() / 60, threshold=row.window.threshold,
            budget_consumed_pct=0.0, long_burn_rate=row.long_burn, short_burn_rate=row.short_burn, firing=row.firing,
            covered=row.covered, enough_traffic=row.enough_traffic,
        )
        for row in read
    ], [{"severity": row.window.severity} for row in read if row.firing])}


def _clear_after(runs: _Runs, statuses: dict, *, until: int = 30) -> list[tuple[int, list[str]]]:
    """The minutes, from 0 to ``until``, whose run clears something, each clear taken out of the open alerts."""
    cleared = []
    for minute in range(until + 1):
        if severities := runs.at(minute, statuses):
            cleared.append((minute, severities))
            runs.memory.values[OPEN_BURN_ALERTS] = {}
    return cleared


def test_an_alert_on_a_route_left_with_one_bad_request_in_ten_clears_once_after_its_wait():
    """One bad request in 10 burns 100 times the budget's rate, in both windows, and could never have fired the alert:
    it clears once it has counted critical's 5 minutes, and only then."""
    assert _clear_after(_Runs("critical"), _measured(lambda window: (10, 1))) == [(5, ["critical"])]
    assert _clear_after(_Runs("critical"), _measured(lambda window: (50, 5))) == []  # enough to fire: still burning


def test_an_alert_on_a_route_that_fails_every_request_clears_while_they_are_too_few_to_fire_any_row():
    """One request every 5 minutes, and it fails. With 5 hours of history only critical's row holds its long window,
    and one bad request in its 5 minutes couldn't fire it: its clear is the fire rule's opposite. Once 6 hours are
    held, the high row has 6 bad requests in its 30 minutes: it fires, and nothing clears."""
    def failing(window: timedelta) -> tuple[float, float]:
        return (window / timedelta(minutes=5),) * 2

    assert _clear_after(_Runs("critical"), _measured(failing, timedelta(hours=5))) == [(5, ["critical"])]
    assert _clear_after(_Runs("critical"), _measured(failing, timedelta(hours=6))) == []


async def test_the_resolve_goes_out_once_on_a_route_left_with_one_bad_request_in_ten(
    heuristic_slo_agent, memory_telemetry_store, published, monkeypatch,  # noqa: F811 — the fixture
):
    """The agent's own runs: a real critical alert, then one bad request in 10 in every window."""
    agent = heuristic_slo_agent
    slo = await _fired_once(agent, memory_telemetry_store)
    left = _measured(lambda window: (10, 1))["a"]
    left.budget.slo_id = slo.id
    _measured_as(monkeypatch, lambda slos: {slo.id: left})

    assert _clears(await _cycle(agent)) == []  # the first quiet run starts the wait
    await _wait_out(agent, slo.id, "critical")
    [clear] = _clears(await _cycle(agent))
    assert _clears(await _cycle(agent)) == []

    assert clear.status == "executed"
    [event] = _cleared(published)
    assert (event.data["slo_id"], event.data["severity"], event.data["reason"]) == (slo.id, "critical", "stopped_firing")
    [notice] = [n for n in await storage.list_notifications(limit=None) if "stopped burning" in n.subject]
    assert notice.channel_type == "in_app"


def test_a_route_with_no_requests_in_the_short_window_still_reads_no_data():
    def stopped(window: timedelta) -> tuple[float, float]:
        return (0, 0) if window == timedelta(minutes=5) else (12, 12)

    assert _clear_after(_Runs("critical"), _measured(stopped, timedelta(hours=5))) == []


def test_a_fire_drops_the_wait():
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry(240.0, _at(4)))})
    fired = {"slo_id": "a", "severity": "critical", "fired_at": _at(5), "slo_name": "a", "service": "checkout",
             "operation": "POST /pay", "slo_type": "availability"}
    asyncio.run(_remember_open_burns(memory, [fired]))  # type: ignore[arg-type]
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == {k: v for k, v in fired.items() if k not in ("slo_id", "severity")}


def test_high_waits_for_critical_whose_no_data_run_counts_nothing():
    """After an escalation: high's measured quiet time reaches its 30 minutes while critical's rows burn without
    firing, then critical's 5 minutes have no requests. High clears only with critical, once critical has counted
    its own 5 measured quiet minutes."""
    runs = _Runs("critical", "high")
    for minute in (0, 10, 20, 28):
        assert runs.at(minute, OVER) == []  # critical never starts; high's rows are quiet and count
    assert runs.wait("critical") == (None, None) and runs.wait("high") == (1680.0, _at(28))
    assert runs.at(30, QUIET) == []  # high's count reached its wait: held for critical
    assert runs.at(31, NO_SHORT) == []
    assert runs.wait("critical") == (0.0, None)
    assert runs.at(35, QUIET) == []
    assert runs.at(40, QUIET) == ["critical", "high"]


def test_record_only_counts_the_wait_in_its_copy():
    runs = _Runs("critical", records_only=True)
    real = copy.deepcopy(runs.memory.values[OPEN_BURN_ALERTS])
    assert runs.at(0, QUIET) == [] and runs.at(3, QUIET) == [] and runs.at(4, NO_DATA) == []
    assert runs.wait(key=RECORDED_OPEN_BURN_ALERTS) == (180.0, None)
    assert runs.at(10, QUIET) == [] and runs.at(11, QUIET) == []
    assert runs.at(12, QUIET) == ["critical"]
    assert runs.memory.values[OPEN_BURN_ALERTS] == real  # as the acting agent left it
    assert OPEN_BURN_ALERTS not in runs.memory.writes


def test_a_wait_that_cant_be_saved_goes_on_in_the_process():
    """Storage refuses the open alerts: this process goes on counting with its copy, marked unsaved, and clears
    when its own count says so."""
    runs = _Runs("critical", down={OPEN_BURN_ALERTS})
    assert runs.at(0, QUIET) == [] and runs.at(3, QUIET) == [] and runs.at(4, NO_DATA) == []
    assert runs.at(10, QUIET) == [] and runs.at(11, QUIET) == []
    assert runs.at(12, QUIET) == ["critical"]
    assert runs.memory.writes == [] and runs.memory.unsaved == {OPEN_BURN_ALERTS}


def test_a_run_writes_only_what_changed():
    runs = _Runs("critical")
    runs.at(0, QUIET)
    runs.at(1, NO_DATA)
    assert runs.memory.writes == [OPEN_BURN_ALERTS, OPEN_BURN_ALERTS]
    runs.at(2, NO_DATA)
    runs.at(3, UNMEASURED)
    assert len(runs.memory.writes) == 2  # nothing left to drop


# --- runs that fail inside observe() --------------------------------------------------------------------------


class _Observing(_Runs):
    """``_Runs`` through the real observe(), its reads and writes stood in for: ``fails`` maps the name of a call
    it makes to the error that call raises."""

    def __init__(self, *severities: str, services: bool = True, **kwargs) -> None:
        super().__init__(*severities, **kwargs)
        self.fails: dict[str, BaseException] = {}
        self.services = services
        self.saved_budgets = 0

    def _step(self, name: str, value: object = None):
        async def call(*_args, **_kwargs):
            if name in self.fails:
                raise self.fails[name]
            if name == "save_slo_budget":
                self.saved_budgets += 1
            return value
        return call

    def observe(self, minutes: float, statuses: dict | None = None, **fails: BaseException) -> list[str]:
        """One observe() at T0 plus ``minutes`` that measures ``statuses``: what it found to clear."""
        self.fails = fails
        at = T0 + timedelta(minutes=minutes)

        class _Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return at

        slo = SimpleNamespace(
            id="a", name="a", service_name="checkout", operation_name="POST /pay", target=0.99, objective=0.99,
            slo_type=SimpleNamespace(value="availability"), statement="", statement_short="", window_days=30,
        )
        services = [SimpleNamespace(name="checkout", first_seen=None)] if self.services else []
        stand_ins = {
            "datetime": _Clock,
            "query_engine": SimpleNamespace(
                list_services=self._step("list_services", services), get_operations=None, get_operation_metrics=None,
            ),
            "gather_operation_metrics": self._step("gather_operation_metrics", []),
            "baseline_histories": self._step("baseline_histories", {}),
            "baseline_normals": self._step("baseline_normals", {}),
            "measure_slos": self._step("measure_slos", statuses or {}),
            "record_service_statuses": self._step("record_service_statuses"),
            "storage": SimpleNamespace(**{name: self._step(name, value) for name, value in {
                "list_slos": [slo], "list_removed_slos": [], "save_slo_budget": None, "get_all_slo_budgets": {},
                "mark_slo_budgets_stale": None, "list_incidents": [],
            }.items()}),
        }
        kept = {name: getattr(slo_agent, name) for name in stand_ins}
        for name, stand_in in stand_ins.items():
            setattr(slo_agent, name, stand_in)
        try:
            return _severities(asyncio.run(self.agent.observe()).get("cleared_burn_alerts", []))
        finally:
            for name, real in kept.items():
                setattr(slo_agent, name, real)

    def raises(self, minutes: float, statuses: dict | None = None, **fails: BaseException) -> None:
        """That observe() raises the very error its one failing call raised."""
        [error] = fails.values()
        try:
            self.observe(minutes, statuses, **fails)
        except BaseException as raised:
            assert raised is error, raised
        else:
            raise AssertionError("observe() didn't raise")


# The calls observe() makes before an SLO is measured, any of which can raise
BEFORE_MEASURING = ("list_services", "gather_operation_metrics", "baseline_histories", "list_slos", "measure_slos")
# And those after the waits moved
AFTER_MOVING = ("list_removed_slos", "save_slo_budget", "list_incidents")


def test_a_run_that_fails_before_it_measures_counts_as_one_without_a_measure():
    """Critical (5 min): quiet at 0 and 3, then a run fails. The time up to the next quiet run doesn't count, and
    the three minutes before it still do."""
    for call in BEFORE_MEASURING:
        for error in (RuntimeError("down"), asyncio.CancelledError()):
            runs = _Observing("critical")
            assert runs.observe(0, QUIET) == [] and runs.observe(3, QUIET) == []
            runs.raises(4, QUIET, **{call: error})
            assert runs.wait() == (180.0, None), (call, error)
            assert runs.observe(6, QUIET) == [], (call, error)
            assert runs.wait() == (180.0, _at(6))
            assert runs.observe(8, QUIET) == ["critical"]


def test_runs_that_keep_failing_never_bring_a_clear_nearer():
    runs = _Observing("critical")
    assert runs.observe(0, QUIET) == []
    for minute in (1, 2, 3, 4, 5):
        runs.raises(minute, list_slos=RuntimeError("down"))
    assert runs.observe(5.5, QUIET) == []
    assert runs.wait() == (0.0, _at(5.5))
    assert len(runs.memory.writes) == 3  # two quiet runs, and the first failed one's drop


def test_a_run_with_no_services_that_cant_read_its_slos_counts_as_one_without_a_measure():
    runs = _Observing("critical")
    assert runs.observe(0, QUIET) == [] and runs.observe(3, QUIET) == []
    runs.services = False
    runs.raises(4, list_slos=RuntimeError("down"))
    assert runs.wait() == (180.0, None)


def test_a_measured_burn_starts_the_wait_again_whatever_fails_after_it():
    """Critical: quiet at 0 and 4, a burn measured at 4.5 on a run that then fails. Quiet at 5 isn't five quiet
    minutes."""
    for call in AFTER_MOVING:
        for burn in (BURNING, OVER):
            runs = _Observing("critical")
            assert runs.observe(0, QUIET) == [] and runs.observe(4, QUIET) == []
            runs.raises(4.5, burn, **{call: RuntimeError("down")})
            assert runs.wait() == (None, None), call
            assert runs.observe(5, QUIET) == [], call
            assert runs.observe(10, QUIET) == ["critical"]


def test_a_measured_quiet_run_that_fails_after_it_counts_and_its_clear_comes_on_the_next():
    for call in AFTER_MOVING:
        runs = _Observing("critical")
        assert runs.observe(0, QUIET) == []
        runs.raises(5, QUIET, **{call: RuntimeError("down")})
        assert runs.wait() == (300.0, _at(5)), call
        assert runs.observe(5.5, QUIET) == ["critical"], call


def test_the_waits_move_before_anything_else_is_written():
    runs = _Observing("critical")
    moved: list[int] = []
    save = runs.memory.set

    async def saving(key, value):
        moved.append(runs.saved_budgets)
        await save(key, value)

    runs.memory.set = saving  # type: ignore[method-assign]
    runs.observe(0, QUIET)
    assert moved == [0] and runs.saved_budgets == 1


def test_a_drop_that_cant_be_saved_holds_in_the_process_and_the_runs_error_is_raised():
    for error in (RuntimeError("the run's"), asyncio.CancelledError()):
        runs = _Observing("critical")
        assert runs.observe(0, QUIET) == [] and runs.observe(3, QUIET) == []
        runs.memory.down = {OPEN_BURN_ALERTS}
        runs.raises(4, list_slos=error)  # not the save's "down"
        assert runs.wait() == (180.0, None)
        assert runs.memory.unsaved == {OPEN_BURN_ALERTS}


def test_a_drop_that_fails_outright_never_hides_the_runs_error():
    runs = _Observing("critical")

    async def broken(*_args, **_kwargs):
        raise ValueError("the drop's")

    real, slo_agent.note_quiet_time = slo_agent.note_quiet_time, broken
    try:
        runs.raises(1, list_services=RuntimeError("the run's"))
    finally:
        slo_agent.note_quiet_time = real


def test_under_record_only_a_failed_run_moves_the_copys_wait_only():
    runs = _Observing("critical", records_only=True)
    real = copy.deepcopy(runs.memory.values[OPEN_BURN_ALERTS])
    assert runs.observe(0, QUIET) == [] and runs.observe(3, QUIET) == []
    runs.raises(4, list_slos=RuntimeError("down"))
    assert runs.wait(key=RECORDED_OPEN_BURN_ALERTS) == (180.0, None)
    assert runs.memory.values[OPEN_BURN_ALERTS] == real


def test_a_run_cancelled_while_it_moves_the_waits_keeps_what_it_measured_of_a_burn():
    """The run measured a burn and is cancelled as it saves the waits, before the copy changed (it was waiting for
    the memory's lock): the wait starts again all the same."""
    runs = _Observing("critical")
    assert runs.observe(0, QUIET) == [] and runs.observe(4, QUIET) == []
    save, cancelled = runs.memory.set, asyncio.CancelledError()

    async def cancelled_waiting(key, value):
        runs.memory.set = save  # type: ignore[method-assign]
        raise cancelled

    runs.memory.set = cancelled_waiting  # type: ignore[method-assign]
    try:
        runs.observe(4.5, BURNING)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the cancel was lost")
    assert runs.wait() == (None, None)
    assert runs.memory.unsaved == {OPEN_BURN_ALERTS}


def test_a_run_cancelled_before_it_moves_the_waits_starts_them_again_after_a_burn():
    """The same, cancelled a step earlier, as an agent that acts again drops its record-only copy."""
    runs = _Observing("critical")
    assert runs.observe(0, QUIET) == [] and runs.observe(4, QUIET) == []
    forget, calls = slo_agent.forget_recorded_open_burns, []

    async def cancelled_once(memory):
        calls.append(1)
        if len(calls) == 1:
            raise asyncio.CancelledError()
        await forget(memory)

    slo_agent.forget_recorded_open_burns = cancelled_once
    try:
        runs.observe(4.5, BURNING)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("the cancel was lost")
    finally:
        slo_agent.forget_recorded_open_burns = forget
    assert runs.wait() == (None, None)


# --- writing the waits (note_quiet_time) and starting them again after record-only ---------------------------


def _start(severity: str = "critical", seen: tuple = (None, None)) -> QuietMark:
    return QuietMark("a", severity, FIRED_AT, seen, 0.0, NOW.isoformat())


def _note(memory: _SavingMemory, marks: list[QuietMark], records_only: bool = False) -> None:
    asyncio.run(note_quiet_time(memory, marks, records_only=records_only))  # type: ignore[arg-type]


def test_an_acting_agent_writes_the_wait_in_the_real_set():
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry())})
    _note(memory, [_start()])
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry(0.0, NOW.isoformat())
    assert memory.writes == [OPEN_BURN_ALERTS]


def test_record_only_writes_the_wait_in_its_copy():
    real = _opened(critical=_entry())
    memory = _SavingMemory({OPEN_BURN_ALERTS: real})
    _note(memory, [_start()], records_only=True)
    assert memory.values[OPEN_BURN_ALERTS] == real  # as the acting agent left it
    assert memory.values[RECORDED_OPEN_BURN_ALERTS]["a"]["critical"] == _entry(0.0, NOW.isoformat())


def _drop(seen: tuple, restarts: bool = False) -> QuietMark:
    return QuietMark("a", "critical", FIRED_AT, seen, None, None, restarts)


def test_a_mark_changes_only_the_alert_it_was_worked_out_from():
    refired = {**_entry(60.0, _ago(minutes=1)), "fired_at": "2030-01-01T05:00:00+00:00"}
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=refired)})
    _note(memory, [_start()])  # the alert fired again since: a new one
    _note(memory, [_drop((60.0, None), restarts=True)])
    assert memory.writes == [] and memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == refired


def test_a_quiet_runs_mark_needs_the_values_it_saw():
    last = _ago(minutes=1)
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry(60.0, last))})
    _note(memory, [_start()])  # another run moved the wait meanwhile
    _note(memory, [QuietMark("a", "critical", FIRED_AT, (60.0, _ago(minutes=2)), 120.0, NOW.isoformat())])
    _note(memory, [QuietMark("a", "critical", FIRED_AT, (120.0, last), 180.0, NOW.isoformat())])
    assert memory.writes == [] and memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry(60.0, last)

    _note(memory, [QuietMark("a", "critical", FIRED_AT, (60.0, last), 120.0, NOW.isoformat())])
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry(120.0, NOW.isoformat())


def test_a_drop_applies_whatever_it_saw():
    last = _ago(minutes=1)
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry(60.0, last))})
    _note(memory, [_drop((None, _ago(minutes=9)))])  # no data: the last quiet run goes, the count stays
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry(60.0)
    _note(memory, [_drop((None, _ago(minutes=9)))])  # nothing left to drop: no write
    assert memory.writes == [OPEN_BURN_ALERTS]
    _note(memory, [_drop((None, None), restarts=True)])  # a burn: both go
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry()
    assert memory.writes == [OPEN_BURN_ALERTS, OPEN_BURN_ALERTS]


def test_two_runs_that_read_the_same_wait_never_count_across_a_burn_or_a_run_without_a_measure():
    """Two cycles overlap (say an analysis asked for through the API, beside the scheduled one), and both work out
    their marks from one read of critical's wait: three measured quiet minutes, the last at minute 3. One measures
    quiet at minute 4, the other a burn or no data a few seconds later. Whichever writes first, the next quiet run
    doesn't count across the burn or the run without data."""
    read = _opened(critical=_entry(180.0, _at(3)))
    quiet = burn_quiet_marks(read, {"a"}, QUIET, T0 + timedelta(minutes=4))
    assert quiet == [_mark("critical", (180.0, _at(3)), 240.0, _at(4))]
    for other, after in ((BURNING, (None, None)), (OVER, (None, None)), (NO_DATA, (240.0, None)),
                         (UNMEASURED, (240.0, None)), (NO_SHORT, (240.0, None))):
        dropped = burn_quiet_marks(read, {"a"}, other, T0 + timedelta(minutes=4, seconds=5))
        for first, second, kept in ((quiet, dropped, after), (dropped, quiet, (None if after[0] is None else 180.0, None))):
            runs = _Runs("critical")
            runs.memory.values[OPEN_BURN_ALERTS] = copy.deepcopy(read)
            _note(runs.memory, first)
            _note(runs.memory, second)
            assert runs.wait() == kept
            # The next measured quiet run starts a stretch: nothing since minute 4 counts.
            assert runs.at(5, QUIET) == []
            assert runs.wait() == (kept[0] or 0.0, _at(5))


def test_a_run_with_no_services_reads_the_waits_again_after_reading_the_slos():
    """With no services, the clear step reads the SLOs before it moves the waits. A cycle that ran meanwhile and
    measured a quiet run started a stretch; this run measured nothing, so the stretch ends with it."""
    runs = _Runs("critical")
    assert runs.at(0, QUIET) == [] and runs.at(1, NO_DATA) == []
    assert runs.wait() == (0.0, None)

    class _Slos:
        async def list_slos(self) -> list:
            assert await runs.agent._burn_alert_clears(T0 + timedelta(minutes=3), QUIET, {}, {"a"}) == []
            return [SimpleNamespace(id="a")]

    saved, slo_agent.storage = slo_agent.storage, _Slos()
    try:
        assert asyncio.run(runs.agent._burn_alert_clears(T0 + timedelta(minutes=3, seconds=5), {}, {}, None)) == []
    finally:
        slo_agent.storage = saved
    assert runs.wait() == (0.0, None)
    assert runs.at(4, QUIET) == [] and runs.at(8, QUIET) == []
    assert runs.at(9, QUIET) == ["critical"]  # 5 measured quiet minutes from minute 4: none across minute 3


def test_a_wait_that_cant_be_saved_is_kept_and_saved_again():
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry())}, down={OPEN_BURN_ALERTS})
    _note(memory, [_start()])  # logged, not raised
    assert memory.values[OPEN_BURN_ALERTS]["a"]["critical"] == _entry(0.0, NOW.isoformat())
    assert memory.unsaved == {OPEN_BURN_ALERTS}


def _forget(memory: _SavingMemory) -> None:
    asyncio.run(forget_recorded_open_burns(memory))  # type: ignore[arg-type]


def test_acting_again_after_record_only_starts_the_real_waits_again():
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry(240.0, _ago(hours=3))), RECORDED_OPEN_BURN_ALERTS: {}})
    _forget(memory)
    assert memory.writes == [OPEN_BURN_ALERTS, RECORDED_OPEN_BURN_ALERTS]
    assert memory.values[OPEN_BURN_ALERTS] == _opened(critical=_entry())
    assert memory.values[RECORDED_OPEN_BURN_ALERTS] is None

    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry()), RECORDED_OPEN_BURN_ALERTS: {}})
    _forget(memory)  # no wait anywhere: the real set is still written, then the copy goes
    assert memory.writes == [OPEN_BURN_ALERTS, RECORDED_OPEN_BURN_ALERTS]


def test_the_copy_goes_only_once_the_real_set_is_saved():
    memory = _SavingMemory(
        {OPEN_BURN_ALERTS: _opened(critical=_entry(240.0, _ago(hours=3))), RECORDED_OPEN_BURN_ALERTS: {}},
        down={OPEN_BURN_ALERTS},
    )
    _forget(memory)
    assert memory.values[RECORDED_OPEN_BURN_ALERTS] == {} and memory.writes == []
    assert memory.unsaved == {OPEN_BURN_ALERTS}

    memory.down.clear()
    _forget(memory)
    assert memory.writes == [OPEN_BURN_ALERTS, RECORDED_OPEN_BURN_ALERTS]
    assert memory.values[OPEN_BURN_ALERTS] == _opened(critical=_entry())


def test_acting_again_forgets_the_clears_recorded_for_alerts_still_open():
    """A record-only spell recorded the clear of a real alert still open. Acting again drops that stamp with the
    copy, so the next record-only spell records the alert's next clear; another alert's recorded clear stays."""
    recorded, other = f"would_have:{burn_cleared_stamp('a', 'critical')}", f"would_have:{burn_cleared_stamp('b', 'high')}"
    real = burn_cleared_stamp("a", "critical")
    stamp = {"fired_at": FIRED_AT, "at": NOW.isoformat()}
    memory = _SavingMemory({
        OPEN_BURN_ALERTS: _opened(critical=_entry()), RECORDED_OPEN_BURN_ALERTS: {},
        recorded: stamp, other: stamp, real: stamp,
    }, down={recorded})
    _forget(memory)
    assert memory.values[RECORDED_OPEN_BURN_ALERTS] == {}  # the copy waits for the stamp's save
    assert memory.unsaved == {recorded}

    memory.down.clear()
    _forget(memory)
    assert memory.writes == [OPEN_BURN_ALERTS, OPEN_BURN_ALERTS, recorded, RECORDED_OPEN_BURN_ALERTS]
    assert memory.values[recorded] is None and memory.values[RECORDED_OPEN_BURN_ALERTS] is None
    assert memory.values[other] == stamp and memory.values[real] == stamp


def test_a_second_record_only_spell_records_the_alerts_clear_again():
    """A real critical alert is open. The first spell records its clear; the agent acts again and the burn is back;
    the second spell records the clear of the same alert once it stops again."""
    runs = _Runs("critical", records_only=True)

    async def stamp_decided(action, key, value=None) -> None:
        await runs.memory.set(key, value)

    runs.agent.stamp_decided = stamp_decided  # type: ignore[method-assign]

    def spell(start: float) -> int:
        """Quiet for long enough from ``start``: how many clears it records."""
        recorded = 0
        for minute in (start, start + 3, start + 6, start + 7):
            now = T0 + timedelta(minutes=minute)
            cleared = asyncio.run(runs.agent._burn_alert_clears(now, QUIET, {}, {"a"}))
            for action in asyncio.run(runs.agent._decide_cleared_burn_alerts(cleared)):
                action.status = RECORDED_ONLY_STATUS
                asyncio.run(runs.agent.action_handled(action))
                recorded += 1
        return recorded

    assert spell(0) == 1
    runs.agent.config = AgentConfig(policy="auto-approve")
    assert runs.at(10, BURNING) == []
    runs.agent.config = AgentConfig(policy="record-only")
    assert spell(20) == 1


def test_an_agent_with_no_copy_writes_nothing():
    memory = _SavingMemory({OPEN_BURN_ALERTS: _opened(critical=_entry(240.0, _ago(hours=3)))})
    _forget(memory)
    assert memory.writes == []


def test_a_recorded_clear_of_one_severity_keeps_the_other_open_alerts_stamp():
    memory = _SavingMemory({
        OPEN_BURN_ALERTS: {}, RECORDED_OPEN_BURN_ALERTS: _opened(critical=_entry(), high=_entry()),
        "alert_fired_a_critical": FIRED_AT, "alert_fired_a_high": FIRED_AT,
        "would_have:alert_fired_a_critical": FIRED_AT, "would_have:alert_fired_a_high": FIRED_AT,
        f"would_have:{burn_cleared_stamp('a', 'critical')}": {"fired_at": FIRED_AT, "at": NOW.isoformat()},
    })
    entry = {"slo_id": "a", "service": "checkout", "reason": "stopped_firing",
             "severities": [{"severity": "critical", "fired_at": FIRED_AT}]}
    action = AgentAction(id="x", agent_id="slo-agent", action_type="burn_rate_alert_cleared", description="d",
                         params={**entry, "slos": [entry]}, tenant_id="t1")

    def clear_stamp(key: str) -> object:
        return memory.get(f"would_have:{key}")

    asyncio.run(record_burn_alert_cleared(memory, action, clear_stamp))  # type: ignore[arg-type]

    assert set(memory.values[RECORDED_OPEN_BURN_ALERTS]["a"]) == {"high"}
    assert memory.values["would_have:alert_fired_a_critical"] is None
    assert memory.values["would_have:alert_fired_a_high"] == FIRED_AT  # high is still open, waiting
    assert memory.values["alert_fired_a_critical"] == memory.values["alert_fired_a_high"] == FIRED_AT  # real ones
