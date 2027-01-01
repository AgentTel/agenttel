"""The alert-text checklist (tests/alert_text.md), and today's SLO and Error Budget alerts read against it.

    a message ──▶ alert_text_gaps ──▶ [] passes; else the items it misses
    burn alert, freeze, lift, warning, as the agents build them ──▶ each item: passes, or a strict xfail naming
    the gap, so the day the words are fixed the xfail fails and comes off

Two misreadings must always fail: "Resolved: Checkout availability is burning budget fast", and a spent budget
that reads "runs out in 1 min".
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agenttel_server.agents.error_budget.handlers import freeze_notice, lift_notice, warning_notice
from agenttel_server.agents.slo.handlers import burn_alert_notice, burn_cleared_notice
from agenttel_server.platform.alert_events import page_summary
from agenttel_server.platform.slo.windows import measured_over, measured_over_inside
from tests.alert_text import Gap, alert_text_gaps, assert_alert_text, measured_span_words

SPAN = "1.1 of 30 days"
TARGET = ("POST /pay", "checkout", "99.9%")

# A firing alert and a resolved one that pass every item.
FIRING = (
    "POST /pay on checkout is burning its availability budget (99.9%)",
    "Burning at 15× over the last hour, with 62.0% of its budget left (measured over 1.1 of 30 days). "
    "If the burn stops, it clears by 15:30 UTC. Next check: 14:10 UTC.",
)
RESOLVED = (
    "Resolved: POST /pay on checkout availability (99.9%)",
    "The alert cleared at 14:52 UTC with 58.0% of its budget left (measured over 1.1 of 30 days). "
    "Likely cause: a deploy of v1.2.3. Nothing more will be sent unless it fires again.",
)


CAUSE = "a deploy of v1.2.3"
# What RESOLVED is about
CLEARED = {"state": "resolved", "budget_left": 0.58, "cause": CAUSE}


def _gaps(message, **over) -> list[Gap]:
    facts = {"target": TARGET, "state": "firing", "span": SPAN, "budget_left": 0.62, **over}
    return alert_text_gaps(message, **facts)


def _swap(message: tuple[str, str], old: str, new: str) -> tuple[str, str]:
    title, body = message
    assert old in title + body, old
    return title.replace(old, new), body.replace(old, new)


def test_a_message_with_every_item_passes():
    assert _gaps(FIRING) == []
    assert _gaps(RESOLVED, **CLEARED) == []
    assert_alert_text(FIRING, target=TARGET, state="firing", span=SPAN, budget_left=0.62)


@pytest.mark.parametrize(("old", "new", "gap"), [
    ("(99.9%)", "", Gap.TARGET),
    (" (measured over 1.1 of 30 days)", "", Gap.SPAN),
    ("15× over the last hour", "15×", Gap.SPAN),
    ("15:30 UTC", "15:30", Gap.CLEAR_TIME),
    ("by 15:30 UTC", "in about 2 hours", Gap.CLEAR_TIME),
    (" Next check: 14:10 UTC.", "", Gap.NEXT),
], ids=[
    "no target", "no span", "a burn with no window", "a bare clock time", "a relative time", "nothing next",
])
def test_each_item_fails_without_its_words(old, new, gap):
    assert _gaps(_swap(FIRING, old, new)) == [gap]


def test_the_target_is_every_name_given():
    assert _gaps(FIRING, target=("POST /pay", "checkout", "99.95%")) == [Gap.TARGET]
    assert _gaps(FIRING, target=()) == [Gap.TARGET]


@pytest.mark.parametrize(("old", "new"), [("(99.9%)", "(99.99%)"), ("on checkout", "on checkout-v2")])
def test_a_name_inside_another_is_not_the_target(old, new):
    """Two SLOs on one operation read apart: 99.9% is not named by 99.99%."""
    assert _gaps(_swap(FIRING, old, new)) == [Gap.TARGET]
    assert _gaps(_swap(FIRING, old, new), target=("POST /pay", "checkout", "99%")) == [Gap.TARGET]


def test_a_name_at_the_end_of_a_sentence_is_named():
    assert Gap.TARGET not in _gaps("Burning: POST /pay on checkout. Its target: 99.9%.")


def test_the_targets_own_names_say_nothing_next_or_of_a_cause():
    """A service or operation named "approve", "review" or "cause" is no next step and no cause line."""
    message = _swap(_swap(FIRING, " Next check: 14:10 UTC.", ""), "POST /pay", "POST /review/approve")
    message = _swap(message, "on checkout", "on cause-api")
    target = ("POST /review/approve", "cause-api", "99.9%")

    assert _gaps(message, target=target) == [Gap.NEXT]
    assert _gaps(message, target=target, cause=CAUSE) == [Gap.NEXT, Gap.CAUSE]


@pytest.mark.parametrize(("words", "cause", "gaps"), [
    ("", None, []),
    ("Likely cause: a deploy of v1.2.3. ", CAUSE, []),
    ("", CAUSE, [Gap.CAUSE]),
    ("It fired because errors rose. ", CAUSE, [Gap.CAUSE]),
    ("Likely cause: not known yet. ", CAUSE, [Gap.CAUSE]),
    ("Likely cause: not known yet. ", None, [Gap.CAUSE]),
    ("Likely cause: a deploy of v1.2.3. ", None, [Gap.CAUSE]),
], ids=[
    "none, and no line", "one, and its line", "one, and no line", "because is no line", "one it says it doesn't know",
    "none, and an empty line", "none, and a line that gives one",
])
def test_a_message_gives_its_cause_only_when_there_is_one(words, cause, gaps):
    assert _gaps(_swap(FIRING, "If the burn stops", f"{words}If the burn stops"), cause=cause) == gaps


def test_a_next_step_holding_a_targets_name_still_counts():
    """On a service named "deploy", "safe to deploy" is still the next step; a target "x" leaves "Next" alone."""
    message = ("Deployment freeze lifted on deploy (99.9%)", "Lifted at 14:05 UTC. Safe to deploy.")
    assert _gaps(message, target=("deploy", "99.9%"), state="resolved", span=None, budget_left=0.9) == []
    assert Gap.NEXT not in _gaps("Next check: 14:10 UTC.", target=("x",))


@pytest.mark.parametrize(("words", "gap"), [
    ("Burning at 15× and 6× over the last 6 hours.", True),
    ("Burning at 15× over the past hour.", False),
    ("Burning at 15× over the last hour and 6× over the last 6 hours.", False),
    ("Errors at 2x the baseline, on GET /v2x/pay.", False),
    ("At a 14.4x burn rate.", True),
    ("Burning at 14.4x.", True),
    ("Burn rate: 14.4x.", True),
    ("Burning at 14.4x over the last hour.", False),
], ids=[
    "a bare figure before one with a window", "the past hour", "two windows", "not burn figures", "older words",
    "an x after burning", "an x after burn rate", "an x with its window",
])
def test_each_burn_figure_states_its_own_window(words, gap):
    assert (Gap.SPAN in _gaps(f"POST /pay on checkout (99.9%). {words}", span=None)) is gap


def test_the_span_words_are_measured_over_as_windows_writes_them():
    """The span the helper looks for is MEASURED_OVER's, in brackets or inside them."""
    words = measured_span_words(SPAN)

    assert words == "measured over 1.1 of 30 days"
    assert words in measured_over(SPAN)
    assert words in measured_over_inside(SPAN)
    assert _gaps(FIRING, span="2 of 30 days") == [Gap.SPAN]
    assert _gaps(_swap(FIRING, " (measured over 1.1 of 30 days)", ""), span=None) == []


