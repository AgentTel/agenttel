"""Base dispatcher with retry logic."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import ClassVar, Literal

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import delivery_telemetry
from agenttel_server.platform.alert_events import AlertEvent
from agenttel_server.platform.destinations import DestinationRefusedError

logger = logging.getLogger(__name__)

DeliveryProblem = Literal[
    "no_target", "no_mail_server", "bad_address", "too_many_addresses", "bad_sender", "bad_message", "not_allowed", "another_domain", "refused_name",
    "unresolved_name", "lookup_timeout", "bad_config", "bad_header_value", "bad_secret", "http", "timeout", "unreachable", "reply_too_long",
    "events_only", "error",
]

# These stay as they are on the next try: nothing was sent, and trying again sends nothing.
# A name refused for what it resolves to isn't here. It costs what a name that doesn't
# resolve costs, so how long a send takes can't list the names on internal DNS. Each try
# checks it again and connects to nothing refused.
_NOT_RETRIED: frozenset[DeliveryProblem | None] = frozenset({
    "no_target", "no_mail_server", "bad_address", "too_many_addresses", "bad_sender", "bad_message", "bad_config", "bad_header_value", "bad_secret",
    "not_allowed", "another_domain", "events_only",
})


@dataclass(frozen=True)
class DeliveryOutcome:
    """What one delivery attempt did, without the response body or the target URL."""

    delivered: bool
    status_code: int | None = None  # the receiver's HTTP status, when it answered
    problem: DeliveryProblem | None = None  # why it wasn't delivered
    sent_to: tuple[str, ...] = ()  # the addresses a message actually went to, when the dispatcher knows them
    left_out: int = 0  # addresses this channel names that the message didn't go to
    refused_by_server: int = 0  # addresses the mail server refused while it took the message for the others
    before_any_recipient: bool = False  # it failed before a recipient came up: any recipient would fail the same way


def refused(exc: DestinationRefusedError) -> DeliveryOutcome:
    """The outcome for a refused destination: one that a Test can't tell apart from a name that doesn't resolve, if it was a name."""
    return DeliveryOutcome(delivered=False, problem="refused_name" if exc.after_lookup else "not_allowed")


def one_line(subject: str) -> str:
    """A subject on one line: a custom rule's name, with a line break in it, can reach this."""
    return " ".join(line.strip() for line in subject.splitlines() if line.strip())


