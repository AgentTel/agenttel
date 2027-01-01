"""The PagerDuty dispatcher: what it sends to the Events API v2, and when it tries again.

    trigger ─▶ POST /v2/enqueue {routing_key, event_action, dedup_key (as handed over), payload, client, links?}
    resolve ─▶ POST /v2/enqueue {routing_key, event_action, dedup_key}, the trigger's key
    Test ────▶ a trigger with a key of its own, then its resolve

The notification service hands the dispatcher our key's SHA-256 (``sent_dedup_key``), so the events here carry one,
and it goes out unchanged: the dispatcher never hashes.
    a plain message, no key, a region that isn't one ──▶ nothing sent
    429 ─▶ tried again after 30 s, then 60 s; 5xx, no connection ─▶ 1 s, 2 s; other 4xx ─▶ once
    the key ─▶ never in a log line

PagerDuty here is the stand-in on loopback (tests/fake_pagerduty.py), which checks each body against the request
rules. Plain tests: no database.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from prometheus_client import REGISTRY

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import delivery_telemetry
from agenttel_server.platform.alert_events import AlertEvent, sent_dedup_key
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers import pagerduty as pagerduty_module
from agenttel_server.platform.dispatchers.pagerduty import (
    OpenTestAlert,
    PagerDutyDispatcher,
    pagerduty_severity,
)
from agenttel_server.platform.notifications import notification_service
from tests.fake_pagerduty import KEY, fake_pagerduty

OUR_KEY = "tenant-a:slo:s1"
SENT_KEY = sent_dedup_key(OUR_KEY)  # what the notification service hands over


@pytest.fixture
def waited() -> Iterator[list[float]]:
    """The waits between tries, taken without waiting."""
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    with patch.object(dispatchers_base, "asyncio", SimpleNamespace(sleep=sleep)):
        yield waits


@contextlib.contextmanager
def _logged() -> Iterator[list[str]]:
    lines: list[str] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.getMessage() + (str(record.exc_info) if record.exc_info else ""))

    handler, root = Keep(logging.DEBUG), logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def _channel(**config: object) -> NotificationChannel:
    return NotificationChannel(id="pd-1", channel_type="pagerduty", config={"routing_key": KEY, **config})


def _event(action: str = "trigger", severity: str = "critical", **changes: object) -> AlertEvent:
    fields: dict = {
        "action": action, "dedup_key": SENT_KEY, "severity": severity,
        "summary": "POST /pay on checkout is burning its availability budget", "source": "checkout",
        "component": "POST /pay", "group": "checkout", "event_class": "slo_burn_rate", "link": "/slos/s1",
        "details": {"burn": "20×"},
    }
    return AlertEvent(**{**fields, **changes})


async def test_a_trigger_is_exactly_this():
    with fake_pagerduty() as pd:
        outcome = await PagerDutyDispatcher().deliver_event(_channel(), _event())

    assert outcome.delivered and outcome.status_code == 202
    [body] = pd.taken
    timestamp = body["payload"].pop("timestamp")
    assert timestamp.endswith("+00:00")
    assert body == {
        "routing_key": KEY, "event_action": "trigger", "dedup_key": SENT_KEY,  # as handed over, not hashed again
        "payload": {
            "summary": "POST /pay on checkout is burning its availability budget", "source": "checkout",
            "severity": "critical", "component": "POST /pay", "group": "checkout", "class": "slo_burn_rate",
            "custom_details": {"burn": "20×"},
        },
        "client": "AgentTel",
    }


async def test_a_resolve_is_only_its_key_the_triggers():
    with fake_pagerduty() as pd:
        await PagerDutyDispatcher().deliver_event(_channel(), _event())
        await PagerDutyDispatcher().deliver_event(_channel(), _event("resolve"))

    trigger, resolve = pd.taken
    assert resolve == {"routing_key": KEY, "event_action": "resolve", "dedup_key": trigger["dedup_key"]}
    assert trigger["dedup_key"] == SENT_KEY
    assert pd.open == {}


def test_the_key_sent_is_always_a_hash_of_ours():
    assert sent_dedup_key(OUR_KEY) == hashlib.sha256(OUR_KEY.encode()).hexdigest()
    assert sent_dedup_key("k" * 300) != "k" * 255 and len(sent_dedup_key("k" * 300)) == 64
    assert OUR_KEY not in sent_dedup_key(OUR_KEY)


def test_the_severities_map_to_pagerdutys():
    assert [pagerduty_severity(s) for s in ("critical", "high", "medium", "low", "x")] == [
        "critical", "error", "warning", "info", "info",
    ]


async def test_a_summary_is_cut_at_1024_characters():
    with fake_pagerduty() as pd:
        await PagerDutyDispatcher().deliver_event(_channel(), _event(summary="x" * 2000))

    summary = pd.taken[0]["payload"]["summary"]
    assert len(summary) == 1024 and summary.endswith("…")


async def test_what_an_event_leaves_empty_isnt_sent():
    with fake_pagerduty() as pd:
        await PagerDutyDispatcher().deliver_event(_channel(), _event(component="", group="", event_class="", details={}))

    assert set(pd.taken[0]["payload"]) == {"summary", "source", "severity", "timestamp"}


async def test_an_eu_channel_sends_to_the_eu_host():
    with fake_pagerduty() as pd:
        await PagerDutyDispatcher().deliver_event(_channel(region="eu"), _event())

    assert pd.paths == ["/eu/v2/enqueue"]


async def test_a_key_pasted_with_spaces_is_sent_without_them():
    with fake_pagerduty() as pd:
        await PagerDutyDispatcher().deliver_event(_channel(routing_key=f"  {KEY}\n"), _event())

    assert pd.taken[0]["routing_key"] == KEY


async def test_the_test_is_a_trigger_then_its_resolve():
    with fake_pagerduty() as pd:
        outcome = await PagerDutyDispatcher().deliver_test(_channel(), "test", "S", "B")

    assert outcome.delivered
    trigger, resolve = pd.taken
    assert (trigger["event_action"], resolve["event_action"]) == ("trigger", "resolve")
    assert trigger["dedup_key"] == resolve["dedup_key"] and trigger["payload"]["severity"] == "info"
    # The Test's own key, as the dispatcher built it: it holds nothing of a tenant, so it isn't hashed.
    assert trigger["dedup_key"].startswith(pagerduty_module.TEST_KEY_PREFIX)
    assert len(trigger["dedup_key"]) == len(pagerduty_module.TEST_KEY_PREFIX) + 36
    assert pd.open == {}


async def test_a_test_whose_resolve_fails_says_the_alert_is_left_open():
    with fake_pagerduty(202, 500) as pd:
        outcome = await PagerDutyDispatcher().deliver_test(_channel(), "test", "S", "B")

    assert isinstance(outcome, OpenTestAlert) and not outcome.delivered and outcome.status_code == 500
    assert len(pd.open) == 1


async def test_a_plain_message_is_never_sent():
    with fake_pagerduty() as pd:
        outcome = await PagerDutyDispatcher().deliver(_channel(), "ops-team", "Approve a freeze?", "Body")

    assert (outcome.delivered, outcome.problem) == (False, "events_only")
    assert pd.events == []


async def test_no_key_or_a_region_that_isnt_one_sends_nothing():
    with fake_pagerduty() as pd:
        no_key = await PagerDutyDispatcher().deliver_event(NotificationChannel(id="c", channel_type="pagerduty", config={}), _event())
        bad_region = await PagerDutyDispatcher().deliver_event(_channel(region="mars"), _event())

    assert (no_key.problem, bad_region.problem) == ("no_target", "bad_config")
    assert pd.events == []


async def test_a_400_isnt_tried_again(waited):
    with fake_pagerduty(keys=frozenset()) as pd:
        outcome = await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())

    assert (outcome.status_code, len(pd.events), waited) == (400, 1, [])


async def test_a_429_is_tried_again_after_pagerdutys_long_waits(waited):
    with fake_pagerduty(429, 429) as pd:
        outcome = await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())

    assert outcome.delivered and len(pd.events) == 3 and waited == [30.0, 60.0]


async def test_a_server_error_is_tried_again(waited):
    with fake_pagerduty(500, 502) as pd:
        outcome = await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())

    assert outcome.delivered and len(pd.events) == 3 and waited == [1.0, 2.0]


async def test_no_connection_is_tried_again(waited):
    with fake_pagerduty() as pd:
        url = pd.url
    with fake_pagerduty():  # the first one is gone: nothing listens at its port
        with patch.dict(pagerduty_module.EVENTS_URLS, {"us": f"{url}/us/v2/enqueue"}):
            outcome = await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())

    assert (outcome.delivered, outcome.problem, waited) == (False, "unreachable", [1.0, 2.0])


def test_it_sends_to_pagerdutys_own_hosts_and_takes_events():
    assert pagerduty_module.EVENTS_URLS == {
        "us": "https://events.pagerduty.com/v2/enqueue",
        "eu": "https://events.eu.pagerduty.com/v2/enqueue",
    }
    assert PagerDutyDispatcher.takes_events
    assert notification_service.takes_events(_channel())
    assert not notification_service.takes_events(NotificationChannel(id="s", channel_type="slack", config={}))


async def test_the_key_is_never_logged(waited):
    with _logged() as lines, fake_pagerduty(500, 400) as pd:
        await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())
        await PagerDutyDispatcher().deliver_test(_channel(), "t", "S", "B")
    with fake_pagerduty() as gone:
        url = gone.url
    with fake_pagerduty(), _logged() as more:  # nothing listens at the first one's port now
        with patch.dict(pagerduty_module.EVENTS_URLS, {"us": f"{url}/us/v2/enqueue"}):
            await PagerDutyDispatcher().deliver_event(_channel(), _event())

    assert pd.events and lines and more
    assert not any(KEY in line or KEY[-4:] in line for line in lines + more)


# --- what each send leaves for whoever runs AgentTel: a CLIENT span per request, counters per channel type --------


@pytest.fixture
def spans(monkeypatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(delivery_telemetry, "_tracer", lambda: provider.get_tracer(delivery_telemetry.TRACER_NAME))
    return exporter


def _sends(outcome: str) -> float:
    return REGISTRY.get_sample_value("agenttel_channel_sends_total", {"channel_type": "pagerduty", "outcome": outcome}) or 0.0


def _last_success() -> float:
    return REGISTRY.get_sample_value("agenttel_channel_last_success_timestamp_seconds", {"channel_type": "pagerduty"}) or 0.0


async def test_each_request_is_a_client_span_with_its_action_status_and_retry(waited, spans):
    with fake_pagerduty(429, 503) as pd:
        url = pd.url
        await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())

    first, second, third = spans.get_finished_spans()
    assert {s.name for s in (first, second, third)} == {"POST"}
    assert {s.kind for s in (first, second, third)} == {SpanKind.CLIENT}
    host, port = url.removeprefix("http://").split(":")
    assert dict(first.attributes) == {
        "http.request.method": "POST", "server.address": host, "server.port": int(port),
        "notification.channel.type": "pagerduty", "notification.event.action": "trigger",
        "http.response.status_code": 429, "error.type": "429",
    }
    assert (second.attributes["http.request.resend_count"], second.attributes["error.type"]) == (1, "503")
    assert third.attributes["http.request.resend_count"] == 2 and third.attributes["http.response.status_code"] == 202
    assert "error.type" not in third.attributes
    assert [s.status.status_code for s in (first, second, third)] == [StatusCode.ERROR, StatusCode.ERROR, StatusCode.UNSET]


async def test_a_resolve_and_a_connection_that_fails_say_so_on_their_spans(waited, spans):
    with fake_pagerduty():
        await PagerDutyDispatcher().deliver_event(_channel(), _event("resolve"))
    with fake_pagerduty() as gone:
        url = gone.url
    with fake_pagerduty(), patch.dict(pagerduty_module.EVENTS_URLS, {"us": f"{url}/us/v2/enqueue"}):
        await PagerDutyDispatcher().deliver_event(_channel(), _event())

    resolved, unreachable = spans.get_finished_spans()
    assert resolved.attributes["notification.event.action"] == "resolve"
    assert (unreachable.attributes["error.type"], unreachable.status.status_code) == ("unreachable", StatusCode.ERROR)
    assert "http.response.status_code" not in unreachable.attributes


async def test_no_span_holds_the_key_the_tenant_or_the_path(waited, spans):
    with fake_pagerduty(400):
        await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())
        await PagerDutyDispatcher().deliver_test(_channel(), "t", "S", "B")

    written = json.dumps([dict(s.attributes) for s in spans.get_finished_spans()] + [s.name for s in spans.get_finished_spans()])
    assert spans.get_finished_spans()
    for text in (KEY, KEY[-4:], "tenant", "/v2/enqueue", OUR_KEY, sent_dedup_key(OUR_KEY)):
        assert text not in written


async def test_each_send_is_counted_once_as_it_ends_and_a_delivered_one_sets_the_last_success(waited):
    delivered, http, before = _sends("delivered"), _sends("http"), _last_success()

    with fake_pagerduty(500, 500):
        await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())  # two retries, one send
    assert _sends("delivered") == delivered + 1 and _sends("http") == http
    assert _last_success() > before

    stamped = _last_success()
    with fake_pagerduty(keys=frozenset()):
        await PagerDutyDispatcher().deliver_event_with_retry(_channel(), _event())  # refused: once, a failure
    assert _sends("http") == http + 1 and _sends("delivered") == delivered + 1
    assert _last_success() == stamped


async def test_a_send_that_never_reaches_pagerduty_is_counted_by_why(waited):
    no_key = _sends("no_target")

    await PagerDutyDispatcher().deliver_event_with_retry(NotificationChannel(id="c", channel_type="pagerduty", config={}), _event())

    assert _sends("no_target") == no_key + 1


def test_the_counters_are_on_the_metrics_page():
    from agenttel_server.platform import prometheus

    text = prometheus.render()[0].decode()
    assert "# TYPE agenttel_channel_sends_total counter" in text
    assert "# TYPE agenttel_channel_last_success_timestamp_seconds gauge" in text