@pytest.mark.parametrize("time", [
    "14:05 UTC", "14:05 utc", "2:05 PM GMT", "2:05 p.m. GMT", "14:05 +05:30", "2026-12-27T14:05:00Z",
    "2026-12-27T14:05:00+05:30", "14:05 (Europe/London)", "14:05 CET", "14:05 ET", "2026-12-27 14:05 UTC",
    "3 PM ET",
])
def test_a_clear_time_with_a_zone_counts(time):
    assert Gap.CLEAR_TIME not in _gaps(f"POST /pay on checkout (99.9%): it clears at {time}.")


@pytest.mark.parametrize("words", [
    "Clears by: 15:30 UTC.", "Freeze ends: 14:05 UTC.", "It lifts at around 14:05 UTC.",
    "It should clear by about 15:30 UTC.",
])
def test_a_clear_time_may_follow_a_label_or_two_words(words):
    assert Gap.CLEAR_TIME not in _gaps(f"POST /pay on checkout (99.9%). {words}")


@pytest.mark.parametrize("time", ["14:05", "in about 2 hours", "19 minutes ago", "14:05-14:30", "14:05 POST /pay"])
def test_a_clear_time_without_a_zone_does_not(time):
    assert Gap.CLEAR_TIME in _gaps(f"POST /pay on checkout (99.9%): it clears at {time}.")


