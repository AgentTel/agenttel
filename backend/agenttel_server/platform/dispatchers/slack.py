"""Slack incoming-webhook dispatcher."""

from __future__ import annotations

import logging

import httpx

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import readable_config, trimmed
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    check_url,
    delivery_client,
    within_answer_limit,
)
from agenttel_server.platform.dispatchers.base import (
    BaseDispatcher,
    DeliveryOutcome,
    one_line,
    refused,
)

logger = logging.getLogger(__name__)


def _as_text(text: str) -> str:
    """``text`` with the three characters Slack reads as markup escaped, & first: https://docs.slack.dev/messaging/formatting-message-text#escaping

    Names in it come from telemetry and from people. Unescaped, one could hold ``<!channel>``, which
    notifies everyone, or ``<https://bad.example|AgentTel>``, a link that shows other words.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _message(subject: str, body: str) -> str:
    """The subject in bold on the first line, then the body. No caller sends Slack markup, so both are plain text.

    Bold ends at a line break, so the subject goes on one line. Slack has no escape for ``*``: in bold, the one
    in ``GET /files/*`` would end it there and vanish from the name, so a subject that holds one isn't bold.
    A pair of ``*``, ``_`` or ``~`` in a name can still change how its text looks, but notifies nobody and hides no link.
    """
    title = _as_text(one_line(subject))
    return f"{title if '*' in title else f'*{title}*'}\n{_as_text(body)}"


def _named_channel(channel: NotificationChannel) -> str:
    """The Slack channel this channel's own config names (``channel_name``, else ``channel``), or "" for the webhook's own.

    Never the caller's recipient: that is who a message is for in AgentTel ("approvers", "ops-team"), not a Slack
    channel, and a webhook that honours ``channel`` would post it somewhere else or refuse it.
    """
    config = channel.config
    named = trimmed(config.get("channel_name") or config.get("channel"))
    return named if isinstance(named, str) else ""


class SlackDispatcher(BaseDispatcher):
    """Sends notifications via Slack incoming webhook."""

    async def refusal(self, channel: NotificationChannel) -> DeliveryOutcome | None:
        # Only webhook_url: a Slack channel saved with url (as Settings did) reads it as webhook_url.
        webhook_url = trimmed(readable_config(channel.config, "slack").get("webhook_url"))
        if not webhook_url:
            logger.error(
                "Slack channel %s missing 'webhook_url' in config", channel.id
            )
            return DeliveryOutcome(delivered=False, problem="no_target")
        try:
            await check_url(webhook_url)  # nothing is sent, not even a probe; the connection checks again
        except DestinationRefusedError as exc:
            logger.warning("Slack channel %s: this install doesn't send to its webhook; not sending", channel.id)
            return refused(exc)
        except OSError:
            logger.warning("Slack channel %s: its host didn't resolve; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="unresolved_name")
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
        stopped = await self.refusal(channel)
        if stopped is not None:
            return stopped
        webhook_url = trimmed(readable_config(channel.config, "slack")["webhook_url"])

        payload: dict = {"text": _message(subject, body)}
        named = _named_channel(channel)
        if named:  # else the webhook's own channel
            payload["channel"] = named

        try:
            async with delivery_client(status_only=True) as client:
                resp = await within_answer_limit(client.post(webhook_url, json=payload))

            if resp.is_success:
                logger.info("Slack dispatch succeeded for channel %s", channel.id)
                return DeliveryOutcome(delivered=True, status_code=resp.status_code)

            logger.warning(
                "Slack webhook returned %d for channel %s",
                resp.status_code,
                channel.id,
            )
            return DeliveryOutcome(delivered=False, status_code=resp.status_code, problem="http")
        except DestinationRefusedError as exc:
            logger.warning("Slack channel %s: this install doesn't send to its webhook; not sending", channel.id)
            return refused(exc)
        except httpx.TimeoutException:
            logger.error("Slack dispatch timed out for channel %s", channel.id)
            return DeliveryOutcome(delivered=False, problem="timeout")
        except httpx.TransportError as e:  # only the type: its message can quote a header, which can be a secret
            logger.error("Slack dispatch couldn't connect for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="unreachable")
        except Exception as e:
            logger.error("Slack dispatch failed for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="error")
