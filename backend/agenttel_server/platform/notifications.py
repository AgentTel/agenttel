"""Notification service — persists and dispatches notifications via configured channels."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.notification import (
    InboxEventType,
    InboxSeverity,
    NotificationChannel,
    NotificationRecord,
)
from agenttel_server.platform.channel_secrets import (
    ANOTHER_DOMAIN_MESSAGE,
    EMAIL_RECIPIENT_KEYS,
    MAX_CHANNEL_ADDRESSES,
    SENDER_KEY,
    clean_sender,
    mask_config,
    readable_config,
    shown_host,
    trimmed,
)
from agenttel_server.platform.destinations import NOT_ALLOWED_MESSAGE, UNDELIVERABLE_MESSAGE
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher

logger = logging.getLogger(__name__)

NO_MAIL_SERVER_MESSAGE = "No mail server is set for this channel"
BAD_ADDRESS_MESSAGE = "This channel's address can't be used: save it again"
TOO_MANY_ADDRESSES_MESSAGE = f"This channel names more than {MAX_CHANNEL_ADDRESSES} addresses, so nothing was sent: save it with fewer"
BAD_SENDER_MESSAGE = "This channel's sender can't be used: save it again"
BAD_MESSAGE_MESSAGE = "This message holds text that can't be sent"
REPLY_TOO_LONG_MESSAGE = "The mail server's reply was far too long, so the connection was closed"
# Saving the form as shown keeps what a mask stands for, so these two ask for a new value.
BAD_SECRET_MESSAGE = "This channel's secret can't be used: type a new one and save"
BAD_HEADER_VALUE_MESSAGE = "A header value on this channel can't be sent: type a new one in plain ASCII and save"
NOT_TRIED_MESSAGE = "Every channel of this type had already stopped answering, so this wasn't tried"
_TIMEOUTS_IN_A_ROW_TO_GIVE_UP = 2


@dataclass
class GivenUp:
    """For a caller sending to many people: the channels not worth trying again, so a dead mail server costs one person's wait, not everyone's.

    A failure before any recipient came up gives up at once: the next person would get the
    same. A timeout after that can be about this one address (a tarpit, a recipient check),
    so it takes two in a row.
    """

    channels: set[str] = field(default_factory=set)
    reason: str | None = None  # what the first channel given up on said, in plain words
    deadline: float | None = None  # by ``monotonic``: past it no further channel is started, so one person overruns by one channel at most
    _timeouts_in_a_row: dict[str, int] = field(default_factory=dict)

    def out_of_time(self) -> bool:
        return self.deadline is not None and monotonic() >= self.deadline

    def note(self, channel: NotificationChannel, outcome: DeliveryOutcome) -> None:
        in_a_row = self._timeouts_in_a_row.get(channel.id, 0) + 1 if outcome.problem == "timeout" else 0
        self._timeouts_in_a_row[channel.id] = in_a_row
        if not outcome.delivered and (outcome.before_any_recipient or in_a_row >= _TIMEOUTS_IN_A_ROW_TO_GIVE_UP):
            self.channels.add(channel.id)
            self.reason = self.reason or describe_test(channel, outcome)


class NotificationService:
    """Dispatches notifications through enabled channels and persists delivery records.

    Supported channel types:
      - in_app: stored in notification_history (always available)
      - slack: Slack incoming webhook
      - email: SMTP email
      - webhook: generic HTTP POST webhook
    """

    def __init__(self) -> None:
        self._dispatchers = {
            "slack": SlackDispatcher(),
            "email": EmailDispatcher(),
            "webhook": WebhookDispatcher(),
        }

    async def send(
        self,
        channel_type: str,
        recipient: str,
        subject: str,
        body: str,
        *,
        event_type: InboxEventType = "system",
        severity: InboxSeverity = "info",
        link: str = "",
        once: bool = False,
        given_up: GivenUp | None = None,
    ) -> NotificationRecord:
        """Send a notification and persist the delivery record.

        If there are enabled channels of the given type, dispatch through each.
        Otherwise it is delivered in the app: recorded as ``in_app``, so it
        shows in the inbox (the bell) instead of being recorded as sent to a
        channel that doesn't exist.

        ``once`` is for a message to a person rather than to whoever each channel
        names: the first channel that delivers it is enough, so the record is sent
        if any channel delivered it, and the person gets one copy. Otherwise any
        channel failing marks the record failed.

        ``given_up`` is for a caller sending to many people: a channel it gives up on is
        skipped for as long as the caller keeps passing it. With every channel skipped,
        nothing was tried, and the record says so.

        A record that can't be saved doesn't change what was delivered: that is logged.
        In the app, the record is the delivery, so there it raises.

        ``event_type``, ``severity`` and ``link`` are what the inbox shows. Text Postgres
        can't hold (half a surrogate pair, a NUL) doesn't stop the alert: it is replaced.
        """
        recipient, subject, body, link = _storable(recipient), _storable(subject), _storable(body), _storable(link)
        channels = await storage.list_channels()
        matched = [
            ch for ch in channels
            if ch.channel_type == channel_type and ch.enabled
        ]

        status = "sent"
        error: str | None = None
        left_out = refused_by_server = 0
        tried = False

        if matched:
            # Dispatch through every matching enabled channel.
            # If *any* channel dispatch fails, mark the overall record as failed.
            for ch in matched:
                if given_up is not None and (ch.id in given_up.channels or given_up.out_of_time()):
                    continue
                tried = True
                outcome = await self._dispatch(ch, recipient, subject, body)
                if given_up is not None:
                    given_up.note(ch, outcome)
                left_out += outcome.left_out
                refused_by_server += outcome.refused_by_server
                if outcome.delivered and once:
                    status, error = "sent", None
                    break
                if not outcome.delivered:
                    status = "failed"
                    error = error or describe_test(ch, outcome)
            if not tried:
                status, error = "failed", NOT_TRIED_MESSAGE
        elif channel_type != "in_app":
            logger.info("No enabled '%s' channel configured; delivering in the app", channel_type)
            channel_type = "in_app"

        record = NotificationRecord(
            id=str(ULID()),
            channel_type=channel_type,
            recipient=recipient,
            subject=subject,
            body=body,
            status=status,
            error=error,
            event_type=event_type,
            severity=severity,
            link=link,
            note=_delivery_note(left_out, refused_by_server),
        )
        try:
            await storage.save_notification(record)
        except Exception as exc:
            if channel_type == "in_app":
                raise
            logger.error("Couldn't save the record of a notification [%s]: %s", channel_type, type(exc).__name__)

        logger.info(
            "Notification [%s] to %s: %s (id=%s, status=%s)",
            record.channel_type,
            record.recipient,
            record.subject,
            record.id,
            record.status,
        )
        return record

    async def has_channel_left(self, channel_type: str, given_up: GivenUp) -> bool:
        """Whether an enabled channel of this type hasn't been given up on (see ``send``)."""
        return any(
            ch.channel_type == channel_type and ch.enabled and ch.id not in given_up.channels
            for ch in await storage.list_channels()
        )

    async def test_channel(self, channel: NotificationChannel) -> ChannelTestResult:
        """Send one test message through a channel and say, in plain words, what happened.

        One attempt, no retries: someone is waiting on the answer. The message
        names the Slack channel or the host, never the URL or the response body.
        """
        if channel.channel_type == "in_app":
            return ChannelTestResult(delivered=True, message="Delivered to the in-app inbox")
        dispatcher = self._dispatchers.get(channel.channel_type)
        if dispatcher is None:
            return ChannelTestResult(
                delivered=False, message=f"AgentTel can't send to {channel.channel_type} channels",
            )
        outcome = await dispatcher.deliver(
            channel, _test_recipient(channel), "AgentTel test notification",
            "This is a test notification from AgentTel. If you can read it, the channel works.",
        )
        return ChannelTestResult(delivered=outcome.delivered, message=describe_test(channel, outcome))

    async def refusal(self, channel: NotificationChannel) -> str | None:
        """What would stop a delivery through this channel before anything is sent, in plain words, or None. Sends nothing."""
        if channel.channel_type == "in_app":
            return None
        dispatcher = self._dispatchers.get(channel.channel_type)
        if dispatcher is None:
            return f"AgentTel can't send to {channel.channel_type} channels"
        outcome = await dispatcher.refusal(channel)
        return None if outcome is None else describe_test(channel, outcome)

    async def _dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> DeliveryOutcome:
        """Dispatch a notification through a specific channel, and say what happened."""
        if channel.channel_type == "in_app":
            # in_app is handled by persisting the record — nothing extra needed
            return DeliveryOutcome(delivered=True)

        dispatcher = self._dispatchers.get(channel.channel_type)
        if not dispatcher:
            logger.warning("Unknown channel type: %s", channel.channel_type)
            return DeliveryOutcome(delivered=False, problem="error")

        return await dispatcher.deliver_with_retry(channel, recipient, subject, body)


