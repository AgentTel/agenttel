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
tenant's to choose, so filtering them can't close that. Its own smtp_host can't be the
relay either, under any name or address, unless the channel has a login of its own: a relay
that trusts by network would take the tenant's mail, and one that sends only on a login takes
it for that login. A provider's name in SMTP_HOST is one a tenant can have an account with too.
A channel with a username can't skip the login: a server that won't take it fails the send.
Without a login the answer is "This destination isn't allowed".
NOTIFY_ALLOWED_PRIVATE_DESTINATIONS is for the install's own tenant only.

Who it goes to: the address the caller named (a digest, a Test), or the channel's own
when the caller named a role (agents send to "ops-team"). Every address is checked here
too, since older rows exist: one that isn't plain isn't sent to, and the outcome says how
many were left out. A channel's sender is checked the same way; blank is the default.

What the mail server did: an address it refuses isn't counted as sent to, and once it has
taken the message an odd answer to QUIT changes nothing. ``before_any_recipient`` says a
failure came before a recipient did (no connection, no greeting, TLS, the login): a caller
with many to send doesn't try the same mail server again for each.

How long a try takes: each read and write has a socket timeout, but a server sending a reply
one line at a time resets it for ever, and smtplib has no limit on lines. So one try also has
an overall limit (``_TryLimit``), which grows with the addresses it has to name and ends it
whatever the server sends. It is above what a working server can take, up to its cap
(``_try_limit_seconds``). ``frontend/nginx.conf`` counts on it for a digest, which names one.

Where a try runs: on its own threads (``_TRY_POOL``), since one can block for minutes and the default
executor runs every to_thread in the app. A thread can't be cancelled, so cancelling ``deliver`` shuts
the connection instead (``_TryLimit.shut``), which ends what the thread is blocked on.

How much a try holds: smtplib keeps every line of a reply until the last one, and every refusal's
reply until the send ends. So one reply stops at ``_MAX_REPLY_BYTES``, where the connection is shut
and the try ends with its own sentence, and of a refusal only the code and ``_KEPT_REPLY_BYTES`` are
kept. A channel names at most ``MAX_CHANNEL_ADDRESSES``, on save and here, for older rows: over it
nothing is sent. Together those hold a whole try, whatever the server sends, to one reply at the cap
and a short excerpt for each address.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import smtplib
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from email.errors import MessageError
from email.mime.text import MIMEText
from email.utils import parseaddr
from time import monotonic
from typing import Any

from agenttel_server.config import settings
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import (
    EMAIL_RECIPIENT_KEYS,
    MAX_CHANNEL_ADDRESSES,
    SENDER_KEY,
    clean_sender,
    distinct_addresses,
    email_addresses,
    is_plain_address,
    names_another_host,
    trimmed,
    uses_tls,
    verifies_tls,
)
from agenttel_server.platform.context import is_install_tenant
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    LookupTimedOutError,
    allowed_addresses,
    install_mail_addresses,
    names_install_mail,
    reaches_install_mail,
    within_lookup_limit,
)
from agenttel_server.platform.dispatchers.base import (
    BaseDispatcher,
    DeliveryOutcome,
    DeliveryProblem,
    refused,
)

logger = logging.getLogger(__name__)

_SMTP_TIMEOUT_SECONDS = 10.0
# A try's limit (``_try_limit_seconds``). One address: the lookup's 5 s, then 17 steps each just inside the socket
# timeout. Each further address is one more RCPT, which can take as long, so a working server isn't cut for the
# size of a list. The cap is reached at 74 addresses: past it, a server that takes its time over each can run out.
_TRY_DEADLINE_SECONDS = 175.0
_SECONDS_PER_ADDRESS = _SMTP_TIMEOUT_SECONDS
_TRY_DEADLINE_CAP_SECONDS = 900.0
_MIN_CONNECT_SECONDS = 0.1  # however little is left, a connection gets a try
_DEFAULT_SENDER = "agenttel@localhost"
_MAX_REPLY_BYTES = 64 * 1024  # one reply: far above any real answer to EHLO, which is the longest a mail server gives
_KEPT_REPLY_BYTES = 200  # of a recipient's refusal: only its code and whether it came are ever read
_TRY_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mail-try")


