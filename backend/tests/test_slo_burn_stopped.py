"""When an open burn-rate alert's burn counts as stopped, and what record-only keeps of the open alerts.

    every row of each open severity measured in both its windows, under its threshold in one ──▶ stopped (burn_quiet True)
    a row of an open severity with no requests in its short or long window ("No data") ────────▶ not stopped (None)
    no rows at all (no data in the SLO's window) ───────────────────────────────────────────────▶ not stopped (None)

    record-only: an alert only recorded opens its SLOs in the record-only copy (the real set untouched), and a
    clear only recorded takes them out and gives back the "would have" alert stamps (the real ones untouched)

Plain tests: no database. The agent's memory is stood in for by a dict.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.agents.slo.agent import cleared_burn_alerts
from agenttel_server.agents.slo.handlers import (
    RECORDED_OPEN_BURN_ALERTS,
    record_burn_alert_cleared,
    record_burn_alert_opened,
)
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.slo import BurnWindow, SloBudget
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS, QUIET_SECONDS
from agenttel_server.platform.slo.measure import ALERT_WINDOWS, SloStatus, burn_quiet

FIRED_AT = "2030-01-01T00:00:00+00:00"
NOW = datetime(2030, 1, 1, 6, tzinfo=timezone.utc)
# Measured quiet time enough for any severity's wait (clear_wait: 2 h at most), in seconds
WAITED = timedelta(hours=3).total_seconds()


def rows(rate: float | None = 0.5, **by_severity: tuple[float | None, float | None]) -> list[BurnWindow]:
    """The alert table's rows, each burning ``rate`` in both windows, or (long, short) for a severity named."""
    table = []
    for w in ALERT_WINDOWS:
        long_burn, short_burn = by_severity.get(w.severity, (rate, rate))
        table.append(BurnWindow(
            severity=w.severity, long_window_hours=w.long.total_seconds() / 3600,
            short_window_minutes=w.short.total_seconds() / 60, threshold=w.threshold, budget_consumed_pct=0.0,
            long_burn_rate=long_burn, short_burn_rate=short_burn, firing=False,
        ))
    return table


def test_measured_rows_under_their_threshold_have_stopped():
    assert burn_quiet(rows(), {"critical"}) is True
    assert burn_quiet(rows(), {"high", "medium"}) is True


def test_a_row_with_no_requests_in_a_window_is_no_data_not_a_stop():
    assert burn_quiet(rows(critical=(20.0, None)), {"critical"}) is None  # the 5-minute window had none
    assert burn_quiet(rows(critical=(None, 0.5)), {"critical"}) is None
    assert burn_quiet(rows(critical=(20.0, None)), {"high"}) is True  # only the open severities' rows count
    assert burn_quiet(None, {"critical"}) is None  # no data in the whole window


def test_each_row_of_a_severity_counts():
    """Medium has two rows (24 h / 2 h and 72 h / 6 h): both must be measured."""
    table = rows()
    six_hours = next(i for i, row in enumerate(table) if row.severity == "medium" and row.short_window_minutes == 360)
    table[six_hours] = table[six_hours].model_copy(update={"short_burn_rate": None})
    assert burn_quiet(table, {"medium"}) is None
    assert burn_quiet(table, {"critical", "high"}) is True


def test_one_window_under_the_threshold_is_enough_and_both_over_it_is_not():
    assert burn_quiet(rows(critical=(20.0, 0.5)), {"critical"}) is True
    assert burn_quiet(rows(critical=(20.0, 20.0)), {"critical"}) is False


def _few_bad(table: list[BurnWindow], severity: str = "critical") -> list[BurnWindow]:
    """The table with too few bad requests in ``severity``'s rows for them to fire."""
    return [row.model_copy(update={"enough_traffic": False}) if row.severity == severity else row for row in table]


def test_both_windows_over_on_too_few_bad_requests_to_fire_is_a_stop():
    assert burn_quiet(_few_bad(rows(critical=(20.0, 20.0))), {"critical"}) is True
    assert burn_quiet(rows(critical=(20.0, 20.0)), {"critical"}) is False  # on enough of them
    assert burn_quiet(_few_bad(rows(critical=(20.0, None))), {"critical"}) is None  # a window with no requests
    # Medium's two rows: the one burning on enough of them wins
    table = rows(medium=(20.0, 20.0))
    last = max(i for i, row in enumerate(table) if row.severity == "medium")
    table[last] = table[last].model_copy(update={"enough_traffic": False})
    assert burn_quiet(table, {"medium"}) is False


def test_no_open_severity_has_nothing_to_hold():
    assert burn_quiet(rows(critical=(None, None)), set()) is True


def _status(table: list[BurnWindow] | None, alerts: list[dict] | None = None) -> SloStatus:
    budget = SloBudget(slo_id="a", budget_remaining=0.4, burn_rate=0.5, has_data=True, burn_windows=table)
    return SloStatus(budget=budget, alerts=alerts or [])


