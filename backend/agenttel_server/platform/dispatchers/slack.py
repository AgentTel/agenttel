"""Slack incoming-webhook dispatcher."""

from __future__ import annotations

import logging

import httpx

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.dispatchers.base import BaseDispatcher

logger = logging.getLogger(__name__)


class SlackDispatcher(BaseDispatcher):
    """Sends notifications via Slack incoming webhook."""

    async def dispatch(
        self,
        channel: NotificationChannel,
        recipient: str,
        subject: str,
        body: str,
    ) -> bool:
        webhook_url = channel.config.get("webhook_url")
        if not webhook_url:
            logger.error(
                "Slack channel %s missing 'webhook_url' in config", channel.id
            )
            return False

        payload: dict = {
            "text": f"*{subject}*\n{body}",
            "channel": recipient,
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(webhook_url, json=payload)

            if resp.is_success:
                logger.info("Slack dispatch succeeded for channel %s", channel.id)
                return True

            logger.warning(
                "Slack webhook returned %d for channel %s",
                resp.status_code,
                channel.id,
            )
            return False
        except httpx.TimeoutException:
            logger.error("Slack dispatch timed out for channel %s", channel.id)
            return False
        except Exception as e:
            logger.exception("Slack dispatch failed for channel %s: %s", channel.id, e)
            return False
