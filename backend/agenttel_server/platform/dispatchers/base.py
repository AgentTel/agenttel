"""Base dispatcher with retry logic."""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from agenttel_server.models.notification import NotificationChannel

logger = logging.getLogger(__name__)

DeliveryProblem = Literal["no_target", "not_allowed", "bad_config", "http", "timeout", "unreachable", "error"]


@dataclass(frozen=True)
class DeliveryOutcome:
    """What one delivery attempt did, without the response body or the target URL."""

    delivered: bool
    status_code: int | None = None  # the receiver's HTTP status, when it answered
    problem: DeliveryProblem | None = None  # why it wasn't delivered


class BaseDispatcher(ABC):
    """Base class for notification dispatchers."""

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
        """Dispatch with exponential backoff retry.

        Makes up to *max_retries* attempts with delays of 1s, 2s, 4s, ...
        Returns True if any attempt succeeds, False if all are exhausted.
        """
        for attempt in range(1, max_retries + 1):
            try:
                success = await self.dispatch(channel, recipient, subject, body)
                if success:
                    return True
                logger.warning(
                    "Dispatch attempt %d/%d returned failure for channel %s",
                    attempt,
                    max_retries,
                    channel.id,
                )
            except Exception as e:
                logger.exception(
                    "Dispatch attempt %d/%d raised for channel %s: %s",
                    attempt,
                    max_retries,
                    channel.id,
                    e,
                )

            if attempt < max_retries:
                delay = 2 ** (attempt - 1)  # 1, 2, 4, ...
                logger.info("Retrying in %ds ...", delay)
                await asyncio.sleep(delay)

        logger.error(
            "All %d dispatch attempts exhausted for channel %s",
            max_retries,
            channel.id,
        )
        return False
