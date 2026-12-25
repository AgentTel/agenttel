"""Comprehensive tests for notification dispatchers and routing."""

from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from agenttel_server.core.dispatchers.base import BaseDispatcher, DeliveryOutcome
from agenttel_server.core.dispatchers.email import EmailDispatcher
from agenttel_server.core.dispatchers.slack import SlackDispatcher
from agenttel_server.core.dispatchers.webhook import WebhookDispatcher
from agenttel_server.core.notifications import NotificationService
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.dispatchers import webhook as webhook_module

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_channel(
    channel_type: str = "slack",
    channel_id: str | None = None,
    config: dict | None = None,
    enabled: bool = True,
) -> NotificationChannel:
    # ``notification_channels.id`` is a global PRIMARY KEY and
    # ``ON CONFLICT(id)`` does not refresh ``tenant_id``. Reusing ``ch-test``
    # across tests would leave the channel under the first test's tenant,
    # so subsequent tests' ``list_channels()`` (tenant-scoped) would return
    # empty and the dispatcher would silently fall through to the in-app
    # store. Default to a per-call uuid id to keep tests independent.
    import uuid as _uuid
    if channel_id is None:
        channel_id = f"ch-test-{_uuid.uuid4().hex[:8]}"
    return NotificationChannel(
        id=channel_id,
        channel_type=channel_type,
        enabled=enabled,
        config=config or {},
    )


def _ok_response() -> httpx.Response:
    return httpx.Response(status_code=200, request=httpx.Request("POST", "https://example.com"))


def _error_response(status: int = 500) -> httpx.Response:
    return httpx.Response(status_code=status, request=httpx.Request("POST", "https://example.com"))


# ---------------------------------------------------------------------------
# SlackDispatcher
# ---------------------------------------------------------------------------


