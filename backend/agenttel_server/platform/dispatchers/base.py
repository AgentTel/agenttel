"""Base dispatcher with retry logic."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.destinations import DestinationRefusedError

logger = logging.getLogger(__name__)

DeliveryProblem = Literal[
    "no_target", "no_mail_server", "bad_address", "too_many_addresses", "bad_sender", "bad_message", "not_allowed", "another_domain", "refused_name",
    "unresolved_name", "lookup_timeout", "bad_config", "bad_header_value", "bad_secret", "http", "timeout", "unreachable", "reply_too_long",
    "error",
]

# These stay as they are on the next try: nothing was sent, and trying again sends nothing.
# A name refused for what it resolves to isn't here. It costs what a name that doesn't
# resolve costs, so how long a send takes can't list the names on internal DNS. Each try
# checks it again and connects to nothing refused.
_NOT_RETRIED: frozenset[DeliveryProblem | None] = frozenset({
    "no_target", "no_mail_server", "bad_address", "too_many_addresses", "bad_sender", "bad_message", "bad_config", "bad_header_value", "bad_secret",
    "not_allowed", "another_domain",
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
    """Base class for notification dispatchers."""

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

        Makes up to *max_retries* attempts with delays of 1s, 2s, 4s, ...
        What isn't a failure to deliver stops at once (an address this install doesn't
        send to, no mail server, a message that can't be built): another try would
        end the same way. ``still_wanted`` is asked before each try after the first: once it says no, there is none.
        """
        outcome = DeliveryOutcome(delivered=False, problem="error")
        for attempt in range(1, max_retries + 1):
            try:
                outcome = await self.deliver(channel, recipient, subject, body)
                if outcome.delivered:
                    return outcome
                if outcome.problem in _NOT_RETRIED:
                    return outcome
                logger.warning(
                    "Dispatch attempt %d/%d returned failure for channel %s",
                    attempt,
                    max_retries,
                    channel.id,
                )
            except Exception as e:
                outcome = DeliveryOutcome(delivered=False, problem="error")
                # Only the type, and no trace: an HTTP or mail error can quote a header or a login.
                logger.error(
                    "Dispatch attempt %d/%d raised for channel %s: %s",
                    attempt,
                    max_retries,
                    channel.id,
                    type(e).__name__,
                )

            if attempt < max_retries:
                delay = 2 ** (attempt - 1)  # 1, 2, 4, ...
                logger.info("Retrying in %ds ...", delay)
                await asyncio.sleep(delay)
                if still_wanted is not None and not await still_wanted():
                    return outcome

        logger.error(
            "All %d dispatch attempts exhausted for channel %s",
            max_retries,
            channel.id,
        )
        return outcome
