"""Notification service — persists and dispatches notifications via configured channels.

Who gets what is decided here, and no agent names a channel type for an alert of its own:

    send_alert ──▶ the bell, always ──▶ critical or high: every channel the tenant has on, each on its own
                                    └─▶ ``every_channel`` (a request for approval): the same, however bad it is
               └─▶ a channel that pages (PagerDuty): only an SLO alert's ``page``, its trigger or resolve, never anything else
    send_later ──▶ one channel type, in the background (a custom agent's own list of types)
    send ────────▶ one channel type, waited for (a notice in the app, the digest)

An alert some got and others didn't: each channel answers for itself. One that took the alert is never
sent it again; one that failed, after the three tries a send makes, is owed it, and it's raised again for that one
alone (``OwedAlert``): a burn alert by its agent for as long as it fires, a budget warning by its agent while it
still holds, for a day at most, a request for approval by a sweep for as long as it waits on
a person. The bell is one more that can have it or be owed it. No answer counts as not sent: a receiver that
took the alert and whose answer was lost can get a second, rather than nobody knowing whether it got one.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from collections import Counter, deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from time import monotonic
from typing import Any, Protocol, TypeVar

from ulid import ULID

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import (
    InboxEventType,
    InboxSeverity,
    NotificationChannel,
    NotificationRecord,
)
from agenttel_server.platform.alert_events import AlertEvent, pages, sent_dedup_key
from agenttel_server.platform.channel_secrets import (
    ANOTHER_DOMAIN_MESSAGE,
    EMAIL_RECIPIENT_KEYS,
    MAX_CHANNEL_ADDRESSES,
    PAGERDUTY_KEYED,
    SENDER_KEY,
    SLACK_CHANNEL_KEYS,
    clean_sender,
    mask_config,
    readable_config,
    shown_host,
    slack_channel_key,
    trimmed,
)
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.destinations import NOT_ALLOWED_MESSAGE, UNDELIVERABLE_MESSAGE
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.pagerduty import OpenTestAlert, PagerDutyDispatcher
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
# PagerDuty's own words: its host is fixed, so they name PagerDuty and the key, never "this destination".
PAGERDUTY = "PagerDuty"
PAGERDUTY_NO_KEY_MESSAGE = "This channel has no integration key saved"
PAGERDUTY_BAD_REGION_MESSAGE = "This channel's service region can't be used: choose US or EU and save"
PAGERDUTY_REFUSED_MESSAGE = "PagerDuty refused the alert: check the integration key and the service region ({code})"
PAGERDUTY_EVENTS_ONLY_MESSAGE = "PagerDuty gets burn alerts only, so this wasn't sent there"
PAGERDUTY_TEST_DELIVERED_MESSAGE = "PagerDuty took a test alert and its resolve: the service shows one alert, already resolved"
PAGERDUTY_TEST_LEFT_OPEN_MESSAGE = (
    "PagerDuty took the test alert but not its resolve, so it's still open: resolve it in PagerDuty. {why}"
)
_PAGERDUTY_REFUSALS = frozenset({400, 401, 403, 404, 410})
TOO_MANY_WAITING_MESSAGE = "Too many notifications were already waiting to go, so this one wasn't tried"
SERVER_STOPPED_MESSAGE = "The server stopped before this finished sending"
_TIMEOUTS_IN_A_ROW_TO_GIVE_UP = 2

# A send from an agent's cycle (``NotificationService.send_later``). The bounds leave room in the mail pool for a Test and a digest.
_SENDS_AT_ONCE = 12
_SENDS_AT_ONCE_PER_TENANT = 8  # it takes several tenants' servers stalling together to hold up anyone else's
_SENDS_AT_ONCE_PER_CHANNEL_TYPE = 2  # for a tenant's ``send_later``: a stalled mail server leaves its Slack messages going
_ALERTS_AT_ONCE_PER_CHANNEL = 1  # a stalled channel holds one slot, so it takes eight of a tenant's to delay its others
_SENDS_WAITING_PER_LINE = 500  # for a tenant's channel, or channel type: a shared outage raises a whole cycle's alerts at once
_SEND_LIMIT_SECONDS = 960.0  # one whole send, from when it starts: one try at its 900 s cap, and the pauses between tries
_STOPPING_GRACE_SECONDS = 5.0

IN_APP = "in_app"  # the bell, as a record's channel type and as one an alert is owed to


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


_Work = Callable[[], Coroutine[Any, Any, None]]
_StillWanted = Callable[[], Coroutine[Any, Any, bool]]
_T = TypeVar("_T")


@dataclass(frozen=True)
class Alert:
    """An alert as a person reads it, and what a channel that pages gets of it.

    ``page``: the alert events (platform/alert_events.py) a channel that opens and closes alerts (PagerDuty) is
    sent in place of the words, one per outage: a trigger as a burn alert fires, a resolve as its outage ends. An alert
    with none, a request for approval or any notice, doesn't go to such a channel at all.
    """

    subject: str
    body: str
    severity: InboxSeverity
    link: str
    page: tuple[AlertEvent, ...] = ()


def channel_and_account(to: str) -> tuple[str, str]:
    """A recipient's channel id, or ``IN_APP``, and the account of one that keeps an alert open, "" for any other
    (``NotificationService.recipient``)."""
    channel_id, _, account = to.partition("@")
    return channel_id, account


class OwedAlert(Protocol):
    """An agent's alert, or a request for approval, and who still has to get it. ``to`` is a channel's id, or
    ``IN_APP`` for the bell; for a channel that keeps an alert open, its id and account (``recipient``).

    Who has it is kept where it outlives a restart: where the agent keeps when it last alerted, or on the request.
    """

    def owed(self, to: str) -> Alert | None:
        """What ``to`` hasn't been sent of this alert, or None when it has it all."""

    async def still_wanted(self, to: str) -> bool:
        """Whether what's on its way to ``to`` still stands: False once a later alert about the same has gone there, or
        the request is answered or closed."""

    async def taken(self, to: str) -> bool:
        """What ``to`` was owed is on its way: it's owed nothing from here on, so nothing sends it a second copy meanwhile.
        False when it isn't this one's to send: another sender has it, or nobody wants it any more. Then nothing goes."""

    async def not_sent(self, to: str) -> None:
        """It didn't reach ``to``, which is owed it again."""