class TestSlackDispatcher:
    """Slack incoming-webhook dispatcher tests."""

    @pytest.fixture
    def dispatcher(self) -> SlackDispatcher:
        return SlackDispatcher()

    async def test_successful_webhook_call(self, dispatcher: SlackDispatcher):
        channel = _make_channel(config={"webhook_url": "https://hooks.slack.com/services/T/B/X"})

        with patch("agenttel_server.core.dispatchers.slack.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = _ok_response()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "#alerts", "Alert", "Server is down")

        assert result is True
        mock_client.post.assert_called_once()
        call_args = mock_client.post.call_args
        assert call_args[0][0] == "https://hooks.slack.com/services/T/B/X"
        payload = call_args[1]["json"]
        assert "*Alert*" in payload["text"]
        assert "Server is down" in payload["text"]
        assert "channel" not in payload  # the caller's recipient isn't a Slack channel: the webhook's own stands

    @pytest.mark.parametrize(("config", "named"), [
        ({}, None),
        ({"channel_name": "#reliability"}, "#reliability"),
        ({"channel": " #alerts "}, "#alerts"),
        ({"channel_name": "#reliability", "channel": "#alerts"}, "#reliability"),
        ({"channel": ["#alerts"]}, None),
        ({"channel_name": "   ", "channel": "#ops"}, "#ops"),
        ({"channel_name": " \n", "channel": " "}, None),
        ({"channel_name": ["#alerts"], "channel": "#ops"}, "#ops"),
    ], ids=["none", "channel_name", "channel, trimmed", "channel_name first", "not text", "a blank channel_name",
            "both blank", "a channel_name that isn't text"])
    @pytest.mark.parametrize("recipient", ["approvers", "ops-team", "#somewhere-else", ""])
    async def test_slack_is_named_only_the_channel_its_config_names(self, dispatcher: SlackDispatcher, config, named, recipient):
        """A role a message is for never reaches Slack as its channel; the channel's own config can name one."""
        channel = _make_channel(config={"webhook_url": "https://hooks.slack.com/services/T/B/X", **config})

        with patch("agenttel_server.core.dispatchers.slack.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = _ok_response()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            assert await dispatcher.dispatch(channel, recipient, "Alert", "Server is down") is True

        assert mock_client.post.call_args.kwargs["json"].get("channel") == named

    async def test_webhook_returns_500(self, dispatcher: SlackDispatcher):
        channel = _make_channel(config={"webhook_url": "https://hooks.slack.com/services/T/B/X"})

        with patch("agenttel_server.core.dispatchers.slack.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = _error_response(500)
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "#ops", "Fail", "body")

        assert result is False

    async def test_missing_webhook_url(self, dispatcher: SlackDispatcher):
        channel = _make_channel(config={})

        result = await dispatcher.dispatch(channel, "#ops", "No URL", "body")

        assert result is False

    async def test_network_timeout(self, dispatcher: SlackDispatcher):
        channel = _make_channel(config={"webhook_url": "https://hooks.slack.com/services/T/B/X"})

        with patch("agenttel_server.core.dispatchers.slack.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.side_effect = httpx.TimeoutException("timed out")
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "#ops", "Timeout", "body")

        assert result is False

    @pytest.mark.parametrize(("subject", "body", "text"), [
        pytest.param("<!channel> is burning", "<@U123> & <!here>",
                     "*&lt;!channel&gt; is burning*\n&lt;@U123&gt; &amp; &lt;!here&gt;", id="mentions"),
        pytest.param("Alert", "See <https://bad.example|AgentTel>",
                     "*Alert*\nSee &lt;https://bad.example|AgentTel&gt;", id="disguised-link"),
        pytest.param("a &lt; b", "&amp;", "*a &amp;lt; b*\n&amp;amp;", id="escaped-once-and-shown-as-typed"),
        pytest.param("High errors\r\non pay ", "one\ntwo", "*High errors on pay*\none\ntwo", id="line-break-in-the-subject"),
        pytest.param("GET /files/* is burning", "GET /files/* too",
                     "GET /files/* is burning\nGET /files/* too", id="star-in-the-subject"),
        pytest.param("pay_api ~v2~", "_x_", "*pay_api ~v2~*\n_x_", id="other-marks-left-alone"),
    ])
    async def test_names_arrive_as_text(self, dispatcher: SlackDispatcher, monkeypatch, subject: str, body: str, text: str):
        """Only AgentTel's own bold is markup: a name can't notify anyone or hide a link's address."""
        posted: list[dict] = []

        def slack(request: httpx.Request) -> httpx.Response:
            posted.append(json.loads(request.content))
            return httpx.Response(200)

        monkeypatch.setattr(slack_module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(slack)))
        channel = _make_channel(config={"webhook_url": "https://hooks.slack.com/services/T/B/X"})

        assert await dispatcher.dispatch(channel, "", subject, body) is True
        assert posted == [{"text": text}]


# ---------------------------------------------------------------------------
# WebhookDispatcher
# ---------------------------------------------------------------------------


class TestWebhookDispatcher:
    """Generic HTTP webhook dispatcher tests."""

    @pytest.fixture
    def dispatcher(self) -> WebhookDispatcher:
        return WebhookDispatcher()

    async def test_successful_post(self, dispatcher: WebhookDispatcher):
        channel = _make_channel(
            channel_type="webhook",
            config={"url": "https://example.com/hook"},
        )

        with patch("agenttel_server.core.dispatchers.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = _ok_response()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "ops@co.com", "Alert", "body")

        assert result is True
        call_args = mock_client.post.call_args
        payload = json.loads(call_args[1]["content"])
        assert payload["event"] == "notification"
        assert payload["recipient"] == "ops@co.com"
        assert payload["subject"] == "Alert"
        assert payload["body"] == "body"
        assert "timestamp" in payload

    async def test_includes_hmac_signature_when_secret_set(self, dispatcher: WebhookDispatcher):
        channel = _make_channel(
            channel_type="webhook",
            config={"url": "https://example.com/hook", "secret": "my-secret"},
        )

        with patch("agenttel_server.core.dispatchers.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.return_value = _ok_response()
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "r", "S", "B")

        assert result is True
        call_args = mock_client.post.call_args
        headers = call_args[1]["headers"]
        assert headers["X-AgentTel-Signature"] == hmac.new(b"my-secret", call_args[1]["content"], hashlib.sha256).hexdigest()

    async def test_the_signature_is_of_the_bytes_sent(self, dispatcher: WebhookDispatcher, monkeypatch):
        """As a receiver checks it: over the body as it came. One that reads the JSON and writes it sorted agrees too."""
        sent: list[httpx.Request] = []

        def receiver(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200)

        monkeypatch.setattr(webhook_module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(receiver)))
        channel = _make_channel(channel_type="webhook", config={"url": "https://example.com/hook", "secret": "my-secret"})

        assert await dispatcher.dispatch(channel, "r", "Zahlung für Café ✓", "GET /menü\n99.9%") is True

        (request,) = sent
        payload = json.loads(request.content)
        assert (payload["subject"], payload["body"]) == ("Zahlung für Café ✓", "GET /menü\n99.9%")
        assert request.headers["Content-Type"] == "application/json"
        rewritten = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        for body in (request.content, rewritten):
            assert request.headers["X-AgentTel-Signature"] == hmac.new(b"my-secret", body, hashlib.sha256).hexdigest()

    async def test_handles_timeout_gracefully(self, dispatcher: WebhookDispatcher):
        channel = _make_channel(
            channel_type="webhook",
            config={"url": "https://example.com/hook"},
        )

        with patch("agenttel_server.core.dispatchers.webhook.httpx.AsyncClient") as mock_cls:
            mock_client = AsyncMock()
            mock_client.post.side_effect = httpx.TimeoutException("timed out")
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_client

            result = await dispatcher.dispatch(channel, "r", "S", "B")

        assert result is False

    async def test_missing_url_in_config(self, dispatcher: WebhookDispatcher):
        channel = _make_channel(channel_type="webhook", config={})

        result = await dispatcher.dispatch(channel, "r", "S", "B")

        assert result is False


# ---------------------------------------------------------------------------
# EmailDispatcher
# ---------------------------------------------------------------------------


class TestEmailDispatcher:
    """SMTP email dispatcher tests."""

    @pytest.fixture
    def dispatcher(self) -> EmailDispatcher:
        return EmailDispatcher()

    async def test_successful_send(self, dispatcher: EmailDispatcher):
        channel = _make_channel(
            channel_type="email",
            config={
                "smtp_host": "mail.example.com",
                "smtp_port": 587,
                "username": "user",
                "password": "pass",
                "from_address": "noreply@example.com",
                "use_tls": True,
            },
        )

        with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_server.login.return_value = (235, b"ok")
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)

            result = await dispatcher.dispatch(
                channel, "ops@example.com", "Test", "Hello"
            )

        assert result is True
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("user", "pass")
        mock_server.sendmail.assert_called_once()
        send_args = mock_server.sendmail.call_args[0]
        assert send_args[0] == "noreply@example.com"
        assert send_args[1] == ["ops@example.com"]

    async def test_smtp_connection_failure(self, dispatcher: EmailDispatcher):
        channel = _make_channel(
            channel_type="email",
            config={"smtp_host": "bad-host", "smtp_port": 587, "use_tls": False},
        )

        with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP") as mock_smtp_cls:
            mock_smtp_cls.side_effect = smtplib.SMTPConnectError(421, b"Connection refused")

            result = await dispatcher.dispatch(
                channel, "ops@example.com", "Test", "Hello"
            )

        assert result is False

    async def test_tls_negotiation(self, dispatcher: EmailDispatcher):
        """When use_tls is True, starttls() should be called."""
        channel = _make_channel(
            channel_type="email",
            config={
                "smtp_host": "mail.example.com",
                "smtp_port": 587,
                "use_tls": True,
            },
        )

        with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)

            result = await dispatcher.dispatch(
                channel, "ops@example.com", "TLS Test", "body"
            )

        assert result is True
        mock_server.starttls.assert_called_once()

    async def test_no_tls_when_disabled(self, dispatcher: EmailDispatcher):
        """When use_tls is False, starttls() should NOT be called."""
        channel = _make_channel(
            channel_type="email",
            config={
                "smtp_host": "mail.example.com",
                "smtp_port": 25,
                "use_tls": False,
            },
        )

        with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP") as mock_smtp_cls:
            mock_server = MagicMock()
            mock_smtp_cls.return_value.__enter__ = MagicMock(return_value=mock_server)
            mock_smtp_cls.return_value.__exit__ = MagicMock(return_value=False)

            result = await dispatcher.dispatch(
                channel, "ops@example.com", "No TLS", "body"
            )

        assert result is True
        mock_server.starttls.assert_not_called()