@pytest.mark.parametrize("words", [
    "POST /pay on checkout (99.9%) started burning at 14:02 UTC.",
    "Freeze recorded at 14:02 UTC: no deploys until it's back above 15%.",
    "It started at 14:02 UTC and will page until it clears.",
], ids=["no clear word", "a level, beside the time it was recorded", "the time it started"])
def test_a_zoned_time_that_is_not_when_it_clears_does_not(words):
    assert Gap.CLEAR_TIME in _gaps(words)


def test_resolved_but_burning_budget_fast_fails():
    """The resolve subject that once wrapped a fired alert's title."""
    message = "Resolved: Checkout availability is burning budget fast"

    assert Gap.STATE in alert_text_gaps(message, target=("Checkout",), state="resolved", span=None)
    with pytest.raises(AssertionError, match="reads as its state"):
        assert_alert_text(message, target=("Checkout",), state="resolved", span=None)
    # Every other item in place, it is the one gap
    burning = _swap(RESOLVED, "availability (99.9%)", "availability (99.9%) is burning budget fast")
    assert _gaps(burning, **CLEARED) == [Gap.STATE]


@pytest.mark.parametrize("recap", [
    "It was burning at 15× over the last hour.", "It had been burning at 15× over the last hour.",
    "It's no longer burning budget.",
])
def test_a_resolved_message_may_recap_the_burn_in_the_past(recap):
    message = _swap(RESOLVED, "The alert cleared", f"{recap} The alert cleared")
    assert _gaps(message, **CLEARED) == []


def test_a_firing_message_never_says_resolved():
    assert _gaps(_swap(FIRING, "Next check", "Resolved soon; next check")) == [Gap.STATE]
    assert _gaps(_swap(FIRING, "Next check", "Not resolved by the rollback; next check")) == []
    assert _gaps(_swap(FIRING, "Next check", "It isn't resolved yet. Next check")) == []


def test_a_spent_budget_that_runs_out_in_a_minute_fails():
    spent = _swap(FIRING, "62.0% of its budget left", "0% of its budget left, so it runs out in 1 min")

    assert _gaps(spent, budget_left=0.0) == [Gap.RUN_OUT]
    with pytest.raises(AssertionError, match="never gives a spent budget a run-out time"):
        assert_alert_text(spent, target=TARGET, state="firing", span=SPAN, budget_left=0.0)
    # The words alone say it's spent
    assert _gaps(spent, budget_left=None) == [Gap.RUN_OUT]
    for words in ("0% budget left", "no budget left", "its budget is exhausted"):
        assert _gaps(f"POST /pay on checkout (99.9%): {words}, so it runs out in 1 min.", budget_left=None, span=None)[
            -1
        ] == Gap.RUN_OUT, words
    # With budget left, a run-out time is what it should say
    left = _swap(FIRING, "62.0% of its budget left", "30.0% of its budget left, so it runs out in 2 hours")
    assert _gaps(left, budget_left=0.3) == []


