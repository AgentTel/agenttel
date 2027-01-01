"""What a burn alert and its resolve say besides their figures: the time, and what happens next.

    alert ────▶ ... Severity: critical. If the burn stops now, it will clear by about 14:15 UTC.
    resolve ──▶ Its critical burn-rate alert cleared at 14:52 UTC, ... Another alert will be sent if it burns again.

A time on another day than the one it's sent on carries its date. Plain tests: no database.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agenttel_server.agents.slo.agent import (
    _clears_within,
    burn_quiet_marks,
    cleared_burn_alerts,
)
from agenttel_server.agents.slo.alert_delivery import CLEARS_WITHIN
from agenttel_server.agents.slo.handlers import (
    _clears_by,
    _resolve_alert,
    burn_alert_notice,
    burn_cleared_notice,
)
from agenttel_server.platform.alert_events import page_summary
from agenttel_server.platform.slo.burn_events import LAST_QUIET_AT, QUIET_SECONDS
from agenttel_server.platform.slo.measure import (
    ALERT_WINDOWS,
    SloStatus,
    burn_window_table,
    clears_within,
    window_alerts,
)
from agenttel_server.platform.slo.windows import (
    Counts,
    format_clock,
    may_fire_early,
    needed_windows,
)

MINUTE = timedelta(minutes=1)
NOON = datetime(2030, 1, 1, 12, 0, 1, tzinfo=timezone.utc)


def _entry(severity: str = "critical", operation: str = "POST /pay", **over) -> dict:
    return {
        "slo_id": f"slo-{operation}", "service": "checkout", "operation": operation, "slo_type": "availability",
        "statement_short": "99.9%", "burn_rate": 15.0, "budget_remaining": 0.62, "severity": severity,
        CLEARS_WITHIN: clears_within(severity, []).total_seconds() / 60 + 2, **over,
    }


def _cleared(operation: str = "POST /pay", reason: str = "stopped_firing") -> dict:
    return _entry(operation=operation, reason=reason, severities=[{"severity": "critical", "fired_at": NOON.isoformat()}])


def _today(at: datetime) -> str:
    return format_clock(at, datetime.now(timezone.utc))


@pytest.mark.parametrize(("severity", "by"), [("critical", "12:15 UTC"), ("high", "13:05 UTC"), ("medium", "20:05 UTC")])
def test_an_alert_gives_the_latest_it_clears_once_the_burn_stops(severity, by):
    """Its short window empties, then its wait: 10 minutes, an hour, 8 hours, and up to five minutes more."""
    _, body = burn_alert_notice([_entry(severity)], severity, now=NOON)
    assert body.endswith(f". Severity: {severity}. If the burn stops now, it will clear by about {by}.")


def test_an_alert_decided_without_its_time_gives_the_longest_any_takes():
    entry = _entry()
    del entry[CLEARS_WITHIN]
    assert burn_alert_notice([entry], "critical", now=NOON)[1].endswith("it will clear by about 18:10 UTC.")


@pytest.mark.parametrize(("held_hours", "burned_for", "objective", "every", "critical_takes"), [
    (1000, 60, 0.999, 30, 367),  # every row fires: the 72-hour one until the failures leave its 6 hours
    (1000, 6, 0.999, 30, 367),   # a short outage at a tight target is over 1x for 72 hours too
    (1000, 6, 0.995, 30, 12),    # the critical row alone
    (10, 60, 0.999, 30, 37),     # the 24 and 72-hour rows aren't held, and won't be before the alert clears
    (23.8, 60, 0.999, 30, 127),  # the 24-hour row is held 12 minutes later, and fires while the alert is still open
    (0.5, 12, 0.999, 30, 12),    # an early outage, on half an hour of history
    (1000, 60, 0.999, 300, 376),  # an agent that looks every 5 minutes sees it later
    (1000, 6, 0.995, 300, 21),
    (1000, 6, 0.995, 3600, 131),
])
def test_an_alert_clears_by_the_time_it_gives(held_hours, burned_for, objective, every, critical_takes):
    """The agent's own clearing, cycle by cycle, once the burn stops: each open alert clears by the time its message
    gives, and not much before."""
    stops = NOON
    began = stops - timedelta(minutes=burned_for)
    starts = stops - timedelta(hours=held_hours)
    slo = SimpleNamespace(window_days=30, objective=objective)

    def status(now: datetime) -> SloStatus:
        """100 requests a minute since ``starts``, all of them failing from ``began`` to ``stops``."""
        windows = needed_windows(ALERT_WINDOWS)
        counts = {
            window: Counts(
                total=100 * (now - max(now - window, starts)) / MINUTE,
                bad=100 * max((min(now, stops) - max(now - window, began, starts)) / MINUTE, 0),
            )
            for window in windows
        }
        covered = {window for window in windows if starts <= now - window}
        fast = ALERT_WINDOWS[0]
        early = {fast.long} if may_fire_early(fast, counts[fast.long], objective, now - starts) and fast.long not in covered else set()
        reading, budget = SimpleNamespace(by_window=counts), SimpleNamespace(has_data=True, budget_remaining=0.5)
        rows = burn_window_table(slo, reading, budget, covered, early)
        return SloStatus(
            budget=SimpleNamespace(has_data=True, budget_remaining=0.5, burn_windows=rows, covered_from=starts),
            alerts=window_alerts(slo, reading, budget, covered, early),
        )

    at_stop = status(stops)
    severity = str(at_stop.alerts[0]["severity"])
    assert severity == "critical"
    minutes = _clears_within(at_stop.budget, severity, stops, timedelta(seconds=every))
    promised = _clears_by([_entry(severity, **{CLEARS_WITHIN: minutes})], severity, stops)

    opened: dict = {"s": {severity: {"fired_at": began.isoformat()}}}
    now, cleared = stops, []
    while not cleared and now < stops + timedelta(hours=12):
        now += timedelta(seconds=every)
        statuses = {"s": status(now)}
        cleared = cleared_burn_alerts(opened, {"s"}, statuses, {}, now=now)
        for mark in burn_quiet_marks(opened, {"s"}, statuses, now):
            opened["s"][severity].update({QUIET_SECONDS: mark.quiet_seconds, LAST_QUIET_AT: mark.last_quiet_at})

    assert cleared and now <= promised, f"cleared at {now}, promised {promised}"
    assert minutes == critical_takes
    assert promised - now < timedelta(hours=1) + 2 * timedelta(seconds=every)


def test_several_slos_clear_by_when_the_slowest_does():
    _, body = burn_alert_notice([_entry(), _entry("medium", "GET /cart")], "critical", now=NOON)
    assert body.endswith("Also burning: GET /cart availability (99.9%). "
                         "If the burn stops now, it will clear by about 20:05 UTC.")


def test_a_time_on_another_day_carries_its_date():
    late = NOON.replace(hour=23, minute=55)
    assert burn_alert_notice([_entry("medium")], "medium", now=late)[1].endswith("it will clear by about 2 Jan 08:00 UTC.")
    assert format_clock(NOON, NOON) == "12:00 UTC"
    assert format_clock(NOON.astimezone(timezone(timedelta(hours=5, minutes=30))), NOON) == "12:00 UTC"


def test_a_resolve_sent_later_gives_when_the_alert_cleared():
    cleared_at = datetime.now(timezone.utc) - timedelta(hours=3)
    alert = _resolve_alert([_cleared()], {}, {"slo-POST /pay": cleared_at})
    assert f"Its critical burn-rate alert cleared at {_today(cleared_at)}, with 62.0%" in alert.body


@pytest.mark.parametrize(("entries", "then"), [
    ([_cleared()], "Another alert will be sent if it burns again."),
    ([_cleared(), _cleared("GET /cart")], "Another alert will be sent if one of them burns again."),
    ([_cleared(), _cleared("GET /cart", "slo_removed")], "Another alert will be sent if one of them burns again."),
    ([_cleared(reason="slo_removed")], "No more alerts will be sent for it."),
    ([_cleared(reason="slo_removed"), _cleared("GET /cart", "slo_removed")], "No more alerts will be sent for them."),
], ids=["one", "two", "one removed of two", "removed", "both removed"])
def test_a_resolve_says_what_the_reader_hears_next(entries, then):
    assert burn_cleared_notice(entries)[1].endswith(f". {then}")


@pytest.mark.parametrize("notice", [
    burn_alert_notice([_entry()], "critical"),
    burn_alert_notice([_entry(), _entry("high", "GET /cart"), _entry("high", "GET /items")], "critical"),
    burn_cleared_notice([_cleared()]),
    burn_cleared_notice([_cleared(reason="slo_removed")]),
], ids=["alert", "alert counting 3", "resolve", "resolve of a removed SLO"])
def test_a_message_without_a_cause_has_no_line_for_one(notice):
    """In the bell and on the channels, and in the summary of a channel that keeps an alert open."""
    assert "cause" not in " ".join(notice).lower()
    assert "cause" not in page_summary(*notice).lower()
