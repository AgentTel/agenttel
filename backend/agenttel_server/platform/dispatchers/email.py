"""SMTP email dispatcher."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.mime.text import MIMEText

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import uses_tls
from agenttel_server.platform.dispatchers.base import BaseDispatcher

logger = logging.getLogger(__name__)


class EmailDispatcher(BaseDispatcher):
    """Sends notifications via SMTP email.

    Uses the stdlib *smtplib* in a thread executor so the event loop
    is never blocked.
    """

    async def dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> bool:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, self._send_sync, channel, recipient, subject, body
        )

    def _send_sync(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> bool:
        config = channel.config
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = config.get("from_address", "agenttel@localhost")
        msg["To"] = recipient

        try:
            # A missing, null or empty mail server is localhost:587, as the channel edit check assumes.
            with smtplib.SMTP(
                config.get("smtp_host") or "localhost",
                config.get("smtp_port") or 587,
            ) as server:
                if uses_tls(config):  # as the channel edit check reads it: turning it off is a new destination
                    server.starttls()
                if config.get("username"):
                    server.login(config["username"], config["password"])
                server.sendmail(msg["From"], [recipient], msg.as_string())
            logger.info("Email dispatch succeeded for channel %s", channel.id)
            return True
        except Exception as exc:
            logger.error("Email dispatch failed for channel %s: %s", channel.id, exc)
            return False