@pytest.mark.parametrize("words", [
    "it runs out at 14:06 UTC", "it exhausts in 2 hours", "time to exhaustion: 1 min", "it runs out by 14:06 UTC",
    "it will be exhausted in 2 hours", "it is exhausted by 14:00 UTC",
])
def test_every_way_of_giving_a_spent_budget_a_run_out_time_fails(words):
    spent = _swap(FIRING, "62.0% of its budget left", f"0% of its budget left, so {words}")
    assert _gaps(spent, budget_left=0.0) == [Gap.RUN_OUT]


# --- Today's alerts, as the SLO and Error Budget agents build them -------------------------------------------------


def _slo_entry(operation: str | None = "POST /pay", statement: str = "99.9%") -> dict:
    return {
        "slo_id": "slo-1", "slo_name": "n", "service": "checkout", "operation": operation,
        "slo_type": "availability", "statement_short": statement, "burn_rate": 14.4, "budget_remaining": 0.62,
        "budget_span": SPAN, "severity": "critical", "alert_window": {"long_window_hours": 1, "long_avg_burn_rate": 15.0},
        "clears_within_minutes": 12.0,
    }


def _cleared_entry(operation: str | None = "POST /pay", statement: str = "99.9%", **over) -> dict:
    return {
        "slo_id": "slo-1", "slo_name": "n", "service": "checkout", "operation": operation, "slo_type": "availability",
        "statement_short": statement, "budget_remaining": 0.58, "budget_span": SPAN, "reason": "stopped_firing",
        "severities": [{"severity": "critical", "fired_at": "2030-01-01T00:00:00+00:00"}], **over,
    }


_REMOVED = _cleared_entry(reason="slo_removed", budget_remaining=None, budget_span=None)
_BUDGET = {"service": "checkout", "budget_span": SPAN}

# Each alert: its words, what it's about, its state, and the budget left it reports. The Error Budget notices give
# the service's budget, which is its tightest SLO's, here one at 99.9%.
TODAYS = {
    "burn alert on an operation": (
        burn_alert_notice([_slo_entry()], "critical"), TARGET, "firing", 0.62,
    ),
    "burn alert on a whole service": (
        burn_alert_notice([_slo_entry(None)], "critical"), ("checkout", "99.9%"), "firing", 0.62,
    ),
    "burn alert counting 3 SLOs": (
        burn_alert_notice([_slo_entry(), _slo_entry("GET /cart", "99%"), _slo_entry(None, "95%")], "critical"),
        TARGET, "firing", 0.62,
    ),
    "burn alert on a spent budget": (
        # It carries when the budget would run out, which its words never give
        burn_alert_notice([{**_slo_entry(), "budget_remaining": 0.0, "projected_exhaustion_hours": 1 / 60}], "critical"),
        TARGET, "firing", 0.0,
    ),
    "burn alert, as a channel that keeps alerts open shows it": (
        page_summary(*burn_alert_notice([_slo_entry()], "critical")), TARGET, "firing", 0.62,
    ),
    "resolve on an operation": (burn_cleared_notice([_cleared_entry()]), TARGET, "resolved", 0.58),
    "resolve on a whole service": (
        burn_cleared_notice([_cleared_entry(None)]), ("checkout", "99.9%"), "resolved", 0.58,
    ),
    "resolve counting 3 SLOs": (
        burn_cleared_notice([_cleared_entry(), _cleared_entry("GET /cart", "99%"), _cleared_entry(None, "95%")]),
        TARGET, "resolved", 0.58,
    ),
    "resolve, as a channel that keeps alerts open shows it": (
        page_summary(*burn_cleared_notice([_cleared_entry()])), TARGET, "resolved", 0.58,
    ),
    "freeze on a spent budget": (
        freeze_notice({**_BUDGET, "budget_remaining": 0.0, "burn_rate": 3.1}, "", "15%"),
        ("checkout", "99.9%"), "firing", 0.0,
    ),
    "lift": (
        lift_notice({**_BUDGET, "zone": "green", "budget_remaining": 0.9}), ("checkout", "99.9%"), "resolved", 0.9,
    ),
    "warning": (
        warning_notice({**_BUDGET, "zone": "orange", "budget_remaining": 0.12}, frozen=False),
        ("checkout", "99.9%"), "firing", 0.12,
    ),
    "warning about a deploy": (
        warning_notice({
            **_BUDGET, "zone": "orange", "budget_remaining": 0.12, "deploy_correlation": {"deploy_version": "1.2.3"},
            "recommendation": "Consider rolling back checkout v1.2.3",
        }, frozen=False),
        ("checkout", "99.9%"), "firing", 0.12,
    ),
}
# The cause the agent found, for the alerts that have one.
CAUSES = {"warning about a deploy": "a deploy of v1.2.3"}