class BaseDispatcher(ABC):
    """Base class for notification dispatchers.

    A message dispatcher sends a notice (``deliver``). One whose channels keep an alert open until told it ended
    (``takes_events``: PagerDuty) sends alert events instead (``deliver_event``): a trigger, then a resolve with
    the same dedup key, and no message at all.
    """

    # Whether this dispatcher's channels take alert events (platform/alert_events.py) and nothing else.
    takes_events: ClassVar[bool] = False

    def account(self, channel: NotificationChannel) -> str:
        """For a channel that keeps an alert open: what tells the account its alerts are kept in from another, never
        the secret itself. "" for any other."""
        return ""

    async def refusal(self, channel: NotificationChannel) -> DeliveryOutcome | None:
        """What would stop a delivery before anything is sent, or None. Sends nothing, and may ask DNS."""
        return None

    @abstractmethod
    async def dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> bool:
        """Send a notification. Returns True on success, False on failure."""

    async def deliver(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> DeliveryOutcome:
        """One attempt, saying what happened. HTTP dispatchers report the status they got."""
        if await self.dispatch(channel, recipient, subject, body):
            return DeliveryOutcome(delivered=True)
        return DeliveryOutcome(delivered=False, problem="error")

    async def deliver_event(self, channel: NotificationChannel, event: AlertEvent) -> DeliveryOutcome:
        """One attempt at an alert event. A message dispatcher can't take one: nothing is sent."""
        logger.warning("Channel %s can't take alert events", channel.id)
        return DeliveryOutcome(delivered=False, problem="error")

    async def deliver_test(self, channel: NotificationChannel, recipient: str, subject: str, body: str) -> DeliveryOutcome:
        """A channel's Test: one attempt at the test message, unless the dispatcher tests some other way."""
        return await self.deliver(channel, recipient, subject, body)

    def retry_wait(self, outcome: DeliveryOutcome, attempt: int) -> float | None:
        """How long to wait before trying again after ``attempt`` (from 1) ended in ``outcome``; None to stop.

        1 s, 2 s, 4 s, ...; what isn't a failure to deliver stops at once (``_NOT_RETRIED``).
        """
        if outcome.problem in _NOT_RETRIED:
            return None
        return float(2 ** (attempt - 1))

    async def dispatch_with_retry(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
        max_retries: int = 3,
    ) -> bool:
        """``deliver_with_retry``, saying only whether it was delivered."""
        return (await self.deliver_with_retry(channel, recipient, subject, body, max_retries)).delivered

    async def deliver_with_retry(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
        max_retries: int = 3,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
    ) -> DeliveryOutcome:
        """Deliver with exponential backoff retry, and say what the last attempt did.

        Makes up to *max_retries* attempts, waiting as ``retry_wait`` says between them (1s, 2s, 4s, ...).
        What isn't a failure to deliver stops at once (an address this install doesn't
        send to, no mail server, a message that can't be built): another try would
        end the same way. ``still_wanted`` is asked before each try after the first: once it says no, there is none.
        """
        return await self._with_retry(channel, partial(self.deliver, channel, recipient, subject, body), max_retries, still_wanted)

    async def deliver_event_with_retry(
        self, channel: NotificationChannel, event: AlertEvent, max_retries: int = 3,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
    ) -> DeliveryOutcome:
        """``deliver_event``, tried again as ``deliver_with_retry`` tries a message."""
        return await self._with_retry(channel, partial(self.deliver_event, channel, event), max_retries, still_wanted)

    async def _with_retry(
        self,
        channel: NotificationChannel,
        attempt_once: Callable[[], Awaitable[DeliveryOutcome]],
        max_retries: int,
        still_wanted: Callable[[], Awaitable[bool]] | None,
    ) -> DeliveryOutcome:
        """The tries of one send, counted once as it ends (``delivery_telemetry.count_send``)."""
        outcome = await self._tries(channel, attempt_once, max_retries, still_wanted)
        delivery_telemetry.count_send(channel.channel_type, outcome)
        return outcome

    async def _tries(
        self,
        channel: NotificationChannel,
        attempt_once: Callable[[], Awaitable[DeliveryOutcome]],
        max_retries: int,
        still_wanted: Callable[[], Awaitable[bool]] | None,
    ) -> DeliveryOutcome:
        outcome = DeliveryOutcome(delivered=False, problem="error")
        for attempt in range(1, max_retries + 1):
            try:
                with delivery_telemetry.resend(attempt - 1):  # a retry's requests say which retry they are
                    outcome = await attempt_once()
                if outcome.delivered:
                    return outcome
                wait = self.retry_wait(outcome, attempt)
                if wait is None:
                    return outcome
                logger.warning(
                    "Dispatch attempt %d/%d returned failure for channel %s",
                    attempt,
                    max_retries,
                    channel.id,
                )
            except Exception as e:
                outcome = DeliveryOutcome(delivered=False, problem="error")
                wait = self.retry_wait(outcome, attempt)
                # Only the type, and no trace: an HTTP or mail error can quote a header or a login.
                logger.error(
                    "Dispatch attempt %d/%d raised for channel %s: %s",
                    attempt,
                    max_retries,
                    channel.id,
                    type(e).__name__,
                )
                if wait is None:
                    return outcome

            if attempt < max_retries:
                logger.info("Retrying in %ss ...", wait)
                await asyncio.sleep(wait)
                if still_wanted is not None and not await still_wanted():
                    return outcome

        logger.error(
            "All %d dispatch attempts exhausted for channel %s",
            max_retries,
            channel.id,
        )
        return outcome