@dataclass(frozen=True)
class ChannelTestResult:
    delivered: bool
    message: str  # plain words for the person who pressed Test


def _storable(text: str) -> str:
    """``text`` as Postgres can hold it and a message can carry it."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _delivery_note(left_out: int, refused_by_server: int) -> str | None:
    """What a record says when a message reached only some of a channel's addresses. Never the addresses: they can hold anything."""
    notes = []
    if left_out == 1:
        notes.append("1 address on this channel isn't one plain address and was left out")
    elif left_out:
        notes.append(f"{left_out} addresses on this channel aren't one plain address and were left out")
    if refused_by_server:
        notes.append(f"The mail server refused {_addresses(refused_by_server)} on this channel")
    return "; ".join(notes) or None


def _addresses(count: int) -> str:
    return f"{count} address{'es' if count > 1 else ''}"


def _recipient(channel: NotificationChannel) -> tuple[tuple[str | int, ...], Any]:
    """Where a test's recipient is in the config, and its value: the Slack channel or first email recipient."""
    config = channel.config
    if channel.channel_type == "slack":
        key = "channel_name" if config.get("channel_name") else "channel"
        return (key,), config.get(key)
    if channel.channel_type == "email":
        key = next((name for name in EMAIL_RECIPIENT_KEYS if config.get(name)), EMAIL_RECIPIENT_KEYS[0])
        value = config.get(key)
        if isinstance(value, (list, tuple)):
            return ((key, 0), value[0]) if value else ((key,), None)
        return (key,), value
    return (), None


