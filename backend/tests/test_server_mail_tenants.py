"""The server's mail settings serve only the install's own tenant.

    the install's tenant, no smtp_host ──▶ SMTP_HOST, then localhost:587 if allowed
    any other tenant, no smtp_host ──────▶ "No mail server is set for this channel": no attempt, no retry
    an unknown tenant, no smtp_host ─────▶ the same: it fails closed
    any tenant with its own smtp_host ───▶ that mail server, checked

Any tenant's admin could otherwise mail any address through the operator's relay, with
their own text in a service name, and channel addresses are theirs too, so filtering
recipients can't close it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth.dependencies import PLATFORM_TENANT
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import context
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.notifications import notification_service
from tests.test_channel_destinations import _certificate, _FakeSmtp

CORE = "/api/notifications/channels"
NO_MAIL_SERVER = "No mail server is set for this channel"


@pytest.fixture
def no_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    return sleep


def _channel(config: dict) -> NotificationChannel:
    return NotificationChannel(id="c1", channel_type="email", config=config)


async def test_another_tenants_test_gets_no_mail_server_and_nothing_connects(client, relay):
    saved = await client.post(CORE, json={"channel_type": "email", "config": {"to": "a@example.com"}})
    assert saved.status_code == 200, saved.text

    answer = await client.post(f"{CORE}/{saved.json()['data']['id']}/test")

    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == NO_MAIL_SERVER
    assert relay.envelope == [] and relay.delivered == []


async def test_another_tenants_send_is_not_retried(relay, no_wait):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "a@example.com"}))

    record = await notification_service.send("email", "ops-team", "S", "B")

    assert (record.status, record.error) == ("failed", NO_MAIL_SERVER)
    no_wait.assert_not_awaited()
    assert relay.envelope == []


async def test_another_tenants_digest_doesnt_reach_the_relay(client, relay, no_wait):
    await client.post(CORE, json={"channel_type": "email", "config": {"to": "a@example.com"}})

    answer = await client.post("/api/digest/send", json={"recipients": ["victim@example.com"]})

    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("generated", 0)
    assert relay.envelope == []


async def test_another_tenant_doesnt_get_localhost_either(no_mail_settings, monkeypatch):
    """An allowed localhost:587 is the operator's own relay under another name."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost")

    outcome = await EmailDispatcher().deliver(_channel({"to": "a@example.com", "use_tls": False}), "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "no_mail_server")


@pytest.mark.parametrize("config", [{}, {"smtp_host": ""}, {"smtp_host": None}, {"smtp_host": "  "}, {"smtp_port": 25}])
async def test_with_the_tenant_unknown_it_fails_closed(relay, monkeypatch, config):
    """Not the fallback to the default tenant that storage uses: no tenant is nobody's relay."""
    monkeypatch.setattr(context, "PLATFORM_TENANT", context.DEFAULT_TENANT_ID)
    context.clear_tenant_id()
    assert context.get_tenant_id() == context.DEFAULT_TENANT_ID  # what storage would read

    outcome = await EmailDispatcher().deliver(_channel({"to": "a@example.com", **config}), "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "no_mail_server")
    assert relay.envelope == []


async def test_the_install_tenants_channel_still_uses_it_across_the_worker_thread(relay, monkeypatch):
    """The send runs in a worker thread: the tenant has to reach it there."""
    context.set_tenant_id(context.PLATFORM_TENANT)

    outcome = await EmailDispatcher().deliver(_channel({"to": "a@example.com"}), "a@example.com", "S", "B")

    assert outcome.delivered is True
    assert len(relay.delivered) == 1


async def test_any_tenant_can_use_its_own_mail_server(client, relay, tmp_path, monkeypatch, answers):
    cert, key = _certificate(tmp_path, "own.test")
    own = _FakeSmtp(cert, key)
    own.start()
    try:
        answers["own.test"] = ["127.0.0.1"]
        monkeypatch.setattr(settings, "notify_allowed_private_destinations", "own.test")
        from agenttel_server.platform import destinations

        destinations._parse_allowlist.cache_clear()
        saved = await client.post(CORE, json={"channel_type": "email", "config": {
            "smtp_host": "own.test", "smtp_port": own.port, "use_tls": False, "to": "a@example.com",
        }})
        answer = await client.post(f"{CORE}/{saved.json()['data']['id']}/test")
        assert answer.json()["data"]["delivered"] is True
        assert len(own.delivered) == 1 and relay.envelope == []
    finally:
        own.stop()


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _signed_in(role: Role, tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def test_email_isnt_available_to_another_tenant(client, no_mail_settings, monkeypatch, auth_on):
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    other = (await client.get(
        "/api/notifications/capabilities", headers=await _signed_in(Role.ADMIN, f"t-{uuid.uuid4().hex[:8]}"),
    )).json()
    install = (await client.get(
        "/api/notifications/capabilities", headers=await _signed_in(Role.VIEWER, PLATFORM_TENANT),
    )).json()
    assert other == {"data": {"email_available": False}, "error": None}
    assert install == {"data": {"email_available": True}, "error": None}


async def test_with_auth_off_the_other_tenants_header_gets_no_email(client, no_mail_settings, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    assert (await client.get("/api/notifications/capabilities")).json()["data"]["email_available"] is False
