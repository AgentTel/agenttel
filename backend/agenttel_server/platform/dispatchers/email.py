"""SMTP email dispatcher."""

from __future__ import annotations

import asyncio
import logging
import smtplib
import socket
import ssl
from email.mime.text import MIMEText
from time import monotonic
from typing import Any

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import uses_tls, verifies_tls
from agenttel_server.platform.destinations import DestinationRefusedError, allowed_addresses
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome, refused

logger = logging.getLogger(__name__)

_SMTP_TIMEOUT_SECONDS = 10.0
_MIN_CONNECT_SECONDS = 0.1  # however little is left, a connection gets a try


class PinnedSMTP(smtplib.SMTP):
    """SMTP that connects only to addresses already checked, so a name can't change its answer after the check.

    ``host`` stays the name given: STARTTLS sends it and checks the certificate against it.
    """

    def __init__(self, host: str, port: Any, addresses: list[str], timeout: float) -> None:
        self._addresses = addresses
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host: str, port: Any, timeout: float) -> socket.socket:
        """Tries each address with a share of the time, so all of them together stay within ``timeout``."""
        last_error: OSError | None = None
        deadline = monotonic() + timeout
        for position, address in enumerate(self._addresses):
            share = max(deadline - monotonic(), _MIN_CONNECT_SECONDS) / (len(self._addresses) - position)
            try:
                return socket.create_connection((address, port), share, self.source_address)
            except OSError as exc:  # no route, or dropped: try the next address
                last_error = exc
        raise last_error or OSError("no address to connect to")


def _tls_context(config: dict[str, Any]) -> ssl.SSLContext:
    """STARTTLS checks the mail server's certificate and name, unless ``verify_ssl`` is explicitly false."""
    context = ssl.create_default_context()
    if not verifies_tls(config):
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


class _NotSendingError(Exception):
    """What stops this email before anything is sent."""

    def __init__(self, outcome: DeliveryOutcome) -> None:
        super().__init__()
        self.outcome = outcome


def _mail_server(channel: NotificationChannel) -> tuple[str, Any, list[str]]:
    """The host, port and checked addresses to connect to. Blocks on DNS. Raises ``_NotSendingError``.

    A missing, null or empty mail server is localhost:587, as the channel edit check
    assumes. An install can allow that; otherwise nobody chose a mail server, and that
    is what the channel is told, rather than that its destination is refused.
    """
    config = channel.config
    host = config.get("smtp_host") or "localhost"
    try:
        if not isinstance(host, str):
            raise DestinationRefusedError
        return host, config.get("smtp_port") or 587, allowed_addresses(host)
    except DestinationRefusedError as exc:
        if not config.get("smtp_host"):
            logger.warning("Email channel %s: no mail server is set; not sending", channel.id)
            raise _NotSendingError(DeliveryOutcome(delivered=False, problem="no_mail_server")) from None
        logger.warning("Email channel %s: this install doesn't send to its mail server; not sending", channel.id)
        raise _NotSendingError(refused(exc)) from None
    except OSError:
        logger.warning("Email channel %s: its mail server's name didn't resolve; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="unresolved_name")) from None


class EmailDispatcher(BaseDispatcher):
    """Sends notifications via SMTP email.

    Uses the stdlib *smtplib* in a thread executor so the event loop
    is never blocked.
    """

    async def refusal(self, channel: NotificationChannel) -> DeliveryOutcome | None:
        try:
            await asyncio.to_thread(_mail_server, channel)
        except _NotSendingError as stopped:
            return stopped.outcome
        return None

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
        try:
            host, port, addresses = _mail_server(channel)
        except _NotSendingError as stopped:
            return stopped.outcome

        config = channel.config
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = config.get("from_address", "agenttel@localhost")
        msg["To"] = recipient

        try:
            with PinnedSMTP(host, port, addresses, _SMTP_TIMEOUT_SECONDS) as server:
                if uses_tls(config):  # as the channel edit check reads it: turning it off is a new destination
                    server.starttls(context=_tls_context(config))
                if config.get("username"):
                    server.login(config["username"], config["password"])
                server.sendmail(msg["From"], [recipient], msg.as_string())
            logger.info("Email dispatch succeeded for channel %s", channel.id)
            return DeliveryOutcome(delivered=True)
        except Exception as exc:
            logger.error("Email dispatch failed for channel %s: %s", channel.id, exc)
            return DeliveryOutcome(delivered=False, problem="error")