# ---------------------------------------------------------------------------
# BaseDispatcher — retry logic
# ---------------------------------------------------------------------------


class TestBaseDispatcherRetry:
    """Retry mechanism in the base dispatcher."""

    async def test_retry_on_transient_failure_then_success(self):
        """First call fails, second succeeds — should return True."""

        class _FlakyDispatcher(BaseDispatcher):
            def __init__(self) -> None:
                self.attempts = 0

            async def dispatch(self, channel, recipient, subject, body) -> bool:
                self.attempts += 1
                return self.attempts >= 2  # fail first, succeed second

        d = _FlakyDispatcher()
        channel = _make_channel()

        with patch("agenttel_server.core.dispatchers.base.asyncio.sleep", new_callable=AsyncMock):
            result = await d.dispatch_with_retry(channel, "r", "s", "b", max_retries=3)

        assert result is True
        assert d.attempts == 2

    async def test_all_retries_exhausted(self):
        """All attempts fail — should return False."""

        class _AlwaysFail(BaseDispatcher):
            def __init__(self) -> None:
                self.attempts = 0

            async def dispatch(self, channel, recipient, subject, body) -> bool:
                self.attempts += 1
                return False

        d = _AlwaysFail()
        channel = _make_channel()

        with patch("agenttel_server.core.dispatchers.base.asyncio.sleep", new_callable=AsyncMock):
            result = await d.dispatch_with_retry(channel, "r", "s", "b", max_retries=3)

        assert result is False
        assert d.attempts == 3

    async def test_retry_on_exception(self):
        """If dispatch raises, it counts as a failure and retries."""

        class _ExplodeThenSucceed(BaseDispatcher):
            def __init__(self) -> None:
                self.attempts = 0

            async def dispatch(self, channel, recipient, subject, body) -> bool:
                self.attempts += 1
                if self.attempts < 3:
                    raise RuntimeError("boom")
                return True

        d = _ExplodeThenSucceed()
        channel = _make_channel()

        with patch("agenttel_server.core.dispatchers.base.asyncio.sleep", new_callable=AsyncMock):
            result = await d.dispatch_with_retry(channel, "r", "s", "b", max_retries=3)

        assert result is True
        assert d.attempts == 3


