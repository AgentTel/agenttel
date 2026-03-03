"""Notification service — persists and dispatches notifications via configured channels."""

from __future__ import annotations

import logging

from ulid import ULID

from app.data.storage import storage
from app.models.notification import NotificationChannel, NotificationRecord

logger = logging.getLogger(__name__)


class NotificationService:
    """Dispatches notifications through enabled channels and persists delivery records.

    MVP channel support:
      - in_app: stored in notification_history (always available)
      - slack, email, webhook: logged for future integration
    """

    async def send(
        self,
        channel_type: str,
        recipient: str,
        subject: str,
        body: str,
    ) -> NotificationRecord:
        """Send a notification and persist the delivery record.

        If there are enabled channels of the given type, dispatch through each.
        Otherwise fall back to in_app storage.
        """
        channels = await storage.list_channels()
        matched = [
            ch for ch in channels
            if ch.channel_type == channel_type and ch.enabled
        ]

        status = "sent"
        dispatched_type = channel_type

        if matched:
            for ch in matched:
                await self._dispatch(ch, recipient, subject, body)
        else:
            # No matching enabled channel — store as in_app
            dispatched_type = channel_type
            logger.info(
                "No enabled '%s' channel configured; storing as notification record",
                channel_type,
            )

        record = NotificationRecord(
            id=str(ULID()),
            channel_type=dispatched_type,
            recipient=recipient,
            subject=subject,
            body=body,
            status=status,
        )
        await storage.save_notification(record)

        logger.info(
            "Notification [%s] to %s: %s (id=%s)",
            record.channel_type,
            record.recipient,
            record.subject,
            record.id,
        )
        return record

    async def _dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> None:
        """Dispatch a notification through a specific channel.

        MVP: all external channels just log.  Production would call
        Slack API, SMTP, webhook URL, etc.
        """
        if channel.channel_type == "in_app":
            # in_app is handled by persisting the record — nothing extra needed
            return

        # slack, email, webhook — log for now
        logger.info(
            "Dispatching via %s channel '%s' to %s: %s",
            channel.channel_type,
            channel.id,
            recipient,
            subject,
        )


# Singleton
notification_service = NotificationService()