def _test_recipient(channel: NotificationChannel) -> str:
    """Who a test goes to: the channel's Slack channel or first email recipient."""
    if channel.channel_type not in ("slack", "email"):
        return "test"
    value = _recipient(channel)[1]
    return str(value) if value else ""


def _shown_recipient(channel: NotificationChannel) -> str | None:
    """The test's recipient when config_display shows it in clear, else None (a URL, an object, a login)."""
    path, value = _recipient(channel)
    if not path or not isinstance(value, str) or not value:
        return None
    shown: Any = mask_config(channel.config, channel.channel_type).get(path[0])
    if len(path) == 2:
        shown = shown[path[1]] if isinstance(shown, list) and len(shown) > path[1] else None
    return value if shown == value else None


def _shown_host(url: Any) -> str | None:
    """The part of a URL's host config_display shows (``hooks.slack.com``, ``example.com``), or None."""
    return shown_host(trimmed(url))


def _target_name(channel: NotificationChannel) -> str:
    """Where a channel sends, as config_display shows it: the Slack channel or recipient in clear, else the host."""
    config = readable_config(channel.config, channel.channel_type)
    if channel.channel_type == "slack":
        return _shown_recipient(channel) or _shown_host(config.get("webhook_url")) or "Slack"
    if channel.channel_type == "email":
        return _shown_recipient(channel) or "the mail server"
    return _shown_host(config.get("url")) or "the webhook"