@dataclass(frozen=True)
class _WaitingSend:
    context: contextvars.Context
    send: _Work
    not_sent: _Work
    at_once: int


@dataclass(frozen=True)
class _Message:
    """What ``send`` takes, for a send that starts later."""

    channel_type: str
    recipient: str
    subject: str
    body: str
    event_type: InboxEventType
    severity: InboxSeverity
    link: str
    page: tuple[AlertEvent, ...] = ()


def due_again(raised_at: datetime, missed_at: datetime, now: datetime, longest: timedelta) -> bool:
    """Whether it's time to try someone again who missed an alert. The wait is half the time it had been out when it
    last missed them, none to speak of for a blip, and at most ``longest``."""
    return now - missed_at >= min((missed_at - raised_at) / 2, longest)


async def _note(told: Callable[[str], Coroutine[Any, Any, _T]], to: str) -> _T | None:
    """Tells an alert what became of it, and gives its answer: None from one that can't write that down, which
    doesn't stop the alert going out."""
    try:
        return await told(to)
    except Exception as exc:
        logger.warning("Couldn't keep who an alert was sent to: %s", type(exc).__name__)
        return None


class _BackgroundSends:
    """Runs sends off the caller's task: holds the only reference to each, and bounds how many run at once.

    What can't start yet waits here, as what to run and the context to run it in, in one line per
    tenant and channel (an alert) or channel type (``send_later``). A slot that comes free goes to
    the tenant with the fewest running, of equals the one served longest ago, and to its lines in turn:
    many channels, or a long list for one, don't go first through all of theirs.
    """

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[None]] = set()
        self._running: Counter[tuple[str, str]] = Counter()
        self._waiting: dict[tuple[str, str], deque[_WaitingSend]] = {}
        self._last_turn: dict[str, int] = {}  # by tenant, since nothing was last running or waiting
        self._idle: asyncio.Event | None = None

    def add(self, name: str, send: _Work, not_sent: _Work, *, at_once: int) -> bool:
        """Takes ``send``, to run in a copy of this context, and ``not_sent``, to run instead if the server stops first. False when it can't wait.

        ``name`` is this tenant's line for it, which runs ``at_once`` sends at a time.
        """
        line = (get_tenant_id(), name)
        if len(self._waiting.get(line, ())) >= _SENDS_WAITING_PER_LINE:
            return False
        self._waiting.setdefault(line, deque()).append(_WaitingSend(contextvars.copy_context(), send, not_sent, at_once))
        self._start_what_fits()
        return True

    def _start_what_fits(self) -> None:
        while len(self._tasks) < _SENDS_AT_ONCE:
            running = Counter[str]()
            for (tenant_id, _), count in self._running.items():
                running[tenant_id] += count
            ready = [
                line for line, waiting in self._waiting.items()
                if self._running[line] < waiting[0].at_once and running[line[0]] < _SENDS_AT_ONCE_PER_TENANT
            ]
            if not ready:
                return
            line = min(ready, key=lambda one: (running[one[0]], self._last_turn.get(one[0], 0)))  # the first of a tenant's
            self._last_turn[line[0]] = max(self._last_turn.values(), default=0) + 1
            waiting = self._waiting.pop(line)
            next_up = waiting.popleft()
            if waiting:
                self._waiting[line] = waiting  # the back of the line
            self._start(line, next_up.context, next_up.send)

    def _start(self, line: tuple[str, str], context: contextvars.Context, work: _Work) -> None:
        task = context.run(asyncio.create_task, work())  # in that copy: the scheduler has moved on to the next tenant
        self._tasks.add(task)
        self._running[line] += 1
        task.add_done_callback(lambda done: self._finished(done, line))

    def _finished(self, task: asyncio.Task[None], line: tuple[str, str]) -> None:
        self._tasks.discard(task)
        self._running[line] -= 1
        if not self._running[line]:
            del self._running[line]
        if not task.cancelled() and task.exception() is not None:  # only the type: a mail error can quote a login
            logger.warning("A notification sent in the background failed: %s", type(task.exception()).__name__)
        self._start_what_fits()
        if not self._tasks and not self._waiting:
            self._last_turn.clear()
            if self._idle is not None:
                self._idle.set()

    async def stop(self, grace_seconds: float) -> None:
        """Lets what is here finish for ``grace_seconds``. Then what is running is cancelled, and what hasn't started says so."""
        await asyncio.sleep(0)  # a send cancelled before its first step couldn't say so
        if self._tasks or self._waiting:
            self._idle = asyncio.Event()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._idle.wait(), grace_seconds)
            self._idle = None
        waiting, self._waiting = self._waiting, {}
        for task in self._tasks:
            task.cancel()
        for line, sends in waiting.items():
            for one in sends:
                self._start(line, one.context, one.not_sent)
        if self._tasks:
            await asyncio.wait(self._tasks, timeout=_STOPPING_GRACE_SECONDS)