class _ReplyTooLongError(Exception):
    """The mail server's reply passed ``_MAX_REPLY_BYTES``. Not an ``OSError``: smtplib would take it for a dropped connection."""


def _try_limit_seconds(addresses: int) -> float:
    """How long one try may take with this many addresses."""
    return min(_TRY_DEADLINE_SECONDS + _SECONDS_PER_ADDRESS * (addresses - 1), _TRY_DEADLINE_CAP_SECONDS)


class _TryLimit:
    """One try's overall limit: when it passes, or ``shut`` is called, the connection is shut, so whatever is blocked on it fails and the try ends."""

    def __init__(self) -> None:
        self._ends_at = 0.0
        self._connection: socket.socket | None = None
        self._timer: threading.Timer | None = None
        self.passed = False

    def count_from(self, started: float, seconds: float) -> None:
        self._ends_at = started + seconds

    def watch(self, connection: socket.socket) -> None:
        """Starts the timer. A duplicate still reaches the connection after STARTTLS has detached the socket it was opened on."""
        self._connection = connection.dup()
        self._timer = threading.Timer(max(self._ends_at - monotonic(), 0), self.shut)
        self._timer.daemon = True
        self._timer.start()
        if self.passed:  # shut while this was connecting
            self.shut()

    def shut(self) -> None:
        self.passed = True
        if self._connection is not None:
            with contextlib.suppress(OSError):  # it may have gone already
                self._connection.shutdown(socket.SHUT_RDWR)

    def end(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer.join()  # so the connection isn't closed under a shut in progress
        if self._connection is not None:
            self._connection.close()


class _RepliesFile:
    """The file smtplib reads replies from, which stops once one reply has been given ``_MAX_REPLY_BYTES``."""

    def __init__(self, file: Any) -> None:
        self._file = file
        self.left = _MAX_REPLY_BYTES

    def readline(self, size: int = -1) -> bytes:
        line = self._file.readline(size)
        self.left -= len(line)
        if self.left < 0:
            raise _ReplyTooLongError
        return line

    def close(self) -> None:
        self._file.close()


class PinnedSMTP(smtplib.SMTP):
    """SMTP that connects only to addresses already checked, so a name can't change its answer after the check.

    ``host`` stays the name given: STARTTLS sends it and checks the certificate against it. The
    connection goes to ``limit`` as soon as it is open, since a greeting that never ends blocks ``__init__``.
    """

    def __init__(self, host: str, port: Any, addresses: list[str], timeout: float, limit: _TryLimit) -> None:
        self._addresses = addresses
        self._limit = limit
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host: str, port: Any, timeout: float) -> socket.socket:
        """Tries each address with a share of the time, so all of them together stay within ``timeout``."""
        last_error: OSError | None = None
        deadline = monotonic() + timeout
        for position, address in enumerate(self._addresses):
            share = max(deadline - monotonic(), _MIN_CONNECT_SECONDS) / (len(self._addresses) - position)
            try:
                connection = socket.create_connection((address, port), share, self.source_address)
            except OSError as exc:  # no route, or dropped: try the next address
                last_error = exc
                continue
            self._limit.watch(connection)
            return connection
        raise last_error or OSError("no address to connect to")

    def getreply(self) -> tuple[int, bytes]:
        """smtplib's, held to ``_MAX_REPLY_BYTES``: it keeps every line it is sent, and has no limit on how many.

        STARTTLS and a close drop the file, so each socket gets its own. One line too long for smtplib is the same thing.
        """
        if self.file is None:
            self.file = _RepliesFile(self.sock.makefile("rb"))
        self.file.left = _MAX_REPLY_BYTES
        try:
            return super().getreply()
        except _ReplyTooLongError:
            self.close()
            raise
        except smtplib.SMTPResponseException as exc:  # it has closed the connection by now
            raise _ReplyTooLongError from exc

    def rcpt(self, recip: str, options: Any = ()) -> tuple[int, bytes]:
        """smtplib's, with a short excerpt of the reply: ``sendmail`` holds every refusal's until it ends."""
        code, reply = super().rcpt(recip, options)
        return code, reply[:_KEPT_REPLY_BYTES]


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
    config: dict[str, Any]  # the TLS flags and login to use with it
    sender: str


