"""Notification service — persists and dispatches notifications via configured channels."""

from __future__ import annotations

import logging

from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.notification import (
    InboxEventType,
    InboxSeverity,
    NotificationChannel,
    NotificationRecord,
)
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher

logger = logging.getLogger(__name__)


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
    ) -> NotificationRecord:
        """Send a notification and persist the delivery record.

        If there are enabled channels of the given type, dispatch through each.
        Otherwise it is delivered in the app: recorded as ``in_app``, so it
        shows in the inbox (the bell) instead of being recorded as sent to a
        channel that doesn't exist.

        ``event_type``, ``severity`` and ``link`` are what the inbox shows.
        """
        channels = await storage.list_channels()
        matched = [
            ch for ch in channels
            if ch.channel_type == channel_type and ch.enabled
        ]

        status = "sent"

        if matched:
            # Dispatch through every matching enabled channel.
            # If *any* channel dispatch fails, mark the overall record as failed.
            all_ok = True
            for ch in matched:
                ok = await self._dispatch(ch, recipient, subject, body)
                if not ok:
                    all_ok = False
            if not all_ok:
                status = "failed"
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
            event_type=event_type,
            severity=severity,
            link=link,
        )
        await storage.save_notification(record)

        logger.info(
            "Notification [%s] to %s: %s (id=%s, status=%s)",
            record.channel_type,
            record.recipient,
            record.subject,
            record.id,
            record.status,
        )
        return record

    async def test_channel(self, channel: NotificationChannel) -> bool:
        """Send a test message through one channel; True if it was delivered."""
        return await self._dispatch(
            channel, "test", "AgentTel test notification",
            "This is a test notification from AgentTel. If you can read it, the channel works.",
        )

    async def _dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> bool:
        """Dispatch a notification through a specific channel.

        Returns True on success, False on failure.
        """
        if channel.channel_type == "in_app":
            # in_app is handled by persisting the record — nothing extra needed
            return True

        dispatcher = self._dispatchers.get(channel.channel_type)
        if not dispatcher:
            logger.warning("Unknown channel type: %s", channel.channel_type)
            return False

        return await dispatcher.dispatch_with_retry(channel, recipient, subject, body)


_SEVERITY_ALIASES = {"warning": "medium", "warn": "medium", "error": "high", "page": "critical", "ticket": "medium"}


def inbox_severity(value: object) -> InboxSeverity:
    """An agent's severity or risk level as one the inbox shows (unknown values are info)."""
    text = str(value or "").lower()
    text = _SEVERITY_ALIASES.get(text, text)
    return text if text in ("critical", "high", "medium", "low", "info") else "info"  # type: ignore[return-value]


# Singleton
notification_service = NotificationService()