class NotificationService:
    """Dispatches notifications through enabled channels and persists delivery records.

    Supported channel types:
      - in_app: stored in notification_history (always available)
      - slack: Slack incoming webhook
      - email: SMTP email
      - webhook: generic HTTP POST webhook
      - pagerduty: PagerDuty Events API v2, an SLO alert's page events only (``takes_events``)
    """

    def __init__(self) -> None:
        self._dispatchers = {
            "slack": SlackDispatcher(),
            "email": EmailDispatcher(),
            "webhook": WebhookDispatcher(),
            "pagerduty": PagerDutyDispatcher(),
        }
        self._background = _BackgroundSends()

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
        within_seconds: float | None = None,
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

        ``within_seconds`` holds the whole send to that long. What it cuts counts as a
        timeout, on the record too, and a channel not started by then isn't tried.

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
        ends_at = None if within_seconds is None else monotonic() + within_seconds

        if matched:
            # Dispatch through every matching enabled channel.
            # If *any* channel dispatch fails, mark the overall record as failed.
            for ch in matched:
                if given_up is not None and (ch.id in given_up.channels or given_up.out_of_time()):
                    continue
                tried = True
                outcome = await self._dispatch_until(ends_at, ch, recipient, subject, body)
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
            note=_delivery_note(error, left_out, refused_by_server),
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

    async def send_later(
        self,
        channel_type: str,
        recipient: str,
        subject: str,
        body: str,
        *,
        event_type: InboxEventType = "system",
        severity: InboxSeverity = "info",
        link: str = "",
    ) -> None:
        """``send``, for an agent's cycle: it doesn't wait for a server a tenant named.

        The scheduler runs every tenant's agents one at a time on one task, so a send awaited
        there holds all of them for as long as one tenant's server likes. This one runs in the
        background, held to ``_SEND_LIMIT_SECONDS``, and its record says what it did. With a
        tenant's sends of this type already at their limit it waits its turn, and past what can wait it isn't
        tried, which its record says too. In the app, or with no channel of the type, which ``send``
        delivers in the app, nothing leaves the backend and the record is the delivery, so that one
        is done by the time this returns, and can raise as ``send`` does.
        """
        message = _Message(channel_type, recipient, subject, body, event_type, severity, link)
        if channel_type == "in_app" or not any(ch.channel_type == channel_type and ch.enabled for ch in await storage.list_channels()):
            await self._send(message)
            return
        if not self._background.add(
            channel_type, partial(self._send_within_limit, message), partial(self._record_not_sent, message, SERVER_STOPPED_MESSAGE),
            at_once=_SENDS_AT_ONCE_PER_CHANNEL_TYPE,
        ):
            logger.warning("Too many '%s' notifications are waiting for this tenant; not trying this one", channel_type)
            await self._record_not_sent(message, TOO_MANY_WAITING_MESSAGE)

    async def send_alert(
        self, alert: OwedAlert, *, recipient: str, event_type: InboxEventType, every_channel: bool = False,
    ) -> None:
        """An agent's alert, to everyone still owed it: the bell, and for a critical or high one, or any with
        ``every_channel``, every channel the tenant has on, whatever its type. A channel that pages (PagerDuty)
        gets only an SLO alert's ``page``: nothing at all of an alert without one, or of a request for approval,
        an agent that stopped or any other notice, ``every_channel`` or not (``_pages``).

        The bell first: it waits for nobody's server. Each channel then gets its own send in the
        background, in its own line, with its own limit and its own record, so one that's down or
        stalled neither stops nor delays the others. The module says what happens when one fails.
        Raises only when the channels can't be read; whoever had the alert by then keeps it.
        """
        in_app = alert.owed(IN_APP)
        if in_app is not None:
            await self._hand_over(alert, IN_APP, partial(self._send, _message(IN_APP, recipient, event_type, in_app)))
        for channel in await self.channels_on():
            to = self.recipient(channel)
            owed = alert.owed(to)
            if owed is None or not (every_channel or goes_to_channels(owed.severity)):
                continue
            if self.takes_events(channel) and not _pages(event_type, owed):
                continue
            message = _message(channel.channel_type, recipient, event_type, owed)
            await self._hand_over(alert, to, partial(self._queue_alert, channel.id, to, message, alert))

    def takes_events(self, channel: NotificationChannel) -> bool:
        """Whether a channel opens and closes alerts (PagerDuty): it gets an SLO alert's page events, and nothing else."""
        dispatcher = self._dispatchers.get(channel.channel_type)
        return dispatcher is not None and dispatcher.takes_events

    def recipient(self, channel: NotificationChannel) -> str:
        """Who an alert through this channel is put down as sent to: the channel's id, and for one that keeps an alert
        open the account it's kept in too. With another key it's another recipient, who hasn't had the alert, and so
        it is with an earlier key put back (``PAGERDUTY_KEYED``): its alert was resolved as that key went."""
        account = self.account(channel)
        return f"{channel.id}@{account}{channel.config.get(PAGERDUTY_KEYED) or ''}" if account else channel.id

    def account(self, channel: NotificationChannel) -> str:
        """The account a channel's alerts are kept open in, "" for a channel that keeps none."""
        dispatcher = self._dispatchers.get(channel.channel_type)
        return dispatcher.account(channel) if dispatcher is not None else ""

    async def close_alerts(self, channel: NotificationChannel) -> None:
        """Resolves the alerts a channel's account may hold open, as ``channel`` was before an edit gave it another
        account or it was removed: nothing could resolve them there afterwards. In the background, after what already
        waits for the channel. The burns go on, so a new account gets their alerts on the agent's next cycle."""
        from agenttel_server.platform.slo.burn_events import outage_keys_maybe_open

        if not self.takes_events(channel):
            return
        account = self.account(channel)
        if any(self.account(other) == account for other in await self.channels_on()):
            return  # another channel sends to the same account: its alerts are open for that one too, and it closes them
        keys = await outage_keys_maybe_open(get_tenant_id(), datetime.now(timezone.utc))
        if keys is None:
            logger.warning("Channel %s changed its account or was removed, and its open alerts couldn't be read to resolve them", channel.id)
            return
        for key in sorted(keys):
            event = AlertEvent(action="resolve", dedup_key=key, severity="info", summary="", source="")
            missed = partial(self._not_closed, channel.id)
            if not self._background.add(
                f"channel:{channel.id}", partial(self._close_alert, channel, event), missed, at_once=_ALERTS_AT_ONCE_PER_CHANNEL,
            ):
                await missed()

    async def _close_alert(self, channel: NotificationChannel, event: AlertEvent) -> None:
        outcome = await self._send_event(channel, event)
        if not outcome.delivered:
            await self._not_closed(channel.id)

    async def _not_closed(self, channel_id: str) -> None:
        logger.warning("Channel %s changed its account or was removed, and an alert it left open couldn't be resolved", channel_id)

    async def pages_on(self) -> set[str]:
        """The tenant's channels that are on and page (``takes_events``), as recipients: who a resolve is owed to only
        once an outage has ended."""
        return {self.recipient(channel) for channel in await self.channels_on() if self.takes_events(channel)}

    async def channels_on(self) -> list[NotificationChannel]:
        """The tenant's channels an alert can go to: each one that's on, of a type this server sends to."""
        return [ch for ch in await storage.list_channels() if ch.enabled and ch.channel_type in self._dispatchers]

    async def _hand_over(self, alert: OwedAlert, to: str, send: _Work) -> None:
        """``to`` is down as having it before it's sent, and owed it again if that fails or the server stops here."""
        try:
            if await _note(alert.taken, to) is False:
                return
            await send()
        except BaseException as exc:
            logger.error("Couldn't hand an alert to %s: %s", to, type(exc).__name__)
            await _note(alert.not_sent, to)
            if not isinstance(exc, Exception):
                raise

    async def _queue_alert(self, channel_id: str, to: str, message: _Message, alert: OwedAlert) -> None:
        if not self._background.add(
            f"channel:{channel_id}", partial(self._send_alert_to, channel_id, to, message, alert),
            partial(self._alert_not_sent, to, message, alert, SERVER_STOPPED_MESSAGE),
            at_once=_ALERTS_AT_ONCE_PER_CHANNEL,
        ):
            logger.warning("Too many alerts are waiting for channel %s; not trying this one", channel_id)
            await self._alert_not_sent(to, message, alert, TOO_MANY_WAITING_MESSAGE)

    async def _send_alert_to(self, channel_id: str, to: str, message: _Message, alert: OwedAlert) -> None:
        """One alert through one channel, as it's set up by now. One turned off since gets nothing until it's on
        again, and one whose later alert is also waiting gets that one alone. One that keeps its alerts in another
        account by now (``recipient``) is another recipient, who gets its own."""
        ends_at = monotonic() + _SEND_LIMIT_SECONDS
        try:
            if not await alert.still_wanted(to):  # a read, for some: one that fails, or is cut off, is a miss
                return
            channel = await storage.get_channel(channel_id)
            if channel is None or not channel.enabled:
                await _note(alert.not_sent, to)
                return
            if self.recipient(channel) != to:
                return
            still_wanted = partial(alert.still_wanted, to)
            # A person can answer a request between two tries of one send. A burn alert's tries go on, but not a page's:
            # a trigger after its resolve would open an alert nothing closes, and a late resolve close a new one's.
            check = {"still_wanted": still_wanted} if message.event_type == "approval" else {}
            if self.takes_events(channel):
                outcome = await self._page_until(ends_at, channel, message, partial(self._page_wanted, channel, to, message, alert))
            else:
                outcome = await self._dispatch_until(
                    ends_at, channel, _storable(message.recipient), _storable(message.subject), _storable(_with_link(message)), **check,
                )
            if not outcome.delivered:
                await _note(alert.not_sent, to)
        except asyncio.CancelledError:
            await self._alert_not_sent(to, message, alert, SERVER_STOPPED_MESSAGE)
            raise
        except Exception as exc:  # only the type: a mail error can quote a login
            logger.error("An alert to channel %s failed: %s", channel_id, type(exc).__name__)
            outcome = DeliveryOutcome(delivered=False, problem="error")
            channel = NotificationChannel(id=channel_id, channel_type=message.channel_type)
            await _note(alert.not_sent, to)
        error = None if outcome.delivered else describe_test(channel, outcome)
        await self._record(message, error, _delivery_note(error, outcome.left_out, outcome.refused_by_server))

    async def _page_wanted(self, channel: NotificationChannel, to: str, message: _Message, alert: OwedAlert) -> bool:
        """Between a page's tries. Its trigger isn't once the channel has another account or is gone: ``close_alerts`` has
        had its turn or is next, and a resolve goes on, as it closes what the account before holds open."""
        if not await alert.still_wanted(to):
            return False
        if all(event.action == "resolve" for event in message.page):
            return True
        now = await storage.get_channel(channel.id)
        return now is not None and self.recipient(now) == to

    async def _alert_not_sent(self, to: str, message: _Message, alert: OwedAlert, reason: str) -> None:
        await _note(alert.not_sent, to)
        await self._record_not_sent(message, reason)

    async def stop_background_sends(self, *, grace_seconds: float = _STOPPING_GRACE_SECONDS) -> None:
        """Called at shutdown, before storage closes. What can't finish in ``grace_seconds`` ends, and its record says so."""
        await self._background.stop(grace_seconds)

    async def _send(self, message: _Message, **limit: float) -> NotificationRecord:
        return await self.send(
            channel_type=message.channel_type, recipient=message.recipient, subject=message.subject, body=message.body,
            event_type=message.event_type, severity=message.severity, link=message.link, **limit,
        )

    async def _send_within_limit(self, message: _Message) -> None:
        try:
            await self._send(message, within_seconds=_SEND_LIMIT_SECONDS)
        except asyncio.CancelledError:
            await self._record_not_sent(message, SERVER_STOPPED_MESSAGE)
            raise

    async def _record_not_sent(self, message: _Message, reason: str) -> None:
        """The record of a send that didn't get as far as saying what it did."""
        await self._record(message, reason, reason)

    async def _record(self, message: _Message, error: str | None, note: str | None) -> None:
        """The record of a send in the background. One that can't be saved is logged, as in ``send``."""
        record = NotificationRecord(
            id=str(ULID()),
            channel_type=message.channel_type,
            recipient=_storable(message.recipient),
            subject=_storable(message.subject),
            body=_storable(message.body),
            status="sent" if error is None else "failed",
            error=error,
            event_type=message.event_type,
            severity=message.severity,
            link=_storable(message.link),
            note=note,
        )
        try:
            await storage.save_notification(record)
        except Exception as exc:
            logger.error("Couldn't save the record of a notification [%s]: %s", message.channel_type, type(exc).__name__)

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
        outcome = await dispatcher.deliver_test(
            channel, _test_recipient(channel), "AgentTel test notification",
            "This is a test notification from AgentTel. If you can read it, the channel works.",
        )
        if channel.channel_type == "pagerduty":
            return ChannelTestResult(delivered=outcome.delivered, message=_pagerduty_test_words(channel, outcome))
        return ChannelTestResult(delivered=outcome.delivered, message=describe_test(channel, outcome))

    async def _dispatch_until(
        self,
        ends_at: float | None,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
        **check: _StillWanted,
    ) -> DeliveryOutcome:
        """``_dispatch``, cut off at ``ends_at`` by ``monotonic``, if there is one."""
        if ends_at is None:
            return await self._dispatch(channel, recipient, subject, body, **check)
        left = ends_at - monotonic()
        if left <= 0:
            return DeliveryOutcome(delivered=False, problem="timeout")
        try:
            return await asyncio.wait_for(self._dispatch(channel, recipient, subject, body, **check), left)
        except asyncio.TimeoutError:
            return DeliveryOutcome(delivered=False, problem="timeout")

    async def _page_until(
        self, ends_at: float, channel: NotificationChannel, message: _Message, still_wanted: _StillWanted,
    ) -> DeliveryOutcome:
        """A message's page events through a channel that pages, one after another, each with the dispatcher's own
        retries, cut off at ``ends_at``. Delivered once each one was: one that fails stops the rest and is the
        outcome, and the whole page is sent again for this channel (a repeat trigger adds to its alert, a repeat
        resolve changes nothing). With no page events, nothing is sent, and nothing counts as delivered."""
        if not pages(message.event_type, message.page):
            return DeliveryOutcome(delivered=False, problem="events_only")
        outcome = DeliveryOutcome(delivered=False, problem="error")
        for event in message.page:
            left = ends_at - monotonic()
            if left <= 0:
                return DeliveryOutcome(delivered=False, problem="timeout")
            try:
                outcome = await asyncio.wait_for(self._send_event(channel, event, still_wanted), left)
            except asyncio.TimeoutError:
                return DeliveryOutcome(delivered=False, problem="timeout")
            if not outcome.delivered:
                return outcome
        return outcome

    async def _send_event(
        self, channel: NotificationChannel, event: AlertEvent, still_wanted: _StillWanted | None = None,
    ) -> DeliveryOutcome:
        """One alert event through a channel that pages, with the dispatcher's own retries. The only way an event
        reaches a dispatcher: it gets the key's hash alone (``sent_dedup_key``), so nothing of the tenant can leave
        with it, and a trigger and the resolves that close it carry the same one."""
        sent = replace(event, dedup_key=sent_dedup_key(event.dedup_key))
        return await self._dispatchers[channel.channel_type].deliver_event_with_retry(channel, sent, still_wanted=still_wanted)

    async def _dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
        **check: _StillWanted,
    ) -> DeliveryOutcome:
        """Dispatch a notification through a specific channel, and say what happened."""
        if channel.channel_type == "in_app":
            # in_app is handled by persisting the record — nothing extra needed
            return DeliveryOutcome(delivered=True)

        dispatcher = self._dispatchers.get(channel.channel_type)
        if not dispatcher:
            logger.warning("Unknown channel type: %s", channel.channel_type)
            return DeliveryOutcome(delivered=False, problem="error")

        return await dispatcher.deliver_with_retry(channel, recipient, subject, body, **check)