def _lookup_timed_out() -> DeliveryOutcome:
    return DeliveryOutcome(delivered=False, problem="lookup_timeout", before_any_recipient=True)


def _install_mail_server(host: str) -> _MailServer:
    """The server's own mail server. Blocks on DNS. Raises ``_NotSendingError``."""
    try:
        addresses = within_lookup_limit(install_mail_addresses, host)
    except LookupTimedOutError:
        logger.warning("The server's mail server's name didn't answer in time; not sending")
        raise _NotSendingError(_lookup_timed_out()) from None
    except (OSError, DestinationRefusedError):
        logger.warning("The server's mail server didn't resolve; not sending")
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="unresolved_name")) from None
    return _MailServer(host, settings.smtp_port, addresses, {
        "use_tls": settings.smtp_use_tls,
        "username": settings.smtp_user,
        "password": settings.smtp_password,
    }, clean_sender(settings.smtp_from) or settings.smtp_from or _DEFAULT_SENDER)


def _channels_sender(channel: NotificationChannel) -> str:
    """Who a channel's own mail server sends as. Blank is the default. Raises ``_NotSendingError``: older rows weren't checked on save."""
    value = channel.config.get(SENDER_KEY)
    if value is None or (isinstance(value, str) and not value.strip()):
        return _DEFAULT_SENDER
    sender = clean_sender(value)
    if sender is None:
        logger.warning("Email channel %s: its sender can't be used; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="bad_sender"))
    return sender


def _channels_mail_addresses(host: str, *, own: bool, logs_in: bool) -> list[str]:
    """The addresses to connect to for a channel's mail server. Blocks on DNS.

    Another tenant's own mail server can't be the install's without a login: see the top of this file.
    """
    tenant_is_named = own and not logs_in and not is_install_tenant()
    if tenant_is_named and names_install_mail(host):
        raise DestinationRefusedError
    addresses = within_lookup_limit(allowed_addresses, host)
    if tenant_is_named and reaches_install_mail(addresses):
        raise DestinationRefusedError
    return addresses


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
    if isinstance(host, str) and names_another_host(host):  # it isn't refused for where it is: older rows weren't checked on save
        logger.warning("Email channel %s: its mail server's name has to be written in its xn-- form; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="another_domain"))
    try:
        if not isinstance(host, str):
            raise DestinationRefusedError
        return _MailServer(host, config.get("smtp_port") or 587, _channels_mail_addresses(host, own=bool(own), logs_in=bool(config.get("username"))), config, _channels_sender(channel))
    except DestinationRefusedError as exc:
        if not own:
            logger.warning("Email channel %s: no mail server is set; not sending", channel.id)
            raise _NotSendingError(DeliveryOutcome(delivered=False, problem="no_mail_server")) from None
        logger.warning("Email channel %s: this install doesn't send to its mail server; not sending", channel.id)
        raise _NotSendingError(refused(exc)) from None
    except LookupTimedOutError:
        logger.warning("Email channel %s: its mail server's name didn't answer in time; not sending", channel.id)
        raise _NotSendingError(_lookup_timed_out()) from None
    except OSError:
        logger.warning("Email channel %s: its mail server's name didn't resolve; not sending", channel.id)
        raise _NotSendingError(DeliveryOutcome(delivered=False, problem="unresolved_name")) from None


def _channels_addresses(channel: NotificationChannel) -> list[Any]:
    """The addresses a channel's own row names, unchecked."""
    for key in EMAIL_RECIPIENT_KEYS:
        value = channel.config.get(key)
        if value:
            return email_addresses(value)
    return []


def _named_addresses(channel: NotificationChannel, recipient: str) -> list[Any]:
    """Who this email is for, unchecked: the address the caller named, or the channel's own when it named a role."""
    return email_addresses(recipient) if "@" in recipient else _channels_addresses(channel)


def _one_line(subject: str) -> str:
    """A subject on one line: a header can't hold a break, and a custom rule's name can reach this."""
    return " ".join(line.strip() for line in subject.splitlines() if line.strip())


def _message(subject: str, body: str, sender: str, to_addresses: list[str]) -> str:
    """The message as it goes out. Raises ``ValueError`` or ``MessageError`` for text that can't be encoded."""
    subject = _one_line(subject)
    subject.encode("utf-8"), body.encode("utf-8")  # half a surrogate pair goes no further
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(to_addresses)
    return msg.as_string()


def _timed_out(exc: Exception) -> bool:
    """smtplib reports a read that timed out as ``SMTPServerDisconnected``, raised while handling the timeout."""
    return isinstance(exc, TimeoutError) or isinstance(exc.__context__, TimeoutError)


def _problem(exc: Exception, limit: _TryLimit) -> DeliveryProblem:
    """What ended a try that didn't get as far as the mail server taking the message."""
    if isinstance(exc, _ReplyTooLongError):
        return "reply_too_long"
    return "timeout" if limit.passed or _timed_out(exc) else "error"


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
        limit = _TryLimit()
        carry_context = contextvars.copy_context().run  # _mail_server reads the tenant there, and an executor doesn't carry it
        try:
            return await asyncio.get_running_loop().run_in_executor(
                _TRY_POOL, carry_context, self._send_sync, channel, recipient, subject, body, limit,
            )
        except asyncio.CancelledError:
            limit.shut()
            raise

    def _send_sync(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
        limit: _TryLimit | None = None,
    ) -> DeliveryOutcome:
        started = monotonic()  # a try's limit counts from here, so the lookups count
        try:
            mail = _mail_server(channel)
        except _NotSendingError as stopped:
            return stopped.outcome
        named = _named_addresses(channel, recipient)
        if not named:
            logger.warning("Email channel %s has no address saved; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="no_target")
        # Older rows weren't counted on save. A Test or a digest names fewer, and goes by the row too, or a Test would pass a channel whose alerts can't go.
        if max(len(named), len(_channels_addresses(channel))) > MAX_CHANNEL_ADDRESSES:
            logger.warning("Email channel %s names too many addresses; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="too_many_addresses", before_any_recipient=True)
        to_addresses = distinct_addresses([one for one in named if is_plain_address(one)])
        left_out = len({str(one) for one in named if not is_plain_address(one)})
        if left_out:
            logger.warning("Email channel %s: leaving out an address that isn't one plain address", channel.id)
        if not to_addresses:
            return DeliveryOutcome(delivered=False, problem="bad_address")

        try:
            message = _message(subject, body, mail.sender, to_addresses)
        except (ValueError, MessageError) as exc:  # nothing was sent, and another try can't build it either
            logger.error("Email channel %s: the message can't be built: %s", channel.id, type(exc).__name__)
            return DeliveryOutcome(delivered=False, problem="bad_message")

        config = mail.config
        limit = limit or _TryLimit()
        limit.count_from(started, _try_limit_seconds(len(to_addresses)))
        reached_recipients = False
        refused_addresses: dict[str, Any] | None = None  # what sendmail returned: it took the message for everyone else
        try:
            with PinnedSMTP(mail.host, mail.port, mail.addresses, _SMTP_TIMEOUT_SECONDS, limit) as server:
                if uses_tls(config):  # as the channel edit check reads it: turning it off is a new destination
                    server.starttls(context=_tls_context(config))
                if config.get("username"):
                    code, answer = server.login(config["username"], config["password"])
                    if code != 235:  # smtplib also takes 503, "already logged in", which a new connection can't be
                        raise smtplib.SMTPAuthenticationError(code, answer)
                server.ehlo_or_helo_if_needed()
                reached_recipients = True
                refused_addresses = server.sendmail(parseaddr(mail.sender)[1] or mail.sender, to_addresses, message)
        except Exception as exc:
            # Only the type: a certificate error names the mail server, which can be the server's own.
            if refused_addresses is None:
                logger.error("Email dispatch failed for channel %s: %s", channel.id, type(exc).__name__)
                return DeliveryOutcome(delivered=False, problem=_problem(exc, limit), before_any_recipient=not reached_recipients)
            logger.warning("Email channel %s: the mail server took the message, then closing failed: %s", channel.id, type(exc).__name__)
        finally:
            limit.end()
        logger.info("Email dispatch succeeded for channel %s", channel.id)
        return DeliveryOutcome(
            delivered=True,
            sent_to=tuple(one for one in to_addresses if one not in refused_addresses),
            left_out=left_out,
            refused_by_server=len(refused_addresses),
        )
