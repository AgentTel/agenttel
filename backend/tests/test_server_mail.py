"""The install's own mail settings: email works once the operator sets SMTP_HOST.

    a channel's own smtp_host ──▶ checked (never private), and the channel's own port, TLS and login
    the server's SMTP_HOST ─────▶ not checked: the operator set it. The server's port, TLS and login;
                                  nothing a channel saves touches them
    localhost:587 ──────────────▶ once the install allows localhost
    none of those ──────────────▶ "No mail server is set for this channel": no attempt, no retry

The mail server here is real, on loopback.
"""

from __future__ import annotations

import base64
import logging
import socket
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import Settings, settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.notifications import notification_service
from tests.test_channel_destinations import _certificate, _FakeSmtp

CORE = "/api/notifications/channels"
OPERATOR_VALUES = {
    "smtp_host": "relay.operator-only.test",
    "smtp_user": "operator-login",
    "smtp_password": "operator-password-value",
    "smtp_from": "alerts@operator-only.test",
}
FORM_ADDRESS = "team@example.com"


def _channel(config: dict) -> NotificationChannel:
    return NotificationChannel(id="c1", channel_type="email", config=config)


@pytest.fixture
def no_mail_settings(monkeypatch):
    """Whatever the machine running the tests has set."""
    for name, value in (("smtp_host", ""), ("smtp_port", 587), ("smtp_user", ""), ("smtp_password", ""),
                        ("smtp_use_tls", True), ("smtp_from", "")):
        monkeypatch.setattr(settings, name, value)


@pytest.fixture
def answers(monkeypatch):
    table: dict[str, list[str]] = {}

    def lookup(host: str) -> list[str]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return table[host]

    monkeypatch.setattr(destinations, "_lookup", lookup)
    return table


@pytest.fixture
def relay(tmp_path, no_mail_settings, monkeypatch, answers):
    """A mail server at relay.test with a certificate for that name, set as the server's own, without TLS or a login."""
    cert, key = _certificate(tmp_path, "relay.test")
    server = _FakeSmtp(cert, key)
    server.start()
    server.cert = cert
    answers["relay.test"] = ["127.0.0.1"]
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    monkeypatch.setattr(settings, "smtp_port", server.port)
    monkeypatch.setattr(settings, "smtp_use_tls", False)
    yield server
    server.stop()


@pytest.fixture
def trust_the_relay(relay, monkeypatch):
    real = ssl.create_default_context
    monkeypatch.setattr(email_module.ssl, "create_default_context", lambda: real(cafile=str(relay.cert)))


# ---------------------------------------------------------------------------
# The settings
# ---------------------------------------------------------------------------


def test_the_settings_default_to_no_mail_server_and_tls_on(monkeypatch):
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_USE_TLS", "SMTP_FROM"):
        monkeypatch.delenv(name, raising=False)
    fresh = Settings(_env_file=None)
    assert (fresh.smtp_host, fresh.smtp_port, fresh.smtp_user, fresh.smtp_password, fresh.smtp_use_tls, fresh.smtp_from) == (
        "", 587, "", "", True, "",
    )


def test_the_settings_come_from_the_environment(monkeypatch):
    for name, value in (("SMTP_HOST", "relay.test"), ("SMTP_PORT", "2525"), ("SMTP_USER", "u"), ("SMTP_PASSWORD", "p"),
                        ("SMTP_USE_TLS", "false"), ("SMTP_FROM", "a@b.c")):
        monkeypatch.setenv(name, value)
    fresh = Settings(_env_file=None)
    assert (fresh.smtp_host, fresh.smtp_port, fresh.smtp_user, fresh.smtp_password, fresh.smtp_use_tls, fresh.smtp_from) == (
        "relay.test", 2525, "u", "p", False, "a@b.c",
    )


def test_the_password_isnt_in_the_settings_repr(monkeypatch):
    monkeypatch.setenv("SMTP_PASSWORD", "operator-password-value")
    assert "operator-password-value" not in repr(Settings(_env_file=None))


# ---------------------------------------------------------------------------
# Which server
# ---------------------------------------------------------------------------


async def _sent_with(config: dict) -> tuple[MagicMock, object]:
    smtp = MagicMock()
    with patch.object(email_module, "PinnedSMTP", smtp):
        outcome = await EmailDispatcher().deliver(_channel(config), "a@example.com", "S", "B")
    return smtp, outcome


async def test_the_channels_own_mail_server_comes_first(no_mail_settings, monkeypatch, answers):
    answers["mail.example.com"] = ["93.184.216.34"]
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    smtp, outcome = await _sent_with({"smtp_host": "mail.example.com", "smtp_port": 2525, "use_tls": False})
    assert outcome.delivered
    assert smtp.call_args.args[:3] == ("mail.example.com", 2525, ["93.184.216.34"])