def _open(*severities: str) -> dict:
    """Open alerts of SLO "a", each with measured quiet time enough to clear."""
    return {"a": {s: {"fired_at": FIRED_AT, "slo_name": "a", "service": "checkout", "operation": "POST /pay",
                      "slo_type": "availability", QUIET_SECONDS: WAITED} for s in severities}}


def test_a_critical_alert_whose_short_window_went_quiet_doesnt_clear():
    """The service stopped sending requests minutes after the page: the 5-minute window has none."""
    no_requests = {"a": _status(rows(critical=(20.0, None)))}
    assert cleared_burn_alerts(_open("critical"), {"a"}, no_requests, {}, now=NOW) == []
    assert cleared_burn_alerts(_open("critical"), {"a"}, {"a": _status(None)}, {}, now=NOW) == []
    [entry] = cleared_burn_alerts(_open("critical"), {"a"}, {"a": _status(rows())}, {}, now=NOW)  # positive control
    assert (entry["reason"], entry["severities"]) == ("stopped_firing", [{"severity": "critical", "fired_at": FIRED_AT}])


def test_each_open_severity_clears_on_its_own_measure():
    """Medium's rows have no requests, critical's read quiet and its wait passed: critical clears on its own."""
    no_medium = {"a": _status(rows(medium=(None, None)))}
    [entry] = cleared_burn_alerts(_open("critical", "medium"), {"a"}, no_medium, {}, now=NOW)
    assert [one["severity"] for one in entry["severities"]] == ["critical"]
    [entry] = cleared_burn_alerts(_open("critical", "medium"), {"a"}, {"a": _status(rows())}, {}, now=NOW)
    assert [one["severity"] for one in entry["severities"]] == ["critical", "medium"]


def test_a_removed_slo_clears_without_a_measure():
    [entry] = cleared_burn_alerts(_open("critical"), set(), {}, {}, now=NOW)
    assert entry["reason"] == "slo_removed"


class _Memory:
    def __init__(self, values: dict | None = None) -> None:
        self.values = dict(values or {})

    def get(self, key, default=None):
        return self.values.get(key, default)

    async def set(self, key, value) -> None:
        self.values[key] = value


def _recorded(action_type: str, params: dict) -> AgentAction:
    action = AgentAction(id="x", agent_id="slo-agent", action_type=action_type, description="d", params=params, tenant_id="t1")
    action.status = "skipped"
    return action


def _alert(slo_id: str, severity: str = "critical") -> AgentAction:
    entry = {"slo_id": slo_id, "slo_name": slo_id, "service": "checkout", "operation": "POST /pay",
             "slo_type": "availability", "severity": severity}
    return _recorded("burn_rate_alert", {**entry, "slos": [entry]})


async def test_a_recorded_alert_opens_in_the_record_only_copy():
    real = _open("high")
    memory = _Memory({OPEN_BURN_ALERTS: real})

    await record_burn_alert_opened(memory, _alert("b"), memory.get)

    assert memory.values[OPEN_BURN_ALERTS] == real  # nothing happened
    copy = memory.values[RECORDED_OPEN_BURN_ALERTS]
    assert set(copy) == {"a", "b"} and copy["a"] == real["a"]  # started from the real set
    assert set(copy["b"]) == {"critical"} and copy["b"]["critical"]["slo_type"] == "availability"


async def test_a_recorded_alert_already_open_keeps_its_first_time():
    memory = _Memory({RECORDED_OPEN_BURN_ALERTS: _open("critical")})

    await record_burn_alert_opened(memory, _alert("a"), memory.get)

    assert memory.values[RECORDED_OPEN_BURN_ALERTS]["a"]["critical"]["fired_at"] == FIRED_AT


async def test_a_recorded_clear_closes_the_copy_and_gives_back_only_would_have_stamps():
    memory = _Memory({
        OPEN_BURN_ALERTS: _open("critical"), RECORDED_OPEN_BURN_ALERTS: _open("critical"),
        "alert_fired_a_critical": FIRED_AT, "would_have:alert_fired_a_critical": FIRED_AT,
    })
    entry = {"slo_id": "a", "service": "checkout", "reason": "stopped_firing",
             "severities": [{"severity": "critical", "fired_at": FIRED_AT}]}

    await record_burn_alert_cleared(memory, _recorded("burn_rate_alert_cleared", {**entry, "slos": [entry]}), memory.get)

    assert memory.values[RECORDED_OPEN_BURN_ALERTS] == {}
    assert memory.values["would_have:alert_fired_a_critical"] is None
    assert memory.values[OPEN_BURN_ALERTS] == _open("critical")  # the acting agent's, as it left them
    assert memory.values["alert_fired_a_critical"] == FIRED_AT
