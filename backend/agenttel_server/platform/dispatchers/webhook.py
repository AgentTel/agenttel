"""Generic HTTP webhook dispatcher."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone

import httpx

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import (
    WEBHOOK_SECRET_KEY,
    InvalidHeadersError,
    UnsendableHeaderValueError,
    sendable_headers,
    trimmed,
)
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    check_url,
    delivery_client,
    within_answer_limit,
)
from agenttel_server.platform.dispatchers.base import BaseDispatcher, DeliveryOutcome, refused

logger = logging.getLogger(__name__)


class WebhookDispatcher(BaseDispatcher):
    """Sends notifications via HTTP webhook (POST JSON)."""

    async def refusal(self, channel: NotificationChannel) -> DeliveryOutcome | None:
        config = channel.config
        url = trimmed(config.get("url"))
        if not url:
            logger.error(
                "Webhook channel %s missing 'url' in config", channel.id
            )
            return DeliveryOutcome(delivered=False, problem="no_target")
        try:
            await check_url(url)  # nothing is sent, not even a probe; the connection checks again
        except DestinationRefusedError as exc:
            logger.warning("Webhook channel %s: this install doesn't send to its url; not sending", channel.id)
            return refused(exc)
        except OSError:
            logger.warning("Webhook channel %s: its host didn't resolve; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="unresolved_name")
        try:
            sendable_headers(config.get("headers"))
        except UnsendableHeaderValueError:
            logger.error("Webhook channel %s has a header value that can't be sent; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="bad_header_value")
        except InvalidHeadersError:
            logger.error("Webhook channel %s has headers that can't be read; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="bad_config")
        if config.get(WEBHOOK_SECRET_KEY) and not isinstance(config[WEBHOOK_SECRET_KEY], str):
            logger.error("Webhook channel %s has a secret that isn't text; not sending", channel.id)
            return DeliveryOutcome(delivered=False, problem="bad_secret")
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

        config = channel.config
        url = trimmed(config["url"])  # a row saved before saves were trimmed can hold a space
        # Never a Host or other routing header from config: httpx sets Host from the url.
        headers = sendable_headers(config.get("headers"))

        payload = {
            "event": "notification",
            "recipient": recipient,
            "subject": subject,
            "body": body,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if not any(name.lower() == "content-type" for name in headers):
            headers["Content-Type"] = "application/json"

        # Written once, so what is signed is what is sent. Keys sorted: a receiver that writes the JSON again to
        # check it, as the signature once needed, still agrees.
        content = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()

        # HMAC-SHA256 signature when a shared secret is configured
        secret = config.get(WEBHOOK_SECRET_KEY)
        if secret:
            sig = hmac.new(secret.encode(), content, hashlib.sha256).hexdigest()
            headers["X-AgentTel-Signature"] = sig

        try:
            async with delivery_client(status_only=True) as client:
                resp = await within_answer_limit(client.post(url, content=content, headers=headers))

            if resp.is_success:
                logger.info("Webhook dispatch succeeded for channel %s", channel.id)
                return DeliveryOutcome(delivered=True, status_code=resp.status_code)

            logger.warning(
                "Webhook returned %d for channel %s",
                resp.status_code,
                channel.id,
            )
            return DeliveryOutcome(delivered=False, status_code=resp.status_code, problem="http")
        except DestinationRefusedError as exc:
            logger.warning("Webhook channel %s: this install doesn't send to its url; not sending", channel.id)
            return refused(exc)
        except httpx.TimeoutException:
            logger.error("Webhook dispatch timed out for channel %s", channel.id)
            return DeliveryOutcome(delivered=False, problem="timeout")
        except httpx.TransportError as e:  # only the type: its message can quote a header, which can be a secret
            logger.error("Webhook dispatch couldn't connect for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="unreachable")
        except Exception as e:
            logger.error("Webhook dispatch failed for channel %s: %s", channel.id, type(e).__name__)
            return DeliveryOutcome(delivered=False, problem="error")