@dataclass(frozen=True)
class ChannelTestResult:
    delivered: bool
    message: str  # plain words for the person who pressed Test


def goes_to_channels(severity: InboxSeverity) -> bool:
    """Whether an alert this bad goes to the tenant's channels too. Any other stays in the app."""
    return severity in ("critical", "high")


def _pages(event_type: InboxEventType, alert: Alert) -> bool:
    """Whether a channel that pages gets this alert (``alert_events.pages``): an SLO alert with page events. Never a
    request for approval, a paused agent or any other notice, which carry none."""
    return pages(event_type, alert.page)


def _message(channel_type: str, recipient: str, event_type: InboxEventType, alert: Alert) -> _Message:
    return _Message(channel_type, recipient, alert.subject, alert.body, event_type, alert.severity, alert.link, alert.page)


def _with_link(message: _Message) -> str:
    """The body a channel gets: the bell's, then the page its link leads to, on a line of its own. ``FRONTEND_URL`` says where
    the app is; without it, or with one that isn't an address, there's no such line. The bell has a link of its own."""
    base = settings.frontend_url.strip().rstrip("/")
    if not message.link or not base.startswith(("http://", "https://")):
        return message.body
    return f"{message.body}\n\n{base}{message.link}"


def _storable(text: str) -> str:
    """``text`` as Postgres can hold it and a message can carry it."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _delivery_note(error: str | None, left_out: int, refused_by_server: int) -> str | None:
    """What a saved record says about a delivery: ``note`` is stored and ``error`` isn't, and a send in the background has no caller to read it.

    Why it failed, and whether it reached only some of a channel's addresses. Never the addresses: they can hold anything.
    """
    notes = [error] if error else []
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
        key = slack_channel_key(config) or SLACK_CHANNEL_KEYS[-1]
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
    if channel.channel_type == "pagerduty":
        return PAGERDUTY
    return _shown_host(config.get("url")) or "the webhook"


def describe_test(channel: NotificationChannel, outcome: DeliveryOutcome) -> str:
    """One sentence on a test delivery, e.g. "Delivered to #reliability"."""
    if outcome.problem == "not_allowed":  # never probed: no detail about the destination
        return NOT_ALLOWED_MESSAGE
    if outcome.problem == "another_domain":
        return ANOTHER_DOMAIN_MESSAGE
    if outcome.problem == "events_only":
        return PAGERDUTY_EVENTS_ONLY_MESSAGE
    if outcome.problem in ("refused_name", "unresolved_name", "lookup_timeout"):  # the same words: see destinations.py
        if channel.channel_type == "pagerduty":  # its host is fixed, not typed: name PagerDuty, not "this destination"
            return f"Couldn't reach {PAGERDUTY}"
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
    is_pagerduty = channel.channel_type == "pagerduty"
    who = "Slack" if is_slack else target
    code = outcome.status_code
    if outcome.problem == "no_target":
        if is_pagerduty:
            return PAGERDUTY_NO_KEY_MESSAGE
        what = "webhook URL" if channel.channel_type in ("slack", "webhook") else "address"
        return f"This channel has no {what} saved"
    if outcome.problem == "bad_config":
        if is_pagerduty:
            return PAGERDUTY_BAD_REGION_MESSAGE
        return "This channel's headers can't be read: type them again as header names and values, and save"
    if outcome.problem == "timeout":
        return f"{'The mail server' if channel.channel_type == 'email' else who} didn't answer in time"
    if outcome.problem == "unreachable":
        return f"Couldn't reach {who}"
    if outcome.problem == "http" and code is not None:
        if is_pagerduty and code in _PAGERDUTY_REFUSALS:  # a bad key gets a 400; PagerDuty names no webhook
            return PAGERDUTY_REFUSED_MESSAGE.format(code=code)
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


def _pagerduty_test_words(channel: NotificationChannel, outcome: DeliveryOutcome) -> str:
    """What a PagerDuty Test says: that both went, that the test alert was left open, or why PagerDuty refused it."""
    if outcome.delivered:
        return PAGERDUTY_TEST_DELIVERED_MESSAGE
    if isinstance(outcome, OpenTestAlert):
        return PAGERDUTY_TEST_LEFT_OPEN_MESSAGE.format(why=describe_test(channel, outcome))
    return describe_test(channel, outcome)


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