_BUDGET_TARGET = "names the service, not the SLO or the target whose budget it gives"
# The gaps each of today's alerts has, and what each is. Fix the words and its xfail fails: take it off here.
GAPS: dict[str, dict[Gap, str]] = {
    "freeze on a spent budget": {
        Gap.TARGET: _BUDGET_TARGET,
        Gap.CLEAR_TIME: "'No deploys until it's back above 15%' gives a level, not a time with a zone",
    },
    "lift": {
        Gap.TARGET: _BUDGET_TARGET,
        Gap.CLEAR_TIME: "no time it lifted, with a zone",
    },
    "warning": {
        Gap.TARGET: _BUDGET_TARGET,
        Gap.CLEAR_TIME: "no time it clears, or when it's next checked",
    },
    "warning about a deploy": {
        Gap.TARGET: _BUDGET_TARGET,
        Gap.CLEAR_TIME: "no time it clears, or when it's next checked",
        Gap.CAUSE: "'Consider rolling back checkout v1.2.3' names the deploy, with no line that says it's the likely cause",
    },
}


def _cases() -> list:
    """Each alert by each item: a strict xfail naming the gap where it has one today."""
    return [
        pytest.param(
            name, gap, id=f"{name}: {gap.value}",
            marks=[pytest.mark.xfail(strict=True, reason=f"{name}: {gap.value}: {GAPS[name][gap]}")]
            if gap in GAPS.get(name, {}) else [],
        )
        for name in TODAYS for gap in Gap
    ]


@pytest.mark.parametrize(("name", "gap"), _cases())
def test_todays_alert(name, gap):
    message, target, state, left = TODAYS[name]
    assert gap not in alert_text_gaps(
        message, target=target, state=state, span=SPAN, budget_left=left, cause=CAUSES.get(name),
    )


def test_the_resolve_of_a_removed_slo_passes():
    """It reports no budget, so there is no span to state."""
    assert_alert_text(burn_cleared_notice([_REMOVED]), target=TARGET, state="resolved", span=None)


def test_todays_alerts_are_the_words_the_agents_send():
    """Guard: the matrix reads the real words, with the span and the targets in them."""
    title, body = burn_alert_notice([_slo_entry()], "critical", now=datetime(2030, 1, 1, 14, 5, tzinfo=timezone.utc))
    assert title == "POST /pay on checkout is burning its availability budget (99.9%)"
    assert body == (
        "Burning at 15× over the last hour, with 62.0% of its budget left (measured over 1.1 of 30 days). "
        "Severity: critical. If the burn stops now, it will clear by about 14:20 UTC."
    )
    assert TODAYS["freeze on a spent budget"][0] == (
        "Deployment freeze recorded on checkout",
        "Its budget is down to 0% left (measured over 1.1 of 30 days), burning at 3.1× over the last hour. "
        "No deploys until it's back above 15%.",
    )
