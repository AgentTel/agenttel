"""Notification service — sends alerts via Slack, email, etc."""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Notification:
    channel: str  # "slack", "email", "webhook"
    recipient: str
    subject: str
    body: str


class NotificationService:
    """MVP: Logs notifications.  Production: Slack/email integration."""

    def __init__(self) -> None:
        self._sent: list[Notification] = []

    async def send(self, notification: Notification) -> None:
        # MVP: just log it
        logger.info(
            "Notification [%s] to %s: %s",
            notification.channel,
            notification.recipient,
            notification.subject,
        )
        self._sent.append(notification)

    @property
    def recent(self) -> list[Notification]:
        return self._sent[-20:]


# Singleton
notification_service = NotificationService()
