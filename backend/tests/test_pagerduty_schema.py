"""Every body the PagerDuty dispatcher builds fits PagerDuty's own request rules (tests/pagerduty_schema.py).

    trigger, resolve ─────▶ built from the largest and the barest event
    a channel's Test ─────▶ its trigger and its resolve, as they arrive

The SLO agent's own alerts are held to the same rules: the stand-in PagerDuty (tests/fake_pagerduty.py) refuses a body
that breaks one. Plain tests: no database.
"""

from __future__ import annotations

import copy

import pytest

from agenttel_server.config import settings
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.alert_events import AlertEvent, sent_dedup_key
from agenttel_server.platform.dispatchers.pagerduty import (
    PagerDutyDispatcher,
    resolve_body,
    trigger_body,
)
from tests.fake_pagerduty import KEY, fake_pagerduty
from tests.pagerduty_schema import broken_rules

# The dispatcher sends the dedup_key it is handed: the notification service hands it our key's hash.
FULL = AlertEvent(
    action="trigger", dedup_key=sent_dedup_key("tenant-a:checkout" * 40), severity="critical", summary="s" * 5000, source="checkout",
    component="POST /pay", group="checkout", event_class="slo_burn_rate", link="/slos/s1",
    details={"slo": "pay", "burn": "15×", "left": float("nan"), "windows": (1, 5), "none": None},
)
BARE = AlertEvent(action="trigger", dedup_key="k", severity="", summary="", source="")


@pytest.fixture
def _linked(monkeypatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "https://agenttel.example.com")


@pytest.mark.parametrize("event", [FULL, BARE], ids=["every field", "none"])
def test_a_trigger_fits(event, _linked):
    body = trigger_body(KEY, event)
    assert broken_rules(body) == []
    assert ("links" in body) == bool(event.link)


@pytest.mark.parametrize("severity", ["critical", "high", "medium", "low", "info", "anything"])
def test_every_severity_of_ours_is_one_of_theirs(severity):
    assert broken_rules(trigger_body(KEY, AlertEvent("trigger", "k", severity, "s", "checkout"))) == []


def test_a_resolve_fits():
    assert broken_rules(resolve_body(KEY, FULL.dedup_key)) == []


async def test_a_tests_trigger_and_resolve_fit():
    channel = NotificationChannel(id="pd-1", channel_type="pagerduty", config={"routing_key": KEY, "region": "us"})
    with fake_pagerduty() as pd:
        assert (await PagerDutyDispatcher().deliver_test(channel, "", "", "")).delivered

    assert [body["event_action"] for body in pd.events] == ["trigger", "resolve"]
    assert [broken_rules(body) for body in pd.events] == [[], []]


def _with(**payload: object) -> dict:
    body = copy.deepcopy(trigger_body(KEY, FULL))
    for name, value in payload.items():
        if value is None:
            body["payload"].pop(name, None)  # a build that already left it out still collects, and S1 says so
        else:
            body["payload"][name] = value
    return body


@pytest.mark.parametrize(("body", "rule"), [
    (_with(severity="high"), "payload.severity must be one of critical, error, warning, info"),
    (_with(summary=None), "payload.summary is required"),
    (_with(summary="s" * 1025), "payload.summary must have 1024 characters or fewer"),
    (_with(source=None), "payload.source is required"),
    (_with(timestamp="14:05"), "payload.timestamp must be an ISO 8601 time with its zone"),
    (_with(custom_details="text"), "payload.custom_details must be a JSON object"),
    (_with(servive="checkout"), "payload.servive isn't a field PagerDuty names"),
    ({**_with(), "routing_key": "short"}, "routing_key must have 32 characters or more"),
    ({**_with(), "dedup_key": "k" * 256}, "dedup_key must have 255 characters or fewer"),
    ({**_with(), "links": [{"text": "Open"}]}, "links[0].href is required"),
    ({**_with(), "event_action": "open"}, "event_action must be one of trigger, acknowledge, resolve"),
    ({"routing_key": KEY, "event_action": "resolve"}, "dedup_key is required"),
    (_with(custom_details={"x": "y" * 600_000}), "the body is over 524288 bytes"),
], ids=lambda value: value if isinstance(value, str) else "")
def test_a_body_that_breaks_a_rule_is_caught(body, rule):
    """Guard: the check would say so."""
    assert broken_rules(body) == [rule]
