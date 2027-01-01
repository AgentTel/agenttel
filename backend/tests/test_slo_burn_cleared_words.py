"""The burn-rate alert's resolve message and its line in the activity, and which open alerts a run clears.

    one SLO ───────────▶ POST /pay on checkout has stopped burning its availability budget
                         Its critical burn-rate alert cleared at 14:52 UTC, with 62.0% of its budget left. ...
    three on a service ▶ 3 SLOs on checkout have stopped burning their budgets
                         The critical burn-rate alert on POST /pay availability cleared at ... Also stopped burning: ...
    a removed SLO ─────▶ POST /pay availability was removed, so its high burn-rate alert cleared at 14:52 UTC. ...

Plain tests: no database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from agenttel_server.agents.slo.agent import cleared_burn_alerts
from agenttel_server.agents.slo.handlers import (
    burn_cleared_line,
    burn_cleared_notice,
    cleared_severity,
    worst_cleared_first,
)
from agenttel_server.models.slo import BurnWindow
from agenttel_server.platform.slo.burn_events import QUIET_SECONDS
from agenttel_server.platform.slo.measure import ALERT_WINDOWS
from tests.alert_text import figures_of

FIRED_AT = "2030-01-01T00:00:00+00:00"
NOW = datetime(2030, 1, 1, 6, tzinfo=timezone.utc)
# Measured quiet time enough for any severity's wait (clear_wait: 2 h at most), in seconds
WAITED = timedelta(hours=3).total_seconds()


def _cleared(operation: str | None = "POST /pay", slo_type: str = "availability", **overrides: object) -> dict:
    return {
        "slo_id": f"slo-{operation}-{slo_type}", "slo_name": "stored name", "service": "checkout", "operation": operation,
        "slo_type": slo_type, "budget_remaining": 0.62, "reason": "stopped_firing",
        "severities": [{"severity": "critical", "fired_at": FIRED_AT}],
        **overrides,
    }


def _notice(entries: list[dict]) -> tuple[str, str]:
    """The resolve message without its time and ending (tests/test_alert_text.py has those)."""
    title, body = burn_cleared_notice(entries)
    return title, figures_of(body)


def test_one_slo():
    assert _notice([_cleared()]) == (
        "POST /pay on checkout has stopped burning its availability budget",
        "Its critical burn-rate alert cleared, with 62.0% of its budget left.",
    )
    assert burn_cleared_line([_cleared()]) == "POST /pay availability has stopped burning, with 62.0% of its budget left."


def test_it_names_its_slos_target_as_the_alert_does():
    """Two SLOs on one operation read apart by their targets, from the entry or else from the stored SLO."""
    entry = _cleared(statement_short="99.9%")
    assert burn_cleared_notice([entry])[0] == "POST /pay on checkout has stopped burning its availability budget (99.9%)"
    stored = {"slo-GET /cart-latency": SimpleNamespace(slo_type=SimpleNamespace(value="latency"), statement_short="99% under 250 ms")}
    line = burn_cleared_line([entry, _cleared("GET /cart", "latency")], stored)  # type: ignore[arg-type]
    assert line == (
        "POST /pay availability (99.9%) has stopped burning, with 62.0% of its budget left. "
        "Also stopped burning: GET /cart latency (99% under 250 ms)."
    )


def test_a_whole_service_slo():
    assert _notice([_cleared(operation="", slo_type="latency")]) == (
        "checkout has stopped burning its latency budget",
        "Its critical burn-rate alert cleared, with 62.0% of its budget left.",
    )
    assert burn_cleared_line([_cleared(operation=None)]) == (
        "checkout availability has stopped burning, with 62.0% of its budget left."
    )


def test_its_most_urgent_severity_is_the_one_named():
    both = _cleared(severities=[{"severity": "high", "fired_at": FIRED_AT}, {"severity": "critical", "fired_at": FIRED_AT}])
    assert cleared_severity(both) == "critical"
    assert _notice([both])[1] == "Its critical burn-rate alert cleared, with 62.0% of its budget left."


def test_two_slos_name_the_second():
    title, body = _notice([_cleared(), _cleared("GET /cart", "latency")])
    assert title == "POST /pay on checkout has stopped burning its availability budget"
    assert body == "Its critical burn-rate alert cleared, with 62.0% of its budget left. Also stopped burning: GET /cart latency."


def test_three_on_a_service_are_counted():
    entries = [_cleared(), _cleared("GET /cart", "latency"), _cleared("", "availability")]
    assert _notice(entries) == (
        "3 SLOs on checkout have stopped burning their budgets",
        "The critical burn-rate alert on POST /pay availability cleared, with 62.0% of its budget left. "
        "Also stopped burning: GET /cart latency, checkout availability.",
    )
    assert burn_cleared_line(entries) == (
        "POST /pay availability has stopped burning, with 62.0% of its budget left. "
        "Also stopped burning: GET /cart latency, checkout availability."
    )


def test_past_the_cap_the_rest_are_counted():
    entries = [_cleared(f"GET /{i}") for i in range(12)]
    body = _notice(entries)[1]
    assert body.endswith("GET /9 availability and 2 more.")


def test_a_removed_slo():
    removed = _cleared(reason="slo_removed", budget_remaining=None, severities=[{"severity": "high", "fired_at": FIRED_AT}])
    assert _notice([removed]) == (
        "POST /pay on checkout has stopped burning its availability budget",
        "POST /pay availability was removed, so its high burn-rate alert cleared.",
    )
    assert burn_cleared_line([removed]) == "POST /pay availability was removed, so its high burn-rate alert is closed."


def test_a_budget_measured_over_less_than_its_window_says_so():
    entry = _cleared(budget_span="1.1 of 30 days")
    assert _notice([entry])[1] == (
        "Its critical burn-rate alert cleared, with 62.0% of its budget left (measured over 1.1 of 30 days)."
    )
    assert burn_cleared_line([entry]) == (
        "POST /pay availability has stopped burning, with 62.0% of its budget left (measured over 1.1 of 30 days)."
    )


def test_the_most_urgent_clear_comes_first_and_a_stopped_burn_before_a_removed_slo():
    medium = _cleared("a", severities=[{"severity": "medium", "fired_at": FIRED_AT}])
    removed = _cleared("b", reason="slo_removed", budget_remaining=None)
    critical = _cleared("c")
    assert [e["operation"] for e in worst_cleared_first([medium, removed, critical])] == ["c", "b", "a"]


# --- which open alerts a run clears ----------------------------------------------------------------


def _open(*severities: str) -> dict:
    return {sev: {"fired_at": FIRED_AT, "slo_name": "n", "service": "checkout", "operation": "POST /pay",
                  "slo_type": "availability", QUIET_SECONDS: WAITED} for sev in severities}


def _measured_under() -> list[BurnWindow]:
    """budget.burn_windows with every row measured in both windows, under its threshold."""
    return [
        BurnWindow(severity=w.severity, long_window_hours=w.long.total_seconds() / 3600,
                   short_window_minutes=w.short.total_seconds() / 60, threshold=w.threshold, budget_consumed_pct=0.0,
                   long_burn_rate=0.5, short_burn_rate=0.5, firing=False)
        for w in ALERT_WINDOWS
    ]


def _status(alerts: list[dict] | None = None, has_data: bool = True, left: float = 0.4) -> SimpleNamespace:
    budget = SimpleNamespace(has_data=has_data, budget_remaining=left, burn_windows=_measured_under() if has_data else None)
    return SimpleNamespace(budget=budget, alerts=alerts or [])


def test_an_slo_that_stops_firing_clears_every_open_severity():
    cleared = cleared_burn_alerts({"s": _open("high", "critical")}, {"s"}, {"s": _status()}, {"s": "1.1 of 30 days"}, now=NOW)
    assert cleared == [{
        "slo_id": "s", "slo_name": "n", "service": "checkout", "operation": "POST /pay", "slo_type": "availability",
        "budget_remaining": 0.4, "budget_span": "1.1 of 30 days", "reason": "stopped_firing",
        "severities": [{"severity": "critical", "fired_at": FIRED_AT}, {"severity": "high", "fired_at": FIRED_AT}],
    }]


def test_while_any_row_fires_nothing_clears():
    """The critical row stopped, but the high row fires: the burn is still on."""
    firing = _status([{"severity": "high", "long_window_hours": 6}])
    assert cleared_burn_alerts({"s": _open("critical")}, {"s"}, {"s": firing}, {}, now=NOW) == []


def test_no_data_clears_nothing():
    assert cleared_burn_alerts({"s": _open("critical")}, {"s"}, {"s": _status(has_data=False)}, {}, now=NOW) == []


def test_an_slo_not_measured_this_run_clears_nothing():
    """As when the store is down: no statuses at all."""
    assert cleared_burn_alerts({"s": _open("critical")}, {"s"}, {}, {}, now=NOW) == []


def test_a_removed_slo_clears_with_its_reason():
    [cleared] = cleared_burn_alerts({"gone": _open("medium")}, {"s"}, {}, {}, now=NOW)
    assert (cleared["slo_id"], cleared["reason"], cleared["budget_remaining"]) == ("gone", "slo_removed", None)
    assert "budget_span" not in cleared


def test_an_slo_with_no_open_alert_clears_nothing():
    assert cleared_burn_alerts({"s": {}}, {"s"}, {"s": _status()}, {}, now=NOW) == []
