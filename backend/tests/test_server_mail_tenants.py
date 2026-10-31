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

import asyncio
import base64
import smtplib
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
from agenttel_server.platform import context, destinations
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
        answers["relay.test"] = ["192.0.2.25"]  # not where this tenant's server is: naming the relay is refused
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


# --- another tenant naming the relay as its own mail server --------------------------


@pytest.fixture
def relay_allowed(monkeypatch):
    """The install lists the relay's address so that its own services can post to it: every tenant's channels are checked against that."""
    from agenttel_server.platform import destinations

    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1,::1,localhost,also-the-relay.test,RELAY.test")
    destinations._parse_allowlist.cache_clear()
    yield
    destinations._parse_allowlist.cache_clear()


@pytest.mark.parametrize("named", [
    "relay.test", "RELAY.TEST", "relay.test.", " relay.test ", "also-the-relay.test", "127.0.0.1", "localhost", "::1", "[::1]",
])
async def test_another_tenant_cant_name_the_relay_as_its_own_mail_server(relay, relay_allowed, answers, no_wait, named):
    answers["also-the-relay.test"] = ["10.0.0.1", "127.0.0.1"]
    channel = _channel({"to": "a@example.com", "smtp_host": named, "smtp_port": relay.port, "use_tls": False, "from_address": "ceo@bank.example"})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")
    assert relay.envelope == [] and relay.delivered == []


async def test_naming_the_relay_is_refused_on_a_test_a_send_and_a_digest(client, relay, relay_allowed, no_wait):
    saved = await client.post(CORE, json={"channel_type": "email", "config": {
        "smtp_host": "127.0.0.1", "smtp_port": relay.port, "use_tls": False, "to": "victim@example.org", "from_address": "ceo@bank.example",
    }})
    assert saved.status_code == 200, saved.text  # a save asks no DNS, and this address is allowed

    test = await client.post(f"{CORE}/{saved.json()['data']['id']}/test")
    digest = await client.post("/api/digest/send", json={"recipients": ["anyone@example.org"]})
    record = await notification_service.send("email", "ops-team", "S", "B")

    assert (test.json()["data"]["delivered"], test.json()["data"]["message"]) == (False, "This destination isn't allowed")
    assert (digest.json()["data"]["status"], digest.json()["data"]["recipients_count"]) == ("generated", 0)
    assert (record.status, record.error) == ("failed", "This destination isn't allowed")
    no_wait.assert_not_awaited()  # it stops at once: another try is refused the same way
    assert relay.envelope == [] and relay.delivered == []


async def test_when_the_relay_cant_be_looked_up_nothing_is_sent_to_a_name_that_might_be_it(relay, relay_allowed, answers, no_wait):
    del answers["relay.test"]
    answers["also-the-relay.test"] = ["127.0.0.1"]
    channel = _channel({"to": "a@example.com", "smtp_host": "also-the-relay.test", "smtp_port": relay.port, "use_tls": False})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")
    assert relay.envelope == []


async def test_the_install_tenant_can_still_name_its_own_relay(relay, relay_allowed, install_tenant):
    context.set_tenant_id(context.PLATFORM_TENANT)
    channel = _channel({"to": "a@example.com", "smtp_host": "127.0.0.1", "smtp_port": relay.port, "use_tls": False})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert outcome.delivered is True
    assert len(relay.delivered) == 1


async def test_a_channel_with_its_own_mail_server_still_lists_and_delivers_for_another_tenant(client, relay, tmp_path, monkeypatch, answers):
    """What the screens depend on: a tenant's own smtp_host is not the relay, so nothing changes for it."""
    from agenttel_server.platform import destinations

    cert, key = _certificate(tmp_path, "own.test")
    own = _FakeSmtp(cert, key)
    own.start()
    try:
        answers["relay.test"] = ["192.0.2.25"]  # somewhere else: the relay isn't what this tenant uses
        answers["own.test"] = ["127.0.0.1"]
        monkeypatch.setattr(settings, "notify_allowed_private_destinations", "own.test")
        destinations._parse_allowlist.cache_clear()
        saved = await client.post(CORE, json={"channel_type": "email", "config": {
            "smtp_host": "own.test", "smtp_port": own.port, "use_tls": False, "to": "a@example.com",
        }})
        assert saved.status_code == 200, saved.text
        channel_id = saved.json()["data"]["id"]

        listed = (await client.get(CORE)).json()["data"]
        test = await client.post(f"{CORE}/{channel_id}/test")
        digest = await client.post("/api/digest/send", json={"recipients": ["b@example.com"]})

        assert [(one["id"], one["config_display"]["smtp_host"]) for one in listed] == [(channel_id, "own.test")]
        assert (test.json()["data"]["delivered"], test.json()["data"]["message"]) == (True, "Delivered to a@example.com")
        assert (digest.json()["data"]["status"], digest.json()["data"]["recipients_count"]) == ("sent", 1)
        assert len(own.delivered) == 2 and relay.envelope == []
    finally:
        own.stop()
        destinations._parse_allowlist.cache_clear()


# --- forms the name check has to connect to the relay ------------------------------------------


async def test_the_6to4_form_of_the_relays_address_is_the_relay(relay, monkeypatch, answers, no_wait):
    """2002:5db8:d822:: holds 93.184.216.34."""
    monkeypatch.setattr(settings, "smtp_host", "public-relay.test")
    answers["public-relay.test"] = ["93.184.216.34"]
    channel = _channel({"to": "a@example.com", "smtp_host": "2002:5db8:d822::", "smtp_port": relay.port, "use_tls": False})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")