@pytest.mark.parametrize(("own", "problem"), [("10.0.0.1", "not_allowed"), ("localhost", "not_allowed"), ("mail.internal", "refused_name")])
async def test_the_channels_own_mail_server_stays_checked(no_mail_settings, monkeypatch, answers, own, problem):
    answers["mail.internal"] = ["10.0.0.25"]
    monkeypatch.setattr(settings, "smtp_host", "10.0.0.25")
    smtp, outcome = await _sent_with({"smtp_host": own})
    smtp.assert_not_called()
    assert (outcome.delivered, outcome.problem) == (False, problem)


@pytest.mark.parametrize("config", [{}, {"smtp_host": None}, {"smtp_host": ""}])
async def test_the_servers_mail_server_is_next(no_mail_settings, monkeypatch, answers, config):
    answers["relay.test"] = ["93.184.216.34"]
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    monkeypatch.setattr(settings, "smtp_port", 2525)
    smtp, outcome = await _sent_with(config)
    assert outcome.delivered
    assert smtp.call_args.args[:3] == ("relay.test", 2525, ["93.184.216.34"])


@pytest.mark.parametrize(("host", "resolved", "addresses"), [
    ("10.0.0.25", None, ["10.0.0.25"]),
    ("127.0.0.1", None, ["127.0.0.1"]),
    ("localhost", None, ["127.0.0.1"]),
    ("[::1]", None, ["::1"]),
    ("mail.internal", ["10.0.0.25"], ["10.0.0.25"]),
    ("mail.internal", ["10.0.0.25", "93.184.216.34"], ["10.0.0.25", "93.184.216.34"]),
])
async def test_the_servers_mail_server_is_exempt_from_the_private_address_refusal(
    no_mail_settings, monkeypatch, answers, host, resolved, addresses,
):
    if resolved:
        answers[host] = resolved
    monkeypatch.setattr(settings, "smtp_host", host)
    smtp, outcome = await _sent_with({})
    assert outcome.delivered
    assert smtp.call_args.args[2] == addresses


@pytest.mark.parametrize("allowlist", ["localhost", "127.0.0.0/8"])
async def test_localhost_is_last_when_the_install_allows_it(no_mail_settings, monkeypatch, allowlist):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", allowlist)
    smtp, outcome = await _sent_with({})
    assert outcome.delivered
    assert smtp.call_args.args[:2] == ("localhost", 587)


async def test_with_none_of_them_it_says_so_with_no_attempt_and_no_retry(no_mail_settings, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    dispatcher = EmailDispatcher()
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")), \
            patch.object(dispatcher, "deliver", wraps=dispatcher.deliver) as deliver:
        outcome = await dispatcher.deliver_with_retry(_channel({}), "a@example.com", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "no_mail_server")
    assert deliver.await_count == 1
    sleep.assert_not_awaited()


async def test_a_servers_mail_server_that_doesnt_resolve_is_retried_and_says_undeliverable(no_mail_settings, monkeypatch, answers):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "smtp_host", "gone.test")
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        outcome = await EmailDispatcher().deliver_with_retry(_channel({}), "a@example.com", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")
    assert sleep.await_count == 2


async def test_the_server_answers_with_blank_settings_as_none_set(no_mail_settings, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "   ")
    smtp, outcome = await _sent_with({})
    smtp.assert_not_called()
    assert outcome.problem == "no_mail_server"


# ---------------------------------------------------------------------------
# What a channel can't touch
# ---------------------------------------------------------------------------


async def test_a_channels_settings_dont_touch_the_servers_connection(relay, monkeypatch):
    """A tenant's admin saves these; the login, the address and the From are the operator's."""
    monkeypatch.setattr(settings, "smtp_user", "operator-login")
    monkeypatch.setattr(settings, "smtp_password", "operator-password-value")
    monkeypatch.setattr(settings, "smtp_from", "alerts@operator.test")
    outcome = await EmailDispatcher().deliver(_channel({
        "smtp_port": 1, "use_tls": True, "verify_ssl": False, "username": "tenant-login", "password": "tenant-password",
        "from_address": "ceo@operator.test",
    }), "a@example.com", "S", "B")
    assert outcome.delivered
    assert not relay.tls_used
    plain = base64.b64encode(b"\0operator-login\0operator-password-value").decode()
    assert relay.auth_lines == [f"AUTH PLAIN {plain}"]
    assert relay.envelope[0].upper().startswith("MAIL FROM:<ALERTS@OPERATOR.TEST>")
    assert "From: alerts@operator.test" in relay.delivered[0]


async def test_with_no_smtp_from_a_channel_still_cant_pick_the_sender(relay):
    await EmailDispatcher().deliver(_channel({"from_address": "ceo@operator.test"}), "a@example.com", "S", "B")
    assert relay.envelope[0].upper().startswith("MAIL FROM:<AGENTTEL@LOCALHOST>")


async def test_the_servers_login_and_sender_never_go_to_a_channels_own_mail_server(relay, monkeypatch, answers, tmp_path):
    cert, key = _certificate(tmp_path, "tenant.test")
    tenant_server = _FakeSmtp(cert, key)
    tenant_server.start()
    answers["tenant.test"] = ["127.0.0.1"]
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "tenant.test")
    monkeypatch.setattr(settings, "smtp_user", "operator-login")
    monkeypatch.setattr(settings, "smtp_password", "operator-password-value")
    monkeypatch.setattr(settings, "smtp_from", "alerts@operator.test")
    try:
        outcome = await EmailDispatcher().deliver(
            _channel({"smtp_host": "tenant.test", "smtp_port": tenant_server.port, "use_tls": False}), "a@example.com", "S", "B",
        )
    finally:
        tenant_server.stop()
    assert outcome.delivered
    assert tenant_server.auth_lines == []
    assert "operator.test" not in " ".join(tenant_server.envelope + tenant_server.delivered)
    assert relay.delivered == []