def describe_test(channel: NotificationChannel, outcome: DeliveryOutcome) -> str:
    """One sentence on a test delivery, e.g. "Delivered to #reliability"."""
    if outcome.problem == "not_allowed":  # never probed: no detail about the destination
        return NOT_ALLOWED_MESSAGE
    if outcome.problem == "another_domain":
        return ANOTHER_DOMAIN_MESSAGE
    if outcome.problem in ("refused_name", "unresolved_name", "lookup_timeout"):  # the same words: see destinations.py
        return UNDELIVERABLE_MESSAGE
    if outcome.problem == "no_mail_server":
        return NO_MAIL_SERVER_MESSAGE
    if outcome.problem == "bad_address":
        return BAD_ADDRESS_MESSAGE
    if outcome.problem == "too_many_addresses":
        return TOO_MANY_ADDRESSES_MESSAGE
    if outcome.problem == "bad_sender":
        return BAD_SENDER_MESSAGE
    if outcome.problem == "bad_message":
        return BAD_MESSAGE_MESSAGE
    if outcome.problem == "bad_secret":
        return BAD_SECRET_MESSAGE
    if outcome.problem == "bad_header_value":
        return BAD_HEADER_VALUE_MESSAGE
    if outcome.problem == "reply_too_long":
        return REPLY_TOO_LONG_MESSAGE
    target = _target_name(channel)
    if outcome.delivered:
        if not outcome.sent_to:
            return f"Delivered to {target}"
        missed = [f"{_addresses(outcome.left_out)} left out"] if outcome.left_out else []
        if outcome.refused_by_server:
            missed.append(f"{_addresses(outcome.refused_by_server)} refused by the mail server")
        said = ", ".join(missed)
        return f"Delivered to {', '.join(outcome.sent_to)}{f' ({said})' if said else ''}"

    is_slack = channel.channel_type == "slack"
    who = "Slack" if is_slack else target
    code = outcome.status_code
    if outcome.problem == "no_target":
        what = "webhook URL" if channel.channel_type in ("slack", "webhook") else "address"
        return f"This channel has no {what} saved"
    if outcome.problem == "bad_config":
        return "This channel's headers can't be read: type them again as header names and values, and save"
    if outcome.problem == "timeout":
        return f"{'The mail server' if channel.channel_type == 'email' else who} didn't answer in time"
    if outcome.problem == "unreachable":
        return f"Couldn't reach {who}"
    if outcome.problem == "http" and code is not None:
        if code in (404, 410):
            return f"{who} said the webhook is gone ({code})"
        if code in (401, 403):
            return f"{who} refused the webhook ({code})"
        if code == 429:
            return f"{who} is rate limiting: try again in a minute ({code})"
        if code >= 500:
            return f"{who} had a server error ({code})"
        return f"{who} didn't accept the message ({code})"
    if channel.channel_type == "email":
        return "The mail server didn't accept the message"
    return f"The test message didn't reach {target}"


_SEVERITY_ALIASES = {"warning": "medium", "warn": "medium", "error": "high", "page": "critical", "ticket": "medium"}


def inbox_severity(value: object) -> InboxSeverity:
    """An agent's severity or risk level as one the inbox shows (unknown values are info)."""
    text = str(value or "").lower()
    text = _SEVERITY_ALIASES.get(text, text)
    return text if text in ("critical", "high", "medium", "low", "info") else "info"  # type: ignore[return-value]


async def warn_about_unusable_senders() -> None:
    """Called at startup: an older email channel whose sender can't be used stops sending, and until someone tests it the log is the only place that says so.

    Names the channel, never the value. A failure here doesn't stop startup.
    """
    try:
        for tenant_id, channel in await storage.list_email_channels_all_tenants():
            sender = channel.config.get(SENDER_KEY)
            if sender is None or (isinstance(sender, str) and not sender.strip()) or clean_sender(sender) is not None:
                continue
            logger.warning(
                "Email channel %s (tenant %s): its %s can't be used, so it doesn't send until someone saves it again",
                channel.id, tenant_id, SENDER_KEY,
            )
    except Exception as exc:
        logger.warning("Couldn't check saved email senders: %s", type(exc).__name__)


# Singleton
notification_service = NotificationService()
