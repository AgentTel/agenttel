"""SMTP email dispatcher.

Which mail server, in this order:

    the channel's own smtp_host ──▶ checked; the channel's port, TLS, login and sender
    the server's SMTP_HOST ───────▶ the install's own tenant only. Not checked (the operator
                                    set it); the server's port, TLS, login and sender. Nothing
                                    a channel saves touches them: it could send the operator's
                                    login in clear, or mail as anyone through the operator's relay
    localhost:587 ────────────────▶ the install's own tenant, once the install allows
                                    localhost; the channel's settings
    none of those ────────────────▶ "No mail server is set for this channel": no attempt, no retry

Any other tenant, and a send with no tenant in context, gets the last line unless its
channel has an smtp_host of its own: otherwise any tenant's admin could mail any address
through the operator's relay, with their own text in a service name. Addresses are a
tenant's to choose, so filtering them can't close that.

Who it goes to: the address the caller named (a digest, a Test), or the channel's own
when the caller named a role (agents send to "ops-team"). Every address is checked here
too, since older rows exist: one that isn't plain isn't sent to.
"""

from __future__ import annotations

import asyncio
import logging
import smtplib
import socket
import ssl
from dataclasses import dataclass
from email.mime.text import MIMEText
from time import monotonic
from typing import Any

from agenttel_server.config import settings
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import (
    EMAIL_RECIPIENT_KEYS,
    email_addresses,
    is_plain_address,
    trimmed,
    uses_tls,
    verifies_tls,
)
from agenttel_server.platform.context import is_install_tenant
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    allowed_addresses,
    install_mail_addresses,
    within_lookup_limit,
)
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome, refused

logger = logging.getLogger(__name__)

_SMTP_TIMEOUT_SECONDS = 10.0
_MIN_CONNECT_SECONDS = 0.1  # however little is left, a connection gets a try
_DEFAULT_SENDER = "agenttel@localhost"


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


@dataclass(frozen=True)
class _MailServer:
    host: str
    port: Any
    addresses: list[str]  # checked, or the server's own: what the connection is pinned to
    config: dict[str, Any]  # the TLS flags, login and sender to use with it


def _install_mail_server(host: str) -> _MailServer:
    """The server's own mail server. Blocks on DNS. Raises ``_NotSendingError``."""
    try:
        addresses = within_lookup_limit(install_mail_addresses, host)
    except (OSError, DestinationRefusedError):
        logger.warning("The server's mail server didn't resolve; not sending")
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="unresolved_name")) from None
    return _MailServer(host, settings.smtp_port, addresses, {
        "use_tls": settings.smtp_use_tls,
        "username": settings.smtp_user,
        "password": settings.smtp_password,
        "from_address": settings.smtp_from or _DEFAULT_SENDER,
    })


def _mail_server(channel: NotificationChannel) -> _MailServer:
    """Who to connect to, in the order at the top of this file. Blocks on DNS. Raises ``_NotSendingError``.

    A missing, null or empty mail server is the server's, or localhost:587, as the
    channel edit check assumes, for the install's own tenant. An install can allow
    that; otherwise nobody chose a mail server, and that is what the channel is told,
    rather than that its destination is refused. Reads the tenant from context: the
    caller's thread has to carry it (``asyncio.to_thread`` does, ``run_in_executor`` doesn't).
    """
    config = channel.config
    own = trimmed(config.get("smtp_host"))
    if not own and not is_install_tenant():
        logger.warning("Email channel %s: no mail server is set for this tenant; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="no_mail_server"))
    if not own and settings.smtp_host.strip():
        return _install_mail_server(settings.smtp_host.strip())
    host = own or "localhost"
    try:
        if not isinstance(host, str):
            raise DestinationRefusedError
        return _MailServer(host, config.get("smtp_port") or 587, within_lookup_limit(allowed_addresses, host), config)
    except DestinationRefusedError as exc:
        if not own:
            logger.warning("Email channel %s: no mail server is set; not sending", channel.id)
            raise _NotSendingError(DeliveryOutcome(delivered=False, problem="no_mail_server")) from None
        logger.warning("Email channel %s: this install doesn't send to its mail server; not sending", channel.id)
        raise _NotSendingError(refused(exc)) from None
    except OSError:
        logger.warning("Email channel %s: its mail server's name didn't resolve; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="unresolved_name")) from None


def _named_addresses(channel: NotificationChannel, recipient: str) -> list[Any]:
    """Who this email is for, unchecked: the address the caller named, or the channel's own when it named a role."""
    if "@" in recipient:
        return email_addresses(recipient)
    for key in EMAIL_RECIPIENT_KEYS:
        value = channel.config.get(key)
        if value:
            return email_addresses(value)
    return []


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
        # to_thread, which carries the context across: _mail_server reads the tenant there.
        return await asyncio.to_thread(self._send_sync, channel, recipient, subject, body)

    def _send_sync(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> DeliveryOutcome:
        try:
            mail = _mail_server(channel)
        except _NotSendingError as stopped:
            return stopped.outcome
        named = _named_addresses(channel, recipient)
        if not named:
            logger.warning("Email channel %s has no address saved; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="no_target")
        to_addresses = list(dict.fromkeys(one for one in named if is_plain_address(one)))
        if len(to_addresses) < len(set(map(str, named))):
            logger.warning("Email channel %s: leaving out an address that isn't one plain address", channel.id)
        if not to_addresses:
            return DeliveryOutcome(delivered=False, problem="bad_address")

        config = mail.config
        msg = MIMEText(body)
        msg["Subject"] = subject
        msg["From"] = config.get("from_address", _DEFAULT_SENDER)
        msg["To"] = ", ".join(to_addresses)

        try:
            with PinnedSMTP(mail.host, mail.port, mail.addresses, _SMTP_TIMEOUT_SECONDS) as server:
                if uses_tls(config):  # as the channel edit check reads it: turning it off is a new destination
                    server.starttls(context=_tls_context(config))
                if config.get("username"):
                    server.login(config["username"], config["password"])
                server.sendmail(msg["From"], to_addresses, msg.as_string())
            logger.info("Email dispatch succeeded for channel %s", channel.id)
            return DeliveryOutcome(delivered=True)
        except Exception as exc:
            # Only the type: a certificate error names the mail server, which can be the server's own.
            logger.error("Email dispatch failed for channel %s: %s", channel.id, type(exc).__name__)
            return DeliveryOutcome(delivered=False, problem="error")