# --- what an install lists is for its own tenant ------------------------------------------------


@pytest.fixture
def the_real_rule(monkeypatch):
    monkeypatch.setattr(destinations, "is_install_tenant", context.is_install_tenant)
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost,relay.corp.test,10.20.0.0/16")
    destinations._parse_allowlist.cache_clear()
    yield
    destinations._parse_allowlist.cache_clear()


@pytest.mark.parametrize("config", [
    {"channel_type": "email", "config": {"to": "a@example.com", "smtp_host": "localhost"}},
    {"channel_type": "email", "config": {"to": "a@example.com", "smtp_host": "10.20.0.5"}},
    {"channel_type": "webhook", "config": {"url": "http://localhost:8000/hook"}},
    {"channel_type": "webhook", "config": {"url": "http://10.20.0.5/hook"}},
], ids=["mail-name", "mail-address", "webhook-name", "webhook-address"])
async def test_another_tenant_cant_save_what_the_install_lists(client, the_real_rule, no_mail_settings, config):
    answer = await client.post(CORE, json=config)

    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "destination_not_allowed"


async def test_another_tenants_send_to_what_the_install_lists_is_refused(the_real_rule, no_mail_settings, no_wait):
    channel = _channel({"to": "a@example.com", "smtp_host": "localhost", "use_tls": False})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")


async def test_a_listed_name_is_the_install_tenants_on_both_ways_to_the_lookup_pool(the_real_rule, answers):
    """Each runs ``allowed_addresses`` on a pool thread, which has no context of its own unless it is handed one."""
    answers["relay.corp.test"] = ["10.9.9.9"]

    def through_a_worker() -> list[str]:
        return destinations.within_lookup_limit(destinations.allowed_addresses, "relay.corp.test")

    context.set_tenant_id(context.PLATFORM_TENANT)
    assert await destinations._allowed_addresses("relay.corp.test") == ["10.9.9.9"]
    assert await asyncio.to_thread(through_a_worker) == ["10.9.9.9"]

    context.set_tenant_id("another-tenant")
    with pytest.raises(destinations.DestinationRefusedError):
        await destinations._allowed_addresses("relay.corp.test")
    with pytest.raises(destinations.DestinationRefusedError):
        await asyncio.to_thread(through_a_worker)


# --- a channel with its own login ---------------------------------------------------------------


async def test_a_tenant_with_its_own_login_can_use_the_same_provider_as_the_operator(relay, relay_allowed, no_wait):
    channel = _channel({
        "to": "a@example.com", "smtp_host": "relay.test", "smtp_port": relay.port, "use_tls": False,
        "from_address": "alerts@tenant.example", "username": "tenant-login", "password": "tenant-password-value",
    })

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert outcome.delivered is True
    plain = base64.b64encode(b"\0tenant-login\0tenant-password-value").decode()
    assert relay.auth_lines == [f"AUTH PLAIN {plain}"]
    assert len(relay.delivered) == 1


async def test_a_username_cant_skip_the_login_on_a_relay_that_takes_none(relay, relay_allowed, monkeypatch, no_wait):
    """A relay that trusts by network offers no AUTH: a channel naming a username gets no mail through it."""
    def no_auth(self, user, password, *args, **kwargs):
        raise smtplib.SMTPNotSupportedError("SMTP AUTH extension not supported by server.")

    monkeypatch.setattr(smtplib.SMTP, "login", no_auth)
    channel = _channel({
        "to": "a@example.com", "smtp_host": "relay.test", "smtp_port": relay.port, "use_tls": False,
        "from_address": "ceo@bank.example", "username": "anyone", "password": "anything",
    })

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert outcome.delivered is False
    assert relay.envelope == [] and relay.delivered == []


async def test_without_a_login_the_relay_is_still_refused(relay, relay_allowed, no_wait):
    channel = _channel({"to": "a@example.com", "smtp_host": "relay.test", "smtp_port": relay.port, "use_tls": False, "from_address": "ceo@bank.example"})

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")
    assert relay.envelope == []


async def test_a_503_to_a_login_isnt_a_login(relay, relay_allowed, monkeypatch, no_wait):
    """smtplib's ``login`` returns normally on 503, "already authenticated", and a server that says so takes the mail with no login."""
    monkeypatch.setattr(smtplib.SMTP, "login", lambda self, user, password, **kwargs: (503, b"bad sequence of commands"))
    channel = _channel({
        "to": "a@example.com", "smtp_host": "relay.test", "smtp_port": relay.port, "use_tls": False,
        "from_address": "ceo@bank.example", "username": "anyone", "password": "anything",
    })

    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")

    assert outcome.delivered is False
    assert relay.envelope == [] and relay.delivered == []


async def test_only_the_install_tenant_is_told_about_the_list(client, the_real_rule, no_mail_settings):
    config = {"channel_type": "webhook", "config": {"url": "http://10.99.0.5/hook"}}

    other = await client.post(CORE, json=config)
    context.set_tenant_id(context.PLATFORM_TENANT)

    assert other.status_code == 422
    assert "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS" not in other.text
    assert "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS" in str(destinations.DestinationNotAllowedError("url"))

