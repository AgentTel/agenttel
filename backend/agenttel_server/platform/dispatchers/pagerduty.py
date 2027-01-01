"""PagerDuty dispatcher: alert events through the Events API v2, and nothing else.

    trigger (a burn alert fires) ──▶ POST /v2/enqueue, event_action "trigger", its dedup_key: opens or adds to an alert
    resolve (its page ends) ───────▶ POST /v2/enqueue, event_action "resolve", the same dedup_key: closes it
    a channel's Test ──────────────▶ a trigger with a dedup_key of its own, then its resolve
    a plain message ───────────────▶ not sent: PagerDuty pages on-call, so it takes burn alerts alone

A channel holds ``routing_key`` (the integration key, a secret) and ``region`` ("us", the default, or "eu"):
PagerDuty keeps an account's data in one region, and its Events API has a host for each. 202 is
accepted. A key is never logged, returned or put in an error.

The dedup_key goes out as it is handed over. The notification service hands over the SHA-256 of ours
(``sent_dedup_key``), so nothing of a tenant's names reaches PagerDuty in it, and a trigger and its resolve match.
The Test's own key holds nothing of a tenant, and goes as it is.

Each POST is a CLIENT span (``platform/delivery_telemetry.py``): the event action, the status, which retry it is
and error.type, never the key. Each send is counted per channel type as it ends, by the shared retry loop.

Retries are the shared dispatcher's (``deliver_event_with_retry``), with PagerDuty's own waits: a 429 waits
30 s, then 60 s, as its rate-limit guide asks; a 5xx, a timeout or no connection waits as any dispatcher
does; any other 4xx stops at once, since the same body gets the same answer.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from agenttel_server.config import settings
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import delivery_telemetry
from agenttel_server.platform.alert_events import (
    AlertEvent,
    cut_summary,
    json_safe,
)
from agenttel_server.platform.channel_secrets import (
    PAGERDUTY_KEY,
    PAGERDUTY_REGION_KEY,
    readable_config,
)
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    check_url,
    delivery_client,
    within_answer_limit,
)
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome, refused

logger = logging.getLogger(__name__)

# Where each region's Events API takes alert events. A module constant, so a test can point it at a server on loopback.
EVENTS_URLS = {
    "us": "https://events.pagerduty.com/v2/enqueue",
    "eu": "https://events.eu.pagerduty.com/v2/enqueue",
}
DEFAULT_REGION = "us"

CLIENT = "AgentTel"  # who sent it, as PagerDuty shows it; also the source of an event with no service
LINK_TEXT = "Open in AgentTel"
# PagerDuty's severities for the agents' own: critical pages as critical, high as error, medium as warning.
SEVERITIES = {"critical": "critical", "high": "error", "medium": "warning"}
OTHER_SEVERITY = "info"
# The waits after a 429. PagerDuty asks for a retry with a backoff, of a few minutes where every event matters: these
# two are within one send's limit, and an alert that still missed is sent again on a later cycle.
RATE_LIMITED_WAITS = (30.0, 60.0)
# The Test's alert: its summary, and the start of its own dedup_key (the rest is new each time).
TEST_SUMMARY = "AgentTel test alert: resolved at once, nothing is wrong"
TEST_KEY_PREFIX = "agenttel-test:"


def pagerduty_severity(severity: str) -> str:
    """The agent's severity as PagerDuty's: critical, error, warning, else info."""
    return SEVERITIES.get(str(severity).lower(), OTHER_SEVERITY)


def channel_region(config: dict) -> str | None:
    """A channel's region: "us" when none is saved, None when what is saved isn't one."""
    region = config.get(PAGERDUTY_REGION_KEY)
    if region is None or region == "":
        return DEFAULT_REGION
    return region if isinstance(region, str) and region in EVENTS_URLS else None


def app_link(path: str) -> str | None:
    """``path`` in the app, at FRONTEND_URL when that is an http(s) address; else None."""
    base = (settings.frontend_url or "").strip()
    if not path or urlsplit(base).scheme not in ("http", "https") or not urlsplit(base).netloc:
        return None
    return base.rstrip("/") + path


class PagerDutyDispatcher(BaseDispatcher):
    """Sends alert events to a PagerDuty service through its Events API v2 integration key."""

    takes_events = True

    def account(self, channel: NotificationChannel) -> str:
        """A short hash of the key and region: PagerDuty drops a resolve sent with another key than its trigger's."""
        config = readable_config(channel.config, "pagerduty")
        key = config.get(PAGERDUTY_KEY)
        sent_with = f"{channel_region(config)}:{key.strip() if isinstance(key, str) else ''}"
        return hashlib.sha256(sent_with.encode("utf-8")).hexdigest()[:16]

    async def refusal(self, channel: NotificationChannel) -> DeliveryOutcome | None:
        stopped, _, _ = await self._target(channel)
        return stopped

    async def _target(self, channel: NotificationChannel) -> tuple[DeliveryOutcome | None, str, str]:
        """(what stops it or None, the key, the URL). No key stops it before any DNS question; a region that
        isn't one, too; then the host is checked as any channel's is."""
        config = readable_config(channel.config, "pagerduty")
        key = config.get(PAGERDUTY_KEY)
        if not isinstance(key, str) or not key.strip():
            logger.error("PagerDuty channel %s has no routing key", channel.id)
            return DeliveryOutcome(delivered=False, problem="no_target"), "", ""
        region = channel_region(config)
        if region is None:
            logger.error("PagerDuty channel %s: its region isn't us or eu; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="bad_config"), "", ""
        url = EVENTS_URLS[region]
        try:
            await check_url(url)  # nothing is sent, not even a probe; the connection checks again
        except DestinationRefusedError as exc:
            logger.warning("PagerDuty channel %s: this install doesn't send to its host; not sending", channel.id)
            return refused(exc), "", ""
        except OSError:
            logger.warning("PagerDuty channel %s: its host didn't resolve; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="unresolved_name"), "", ""
        return None, key.strip(), url

    async def _post(self, channel: NotificationChannel, url: str, body: dict) -> DeliveryOutcome:
        """One POST, in a CLIENT span of its own (``delivery_telemetry.client_span``), saying what happened. Only the
        status is read; an exception is logged, and put on the span, by its type alone."""
        action = str(body.get("event_action") or "")
        with delivery_telemetry.client_span("pagerduty", url, event_action=action) as span:
            outcome = await self._post_once(channel, url, body)
            if outcome.status_code is not None:
                delivery_telemetry.answered(span, outcome.status_code)
            elif not outcome.delivered:
                delivery_telemetry.failed(span, str(outcome.problem or "error"))
            return outcome

    async def _post_once(self, channel: NotificationChannel, url: str, body: dict) -> DeliveryOutcome:
        try:
            async with delivery_client(status_only=True) as client:
                resp = await within_answer_limit(client.post(url, json=body))
            if resp.is_success:
                logger.info("PagerDuty took a %s event for channel %s", body.get("event_action"), channel.id)
                return DeliveryOutcome(delivered=True, status_code=resp.status_code)
            logger.warning("PagerDuty returned %d for channel %s", resp.status_code, channel.id)
            return DeliveryOutcome(delivered=False, status_code=resp.status_code, problem="http")
        except DestinationRefusedError as exc:
            logger.warning("PagerDuty channel %s: this install doesn't send to its host; not sending", channel.id)
            return refused(exc)
        except httpx.TimeoutException:
            logger.error("PagerDuty dispatch timed out for channel %s", channel.id)
            return DeliveryOutcome(delivered=False, problem="timeout")
        except httpx.TransportError as e:  # only the type: the request it carries holds the key
            logger.error("PagerDuty dispatch couldn't connect for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="unreachable")
        except Exception as e:
            logger.error("PagerDuty dispatch failed for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="error")

    async def deliver_event(self, channel: NotificationChannel, event: AlertEvent) -> DeliveryOutcome:
        stopped, key, url = await self._target(channel)
        if stopped is not None:
            return stopped
        if event.action == "resolve":
            return await self._post(channel, url, resolve_body(key, event.dedup_key))
        return await self._post(channel, url, trigger_body(key, event))

    async def dispatch(self, channel: NotificationChannel, recipient: str, subject: str, body: str) -> bool:
        return (await self.deliver(channel, recipient, subject, body)).delivered

    async def deliver(self, channel: NotificationChannel, recipient: str, subject: str, body: str) -> DeliveryOutcome:
        """A plain message: never sent. PagerDuty pages on-call, so it gets burn alerts' events and nothing else."""
        logger.info("PagerDuty channel %s takes burn alerts only; a message wasn't sent to it", channel.id)
        return DeliveryOutcome(delivered=False, problem="events_only")

    async def deliver_test(self, channel: NotificationChannel, recipient: str, subject: str, body: str) -> DeliveryOutcome:
        """The Test: a trigger with a dedup_key of its own, then its resolve, so the service shows one alert, already
        resolved. Delivered only when PagerDuty took both; when the trigger went and the resolve didn't, the
        outcome is the resolve's, and the alert stays open on PagerDuty's side."""
        event = AlertEvent(
            action="trigger", dedup_key=f"{TEST_KEY_PREFIX}{uuid.uuid4()}", severity="info", summary=TEST_SUMMARY,
            source=CLIENT, event_class="test", details={"test": True},
        )
        triggered = await self.deliver_event(channel, event)
        if not triggered.delivered:
            return triggered
        resolved = await self.deliver_event(channel, AlertEvent(
            action="resolve", dedup_key=event.dedup_key, severity="info", summary=TEST_SUMMARY, source=CLIENT,
        ))
        return resolved if resolved.delivered else _resolve_missed(resolved)

    def retry_wait(self, outcome: DeliveryOutcome, attempt: int) -> float | None:
        if outcome.problem == "http" and outcome.status_code is not None:
            if outcome.status_code == 429:
                return RATE_LIMITED_WAITS[min(attempt, len(RATE_LIMITED_WAITS)) - 1]
            if outcome.status_code < 500:
                return None  # a bad key or body gets the same answer every time
        return super().retry_wait(outcome, attempt)


class OpenTestAlert(DeliveryOutcome):
    """A Test whose trigger PagerDuty took and whose resolve it didn't: the test alert is still open."""


def _resolve_missed(outcome: DeliveryOutcome) -> DeliveryOutcome:
    return OpenTestAlert(delivered=False, status_code=outcome.status_code, problem=outcome.problem)


def trigger_body(routing_key: str, event: AlertEvent) -> dict:
    """The Events API v2 body that opens (or adds to) the alert ``event.dedup_key`` names. A link back to the app
    only when FRONTEND_URL is set."""
    payload: dict[str, object] = {
        "summary": cut_summary(event.summary or CLIENT),
        "source": event.source or CLIENT,
        "severity": pagerduty_severity(event.severity),
        "timestamp": _now(),
    }
    if event.component:
        payload["component"] = event.component
    if event.group:
        payload["group"] = event.group
    if event.event_class:
        payload["class"] = event.event_class
    if event.details:
        payload["custom_details"] = json_safe(dict(event.details))
    body: dict[str, object] = {
        "routing_key": routing_key,
        "event_action": "trigger",
        "dedup_key": event.dedup_key,
        "payload": payload,
        "client": CLIENT,
    }
    link = app_link(event.link)
    if link is not None:
        body["client_url"] = link
        body["links"] = [{"href": link, "text": LINK_TEXT}]
    return body


def resolve_body(routing_key: str, dedup_key: str) -> dict:
    """The Events API v2 body that closes the alert ``dedup_key`` names. Nothing more: a resolve carries no payload."""
    return {"routing_key": routing_key, "event_action": "resolve", "dedup_key": dedup_key}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