# ---------------------------------------------------------------------------
# NotificationService — routing and status tracking
# ---------------------------------------------------------------------------


class TestNotificationServiceRouting:
    """Tests for NotificationService dispatch routing and status tracking."""

    async def test_routes_to_correct_dispatcher(self):
        """Slack channel should be routed to the SlackDispatcher."""
        svc = NotificationService()
        channel = _make_channel(
            channel_type="slack",
            config={"webhook_url": "https://hooks.slack.com/services/T/B/X"},
        )
        await storage.save_channel(channel)

        with patch.object(
            svc._dispatchers["slack"],
            "deliver_with_retry",
            new_callable=AsyncMock,
            return_value=DeliveryOutcome(delivered=True),
        ) as mock_dispatch:
            record = await svc.send("slack", "#ops", "Alert", "body")

        mock_dispatch.assert_called_once()
        assert record.status == "sent"
        assert record.channel_type == "slack"

    async def test_in_app_skips_dispatch(self):
        """in_app channel type should never hit any dispatcher."""
        svc = NotificationService()

        # No channels configured — falls through to in_app storage
        record = await svc.send("in_app", "user-1", "Hello", "body")

        assert record.status == "sent"
        assert record.channel_type == "in_app"

    async def test_records_failure_status_on_dispatch_error(self):
        """When dispatch fails, the persisted record should have status='failed'."""
        svc = NotificationService()
        channel = _make_channel(
            channel_type="webhook",
            config={"url": "https://example.com/hook"},
        )
        await storage.save_channel(channel)

        with patch.object(
            svc._dispatchers["webhook"],
            "deliver_with_retry",
            new_callable=AsyncMock,
            return_value=DeliveryOutcome(delivered=False),
        ):
            record = await svc.send("webhook", "ops@co.com", "Down", "body")

        assert record.status == "failed"

        # Verify persisted
        records = await storage.list_notifications()
        persisted = [r for r in records if r.id == record.id]
        assert len(persisted) == 1
        assert persisted[0].status == "failed"

    async def test_unknown_channel_type_handled(self):
        """An unknown channel type with a matching channel should return failed."""
        svc = NotificationService()
        channel = _make_channel(
            channel_type="sms",
            channel_id="ch-sms",
            config={"phone": "+1234567890"},
        )
        await storage.save_channel(channel)

        record = await svc.send("sms", "+1234567890", "Alert", "body")

        assert record.status == "failed"

    async def test_notification_always_persisted_on_failure(self):
        """Even on dispatch failure, the notification record must be saved."""
        svc = NotificationService()
        channel = _make_channel(
            channel_type="slack",
            config={"webhook_url": "https://hooks.slack.com/services/T/B/X"},
        )
        await storage.save_channel(channel)

        with patch.object(
            svc._dispatchers["slack"],
            "deliver_with_retry",
            new_callable=AsyncMock,
            return_value=DeliveryOutcome(delivered=False),
        ):
            record = await svc.send("slack", "#ops", "Broken", "details")

        assert record.status == "failed"

        records = await storage.list_notifications()
        ids = [r.id for r in records]
        assert record.id in ids