# ---------------------------------------------------------------------------
# The connection stays pinned, and STARTTLS checks the certificate
# ---------------------------------------------------------------------------


async def test_the_connection_goes_to_the_address_just_looked_up(relay):
    calls: list[str] = []
    real = socket.create_connection

    def recording(address, *args, **kwargs):
        calls.append(address[0])
        return real(address, *args, **kwargs)

    with patch.object(email_module.socket, "create_connection", recording):
        outcome = await EmailDispatcher().deliver(_channel({}), "a@example.com", "S", "B")
    assert outcome.delivered
    assert calls == ["127.0.0.1"]


async def test_starttls_is_on_by_default_and_refuses_a_certificate_it_cant_verify(relay, monkeypatch):
    monkeypatch.setattr(settings, "smtp_use_tls", True)
    monkeypatch.setattr(settings, "smtp_user", "operator-login")
    monkeypatch.setattr(settings, "smtp_password", "operator-password-value")
    outcome = await EmailDispatcher().deliver(_channel({"verify_ssl": False}), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert relay.auth_lines == []
    assert relay.delivered == []


async def test_starttls_delivers_to_a_certificate_it_can_verify(relay, trust_the_relay, monkeypatch):
    monkeypatch.setattr(settings, "smtp_use_tls", True)
    monkeypatch.setattr(settings, "smtp_user", "operator-login")
    monkeypatch.setattr(settings, "smtp_password", "operator-password-value")
    outcome = await EmailDispatcher().deliver(_channel({}), "a@example.com", "S", "B")
    assert outcome.delivered
    assert relay.tls_used
    assert len(relay.auth_lines) == 1


async def test_starttls_checks_the_name_on_the_certificate(relay, trust_the_relay, monkeypatch, answers):
    answers["other.test"] = ["127.0.0.1"]
    monkeypatch.setattr(settings, "smtp_host", "other.test")
    monkeypatch.setattr(settings, "smtp_use_tls", True)
    monkeypatch.setattr(settings, "smtp_user", "operator-login")
    monkeypatch.setattr(settings, "smtp_password", "operator-password-value")
    outcome = await EmailDispatcher().deliver(_channel({}), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert relay.auth_lines == []


# ---------------------------------------------------------------------------
# What the Settings form saves, end to end
# ---------------------------------------------------------------------------


async def _form_channel(client) -> str:
    """What AddChannelForm in Settings sends for email."""
    saved = await client.post(CORE, json={"channel_type": "email", "enabled": True, "config": {"address": FORM_ADDRESS}})
    assert saved.status_code == 200, saved.text
    return saved.json()["data"]["id"]


def _rcpts(server: _FakeSmtp) -> list[str]:
    return [line.upper().replace("RCPT TO:", "") for line in server.envelope if line.upper().startswith("RCPT")]


def _addressed(*addresses: str) -> list[str]:
    return [f"<{address.upper()}>" for address in addresses]


async def test_a_test_of_what_the_form_saves_reaches_that_address(client, relay):
    channel_id = await _form_channel(client)
    answer = await client.post(f"{CORE}/{channel_id}/test")
    assert answer.json()["data"] == {"delivered": True, "message": f"Delivered to {FORM_ADDRESS}", "channel_id": channel_id}
    assert _rcpts(relay) == _addressed(FORM_ADDRESS)
    assert f"To: {FORM_ADDRESS}" in relay.delivered[0]
    assert (await client.get(f"{CORE}/{channel_id}")).json()["data"]["last_test_status"] == "delivered"


@pytest.mark.parametrize("key", ["address", "to", "recipients"])
async def test_an_agents_send_names_a_role_and_goes_to_the_channels_address(client, relay, key):
    """Agents send to "ops-team"; the channel knows who that is."""
    saved = await client.post(CORE, json={"channel_type": "email", "config": {key: FORM_ADDRESS}})
    assert saved.status_code == 200
    record = await notification_service.send("email", "ops-team", "Budget low", "Body")
    assert (record.channel_type, record.status, record.error) == ("email", "sent", None)
    assert _rcpts(relay) == _addressed(FORM_ADDRESS)
    assert "Subject: Budget low" in relay.delivered[0]


async def test_a_list_of_recipients_all_get_it(client, relay):
    saved = await client.post(CORE, json={"channel_type": "email", "config": {"recipients": ["a@example.com", "b@example.com"]}})
    assert saved.status_code == 200
    assert (await notification_service.send("email", "ops-team", "S", "B")).status == "sent"
    assert _rcpts(relay) == _addressed("a@example.com", "b@example.com")


async def test_a_digest_goes_to_the_address_it_names(client, relay):
    await _form_channel(client)
    answer = await client.post("/api/digest/send", json={"recipients": ["lead@example.com"]})
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("sent", 1)
    assert _rcpts(relay) == _addressed("lead@example.com")


async def test_a_channel_with_no_address_says_so_and_connects_to_nothing(client, relay):
    saved = await client.post(CORE, json={"channel_type": "email", "config": {}})
    channel_id = saved.json()["data"]["id"]
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        answer = await client.post(f"{CORE}/{channel_id}/test")
    assert answer.json()["data"]["message"] == "This channel has no address saved"


# ---------------------------------------------------------------------------
# The values stay on the server
# ---------------------------------------------------------------------------


@pytest.fixture
def operator_values(relay, monkeypatch, answers):
    answers[OPERATOR_VALUES["smtp_host"]] = ["127.0.0.1"]
    for name, value in OPERATOR_VALUES.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "smtp_use_tls", True)  # refused: the certificate is for relay.test, and an error can name the host
    return relay


def _assert_no_operator_value(text: str) -> None:
    for value in OPERATOR_VALUES.values():
        assert value not in text


async def test_the_values_are_in_no_answer_and_no_log(client, operator_values, monkeypatch, caplog):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    with caplog.at_level(logging.INFO):
        channel_id = await _form_channel(client)
        answers = [
            await client.post(f"{CORE}/{channel_id}/test"),
            await client.get(f"{CORE}/{channel_id}"),
            await client.get(CORE),
            await client.get("/api/notifications/capabilities"),
            await client.post("/api/digest/send", json={"recipients": ["a@example.com"]}),
            await client.get("/api/notifications"),
            await client.get("/api/settings/llm"),
            await client.get("/api/auth/status"),
        ]
    assert answers[0].json()["data"]["delivered"] is False
    assert answers[0].json()["data"]["message"] == "The mail server didn't accept the message"
    for answer in answers:
        _assert_no_operator_value(answer.text)
    _assert_no_operator_value(caplog.text)
    assert "Email dispatch failed for channel" in caplog.text


# ---------------------------------------------------------------------------
# GET /api/notifications/capabilities
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("host", "available"), [("", False), ("   ", False), ("relay.test", True)])
async def test_email_is_available_when_the_server_has_a_mail_server(client, no_mail_settings, monkeypatch, host, available):
    monkeypatch.setattr(settings, "smtp_host", host)
    answer = await client.get("/api/notifications/capabilities")
    assert answer.status_code == 200
    assert answer.json() == {"data": {"email_available": available}, "error": None}


async def test_email_isnt_available_in_a_read_only_demo(client, no_mail_settings, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "relay.test")
    monkeypatch.setattr(settings, "read_only_demo", True)
    answer = await client.get("/api/notifications/capabilities")
    assert answer.json() == {"data": {"email_available": False}, "error": None}


async def test_localhost_alone_doesnt_make_it_available(client, no_mail_settings, monkeypatch):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost")
    assert (await client.get("/api/notifications/capabilities")).json()["data"]["email_available"] is False


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
async def test_anyone_signed_in_can_ask(client, no_mail_settings, auth_on, role):
    name = f"caps{role.value}{id(client)}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id="t-caps",
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, "t-caps")
    answer = await client.get("/api/notifications/capabilities", headers={"Authorization": f"Bearer {token}"})
    assert answer.status_code == 200


async def test_nobody_else_can(client, no_mail_settings, auth_on):
    assert (await client.get("/api/notifications/capabilities")).status_code == 401
