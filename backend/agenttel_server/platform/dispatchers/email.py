"""SMTP email dispatcher."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import socket
import ssl
from email.mime.text import MIMEText
from typing import Any

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import uses_tls, verifies_tls
from agenttel_server.platform.destinations import DestinationRefusedError, allowed_addresses
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome

logger = logging.getLogger(__name__)

_SMTP_TIMEOUT_SECONDS = 10.0


class PinnedSMTP(smtplib.SMTP):
    """SMTP that connects only to addresses already checked, so a name can't change its answer after the check.

    ``host`` stays the name given: STARTTLS sends it and checks the certificate against it.
    """

    def __init__(self, host: str, port: Any, addresses: list[str], timeout: float) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host: str, port: Any, timeout: float) -> socket.socket:
        last_error: OSError | None = None
        for address in self._addresses:
            try:
                return socket.create_connection((address, port), timeout, self.source_address)
            except OSError as exc:  # no route to this address family: try the next address
                last_error = exc
        raise last_error or OSError("no address to connect to")


def _tls_context(config: dict[str, Any]) -> ssl.SSLContext:
    """STARTTLS checks the mail server's certificate and name, unless ``verify_ssl`` is explicitly false."""
    context = ssl.create_default_context()
    if not verifies_tls(config):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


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
        return (await self.deliver(channel, recipient, subject, body)).delivered

    async def deliver(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> DeliveryOutcome:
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
    ) -> DeliveryOutcome:
        config = channel.config
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = config.get("from_address", "agenttel@localhost")
        msg["To"] = recipient

        # A missing, null or empty mail server is localhost:587, as the channel edit check assumes.
        host = config.get("smtp_host") or "localhost"
        port = config.get("smtp_port") or 587
        try:
            if not isinstance(host, str):
                raise DestinationRefusedError
            addresses = allowed_addresses(host)
            with PinnedSMTP(host, port, addresses, _SMTP_TIMEOUT_SECONDS) as server:
                if uses_tls(config):  # as the channel edit check reads it: turning it off is a new destination
                    server.starttls(context=_tls_context(config))
                if config.get("username"):
                    server.login(config["username"], config["password"])
                server.sendmail(msg["From"], [recipient], msg.as_string())
            logger.info("Email dispatch succeeded for channel %s", channel.id)
            return DeliveryOutcome(delivered=True)
        except DestinationRefusedError:
            logger.warning("Email channel %s: this install doesn't send to its mail server; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="not_allowed")
        except Exception as exc:
            logger.error("Email dispatch failed for channel %s: %s", channel.id, exc)
            return DeliveryOutcome(delivered=False, problem="error")
