"""A channel never sends to a private or internal address, however it is written or resolved.

    saved config ──▶ 422 destination_not_allowed, naming the field
    a send or Test ─▶ "This destination isn't allowed": nothing is sent, not even a probe
    the connection ─▶ looks the name up, checks every address, connects to a checked one
                      with Host and TLS name kept; a redirect is a failed delivery
    STARTTLS ───────▶ checks the certificate and name, unless verify_ssl is explicitly false

The HTTP and SMTP servers here are real, on loopback, reached through the install's allowlist.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import socket
import ssl
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform.channel_secrets import (
    DestinationChangedError,
    apply_config_edit,
    verifies_tls,
)
from agenttel_server.platform.destinations import (
    DestinationRefusedError,
    PinnedTransport,
    allowed_addresses,
)
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher
from agenttel_server.platform.notifications import notification_service

CHANNEL_APIS = ("/api/notifications/channels", "/api/notification-channels")
PUBLIC = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
NOT_ALLOWED = "This destination isn't allowed"

INTERNAL_HOSTS = [
    # loopback, written every way
    "127.0.0.1", "127.1", "127.0.0.1.", "2130706433", "0x7f000001", "017700000001", "0x7f.0.0.1", "0177.0.0.1",
    "0x7F.1", "127.000.000.001", "localhost", "LOCALHOST", "localhost.", "foo.localhost", "[::1]", "[::ffff:127.0.0.1]",
    "[::ffff:7f00:1]", "[0:0:0:0:0:ffff:7f00:1]",
    # private
    "10.0.0.1", "10.1", "012.0.0.1", "0xa.0.0.1", "167772161", "172.16.0.1", "192.168.1.1", "[fc00::1]", "[fd12::1]",
    "[::ffff:10.0.0.1]", "[::ffff:a00:1]",
    # link-local and cloud metadata
    "169.254.169.254", "2852039166", "0xa9fea9fe", "0251.0376.0251.0376", "[fe80::1]", "[::ffff:169.254.169.254]",
    # unspecified, multicast, CGNAT, reserved
    "0.0.0.0", "0", "[::]", "224.0.0.1", "239.1.1.1", "[ff02::1]", "100.64.0.1", "100.127.255.254", "240.0.0.1",
    "[::ffff:100.64.0.1]",
    # IPv4 carried in IPv6 some other way
    "[2002:7f00:1::]", "[2002:a00:1::]", "[::7f00:1]", "[64:ff9b::7f00:1]", "[fec0::1]",
    # number-shaped but not an address
    "1.2.3.4.5", "256.1.1.1", "0xfffffffff", "99999999999", "09.1.1.1", "foo.0x7f",
]


@pytest.fixture
def answers(monkeypatch):
    """What DNS answers for this test: a dict of name to addresses, or a list used in turn for every name."""
    table: dict[str, list[str]] = {}

    def lookup(host: str) -> list[str]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "no such name")
        return table[host]

    monkeypatch.setattr(destinations, "_lookup", lookup)
    return table


@pytest.fixture
def allow(monkeypatch):
    def set_allowlist(value: str) -> None:
        monkeypatch.setattr(settings, "notify_allowed_private_destinations", value)

    return set_allowlist


def _no_connection():
    """A patch that fails the test if anything tries to open an HTTP client."""
    return patch("httpx.AsyncClient", side_effect=AssertionError("connected to a refused destination"))


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", INTERNAL_HOSTS)
def test_every_way_of_writing_an_internal_address_is_refused(host):
    with pytest.raises(DestinationRefusedError):
        allowed_addresses(host)


@pytest.mark.parametrize(("host", "address"), [
    (PUBLIC, PUBLIC), ("8.8.8.8", "8.8.8.8"), ("134744072", "8.8.8.8"), ("0x8.0x8.0x8.0x8", "8.8.8.8"),
    ("010.0.0.1", "8.0.0.1"),  # octal, as a C resolver reads it: the address connected to is the one checked
    ("8.8.8.8.", "8.8.8.8"), (f"[{PUBLIC_V6}]", PUBLIC_V6), ("[::ffff:8.8.8.8]", "::ffff:8.8.8.8"),
])
def test_a_public_address_passes_however_it_is_written(host, address):
    [allowed] = allowed_addresses(host)
    assert ipaddress.ip_address(allowed) == ipaddress.ip_address(address)


def test_an_unusual_writing_of_digits_is_read_as_dns_would():
    with pytest.raises(DestinationRefusedError):
        allowed_addresses("①②⑦.⓪.⓪.①")


@pytest.mark.parametrize("private", ["10.0.0.5", "169.254.169.254", "::1", "fe80::1", "100.64.0.9", "::ffff:192.168.0.1"])
def test_a_name_with_any_internal_address_is_refused(answers, private):
    answers["hooks.example.com"] = [PUBLIC, private]
    with pytest.raises(DestinationRefusedError):
        allowed_addresses("hooks.example.com")


def test_a_public_name_gives_every_address(answers):
    answers["hooks.example.com"] = [PUBLIC, PUBLIC_V6]
    assert allowed_addresses("hooks.example.com") == [PUBLIC, PUBLIC_V6]
    assert allowed_addresses("HOOKS.Example.COM.") == [PUBLIC, PUBLIC_V6]


def test_a_name_that_doesnt_resolve_isnt_a_refusal(answers):
    with pytest.raises(OSError):
        allowed_addresses("nothing.example.com")


# ---------------------------------------------------------------------------
# NOTIFY_ALLOWED_PRIVATE_DESTINATIONS
# ---------------------------------------------------------------------------


def test_the_setting_is_empty_by_default():
    assert settings.notify_allowed_private_destinations == ""


@pytest.mark.parametrize(("allowlist", "host"), [
    ("10.0.0.0/8", "10.2.3.4"),
    (" 10.0.0.0/8 , 192.168.0.0/16 ", "192.168.1.1"),
    ("10.0.0.5", "10.0.0.5"),
    ("10.0.0.0/8", "[::ffff:10.0.0.1]"),
    ("10.0.0.0/8", "0xa.0.0.1"),
    ("fc00::/7", "[fd12::1]"),
    ("127.0.0.0/8", "localhost"),
    ("localhost", "localhost"),
    ("LOCALHOST.", "localhost."),
])
def test_an_install_can_allow_private_hosts_and_cidrs(allow, allowlist, host):
    allow(allowlist)
    assert allowed_addresses(host)


def test_an_allowed_name_may_resolve_to_anything_and_an_allowed_cidr_only_covers_its_own(allow, answers):
    answers["relay.corp.example"] = ["10.9.9.9", "169.254.169.254"]
    answers["other.corp.example"] = ["10.0.0.1", "172.16.0.1"]
    answers["sub.relay.corp.example"] = ["172.16.0.1"]
    allow("relay.corp.example,10.0.0.0/8")
    assert allowed_addresses("relay.corp.example") == ["10.9.9.9", "169.254.169.254"]
    with pytest.raises(DestinationRefusedError):
        allowed_addresses("other.corp.example")  # one of its addresses is outside the CIDR
    with pytest.raises(DestinationRefusedError):
        allowed_addresses("sub.relay.corp.example")  # names match whole


@pytest.mark.parametrize("bad", ["10.0.0.0/33", "http://relay.example", "*.corp.example", "relay.example:25"])
def test_an_entry_that_means_nothing_allows_nothing(allow, bad):
    allow(f"{bad},192.168.0.0/16")
    with pytest.raises(DestinationRefusedError):
        allowed_addresses("10.0.0.1")
    assert allowed_addresses("192.168.0.1") == ["192.168.0.1"]


# ---------------------------------------------------------------------------
# Refused when saved, on both channel APIs
# ---------------------------------------------------------------------------


async def _post(client, api: str, channel_type: str, config: dict) -> httpx.Response:
    body: dict = {"channel_type": channel_type, "config": config}
    if api == "/api/notification-channels":
        body["name"] = "a channel"
    return await client.post(api, json=body)


async def _saved_channel(client, api: str, channel_type: str, config: dict) -> str:
    created = await _post(client, api, channel_type, config)
    assert created.status_code in (200, 201), created.text
    return created.json()["data"]["id"]


async def _store_as_is(api: str, channel_id: str, config: dict) -> None:
    """A config saved before this rule."""
    if api == "/api/notification-channels":
        from agenttel_server.api.notification_channels import _channels

        _channels[channel_id]["config"] = config
        return
    channel = await storage.get_channel(channel_id)
    await storage.save_channel(channel.model_copy(update={"config": config}))


async def _stored_config(api: str, channel_id: str) -> dict:
    if api == "/api/notification-channels":
        from agenttel_server.api.notification_channels import _channels

        return _channels[channel_id]["config"]
    return (await storage.get_channel(channel_id)).config


def _assert_refused(resp: httpx.Response, field: str, *absent: str) -> None:
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["data"] is None
    assert (body["error"]["code"], body["error"]["field"]) == ("destination_not_allowed", field)
    assert body["error"]["message"] == body["detail"]
    assert body["detail"].startswith(f"{field}: this destination isn't allowed")
    for text in absent:
        assert text not in resp.text


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "config", "field"), [
    ("webhook", {"url": "http://127.0.0.1:9000/in"}, "url"),
    ("webhook", {"url": "http://169.254.169.254/latest/meta-data/"}, "url"),
    ("webhook", {"url": "http://2130706433/in"}, "url"),
    ("webhook", {"url": "http://0x7f.1/in"}, "url"),
    ("webhook", {"url": "http://[::ffff:10.0.0.1]/in"}, "url"),
    ("webhook", {"url": "http://localhost./in"}, "url"),
    ("webhook", {"url": "http://user:pw@10.0.0.1/in"}, "url"),
    ("webhook", {"url": "ftp://files.example.com/in"}, "url"),
    ("webhook", {"url": "file:///etc/passwd"}, "url"),
    ("webhook", {"url": "not a url"}, "url"),
    ("webhook", {"url": ["http://example.com"]}, "url"),
    ("slack", {"webhook_url": "http://10.0.0.1/services/x"}, "webhook_url"),
    ("slack", {"url": "http://10.0.0.1/services/x"}, "webhook_url"),
    ("email", {"smtp_host": "127.0.0.1"}, "smtp_host"),
    ("email", {"smtp_host": "localhost"}, "smtp_host"),
    ("email", {"smtp_host": "192.168.1.10", "smtp_port": 25}, "smtp_host"),
])
async def test_a_new_channel_cant_save_an_internal_destination(client, api, channel_type, config, field):
    before = await client.get(api)
    _assert_refused(await _post(client, api, channel_type, config), field, "127.0.0.1", "10.0.0.1", "169.254")
    assert len((await client.get(api)).json()["data"]) == len(before.json()["data"])


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_name_resolving_to_an_internal_address_cant_be_saved(client, api, answers):
    answers["rebind.example.com"] = [PUBLIC, "10.0.0.7"]
    _assert_refused(await _post(client, api, "webhook", {"url": "https://rebind.example.com/in"}), "url", "10.0.0.7")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_edit_cant_save_an_internal_destination_and_changes_nothing(client, api):
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    edit = await client.patch(f"{api}/{channel_id}", json={"config": {"url": "http://192.168.0.1/in"}})
    _assert_refused(edit, "url", "192.168")
    assert await _stored_config(api, channel_id) == {"url": "https://hooks.example.com/in"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_edit_of_another_key_on_an_older_internal_channel_is_refused(client, api):
    """The saved config is what is checked, not only what the edit sent."""
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    await _store_as_is(api, channel_id, {"url": "http://10.0.0.1/in"})
    edit = await client.patch(f"{api}/{channel_id}", json={"config": {"url": "http://10.0.0.1/in", "channel": "x"}})
    _assert_refused(edit, "url")
    # Turning it off is no change to where it sends.
    assert (await client.patch(f"{api}/{channel_id}", json={"enabled": False})).status_code == 200


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_public_destination_and_one_that_doesnt_resolve_are_saved(client, api, answers):
    answers["hooks.example.com"] = [PUBLIC]
    await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    await _saved_channel(client, api, "webhook", {"url": "https://not-yet.example.com/in"})  # checked again at send
    await _saved_channel(client, api, "email", {"smtp_host": "hooks.example.com"})


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slow_answer_from_dns_doesnt_hold_a_save_back(client, api, monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.01)

    def slow(host: str) -> list[str]:
        threading.Event().wait(0.2)
        return ["10.0.0.1"]

    monkeypatch.setattr(destinations, "_lookup", slow)
    await _saved_channel(client, api, "webhook", {"url": "https://slow.example.com/in"})


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_the_install_allowlist_lets_a_channel_save_an_internal_destination(client, api, allow):
    allow("10.0.0.0/8,mail.corp.example")
    await _saved_channel(client, api, "webhook", {"url": "http://10.1.2.3/in"})
    await _saved_channel(client, api, "email", {"smtp_host": "mail.corp.example"})


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_email_channel_without_a_mail_server_saves_and_is_checked_at_send(client, api):
    """Nothing was picked: localhost:587 is the dispatcher's default. The send refuses it (below)."""
    await _saved_channel(client, api, "email", {"address": "ops@example.com"})


# ---------------------------------------------------------------------------
# Refused at send and at Test: nothing sent, a plain answer
# ---------------------------------------------------------------------------


def _channel(channel_type: str, config: dict) -> NotificationChannel:
    return NotificationChannel(id="c1", channel_type=channel_type, config=config)


@pytest.mark.parametrize(("dispatcher", "channel_type", "key"), [
    (WebhookDispatcher(), "webhook", "url"),
    (SlackDispatcher(), "slack", "webhook_url"),
    (SlackDispatcher(), "slack", "url"),
])
@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://169.254.169.254/latest", "http://0x7f.1/x", "gopher://x.example/"])
async def test_http_dispatchers_send_nothing_to_a_refused_destination(dispatcher, channel_type, key, url):
    with _no_connection():
        outcome = await dispatcher.deliver(_channel(channel_type, {key: url}), "r", "S", "B")
        assert not await dispatcher.dispatch(_channel(channel_type, {key: url}), "r", "S", "B")
    assert (outcome.delivered, outcome.problem, outcome.status_code) == (False, "not_allowed", None)


@pytest.mark.parametrize("config", [
    {"smtp_host": "127.0.0.1"},
    {"smtp_host": "0x7f.1"},
    {"smtp_host": "metadata.example.com"},
    {},  # the default, localhost
    {"smtp_host": None},
    {"smtp_port": 6379},
    {"smtp_host": 7},
])
async def test_the_email_dispatcher_sends_nothing_to_a_refused_mail_server(config, answers):
    answers["metadata.example.com"] = ["169.254.169.254"]
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        outcome = await EmailDispatcher().deliver(_channel("email", {"use_tls": False, **config}), "a@b.c", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")


@pytest.mark.parametrize(("channel_type", "config"), [
    ("webhook", {"url": "http://10.0.0.1/in", "headers": {"Authorization": "Bearer secret-token"}}),
    ("slack", {"webhook_url": "http://10.0.0.1/in"}),
    ("email", {"smtp_host": "10.0.0.1", "recipients": ["ops@example.com"], "username": "u", "password": "secret-token"}),
])
async def test_a_core_test_answers_plainly_and_keeps_the_outcome(client, channel_type, config):
    api = CHANNEL_APIS[0]
    channel_id = await _saved_channel(client, api, "slack", {"webhook_url": "https://hooks.example.com/in"})
    channel = await storage.get_channel(channel_id)
    await storage.save_channel(channel.model_copy(update={"channel_type": channel_type, "config": config}))

    with _no_connection(), patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        resp = await client.post(f"{api}/{channel_id}/test")

    assert resp.status_code == 200
    assert resp.json()["data"] == {"delivered": False, "message": NOT_ALLOWED, "channel_id": channel_id}
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["last_test_status"] == "failed"


async def test_the_other_apis_test_refuses_too(client):
    api = CHANNEL_APIS[1]
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    await _store_as_is(api, channel_id, {"url": "http://169.254.169.254/latest/meta-data"})

    resp = await client.post(f"{api}/{channel_id}/test")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert (data["status"], data["message"]) == ("failed", NOT_ALLOWED)
    assert "169.254" not in resp.text
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["last_test_status"] == "failed"


async def test_a_test_of_an_allowed_destination_keeps_its_delivery_detail(client, allow):
    allow("10.0.0.0/8")
    api = CHANNEL_APIS[0]
    channel_id = await _saved_channel(client, api, "webhook", {"url": "http://10.0.0.8/in"})
    http = MagicMock()
    http.__aenter__.return_value.post.side_effect = httpx.ConnectError("refused")
    with patch("httpx.AsyncClient", return_value=http):
        resp = await client.post(f"{api}/{channel_id}/test")
    assert resp.json()["data"]["message"] == "Couldn't reach 10.0.0.8"


async def test_sending_through_the_service_records_a_refused_destination_as_failed(client, monkeypatch):
    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr("agenttel_server.platform.dispatchers.base.asyncio.sleep", no_wait)
    channel = NotificationChannel(id=f"c-{id(monkeypatch)}", channel_type="webhook", config={"url": "http://10.0.0.1/in"})
    await storage.save_channel(channel)
    with _no_connection():
        record = await notification_service.send("webhook", "ops", "S", "B")
    assert record.status == "failed"


# ---------------------------------------------------------------------------
# Pinned: the name is looked up once, and the connection goes to what was checked
# ---------------------------------------------------------------------------


def _recording_transport(seen: list[httpx.Request], fail: frozenset[str] = frozenset()) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in fail:
            raise httpx.ConnectError("no route")
        seen.append(request)
        return httpx.Response(204)

    return httpx.MockTransport(handler)


async def test_the_connection_goes_to_the_checked_address_with_host_and_sni_kept(answers):
    answers["hooks.example.com"] = [PUBLIC]
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=PinnedTransport(_recording_transport(seen))) as client:
        resp = await client.post("https://hooks.example.com:8443/in?x=1", json={"a": 1})

    assert resp.status_code == 204
    [request] = seen
    assert (request.url.scheme, request.url.host, request.url.port) == ("https", PUBLIC, 8443)
    assert request.url.path == "/in"
    assert request.url.query == b"x=1"
    assert request.headers["host"] == "hooks.example.com:8443"
    assert request.extensions["sni_hostname"] == "hooks.example.com"


async def test_an_ipv6_answer_is_connected_to_in_brackets(answers):
    answers["hooks.example.com"] = [PUBLIC_V6]
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=PinnedTransport(_recording_transport(seen))) as client:
        await client.post("https://hooks.example.com/in")
    assert seen[0].url.host == PUBLIC_V6
    assert seen[0].url.netloc.decode() == f"[{PUBLIC_V6}]"


async def test_the_next_checked_address_is_tried_when_one_has_no_route(answers):
    answers["hooks.example.com"] = [PUBLIC_V6, PUBLIC]
    seen: list[httpx.Request] = []
    transport = PinnedTransport(_recording_transport(seen, frozenset({PUBLIC_V6})))
    async with httpx.AsyncClient(transport=transport) as client:
        assert (await client.post("https://hooks.example.com/in", content=b"body")).status_code == 204
    assert seen[0].url.host == PUBLIC
    assert seen[0].content == b"body"


async def test_a_name_that_rebinds_after_the_check_is_refused_at_connect(monkeypatch):
    """Public for the first look, private for the next: what connects is what counts."""
    answers_in_turn = iter([[PUBLIC], ["169.254.169.254"]])
    monkeypatch.setattr(destinations, "_lookup", lambda host: next(answers_in_turn))
    channel = _channel("webhook", {"url": "https://rebind.example.com/in"})

    outcome = await WebhookDispatcher().deliver(channel, "r", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "not_allowed")


async def test_the_connection_refuses_a_private_answer_by_itself(answers):
    answers["rebind.example.com"] = ["10.0.0.1"]
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=PinnedTransport(_recording_transport(seen))) as client:
        with pytest.raises(DestinationRefusedError):
            await client.post("https://rebind.example.com/in")
    assert seen == []


async def test_a_name_that_doesnt_resolve_is_unreachable(answers):
    outcome = await WebhookDispatcher().deliver(_channel("webhook", {"url": "https://gone.example.com/in"}), "r", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "unreachable")


def _certificate(tmp_path: Path, name: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / f"{name}.crt", tmp_path / f"{name}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return cert_path, key_path


class _Receiver:
    """A real HTTP(S) server on loopback that answers ``status`` and remembers what it got."""

    def __init__(self, status: int = 204, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self.requests: list[tuple[str, str]] = []  # request line, Host
        self.sni: list[str | None] = []
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with_body = 0
        line = (await reader.readline()).decode()
        host = ""
        while True:
            header = (await reader.readline()).decode().strip()
            if not header:
                break
            name, _, value = header.partition(":")
            if name.lower() == "host":
                host = value.strip()
            if name.lower() == "content-length":
                with_body = int(value)
        await reader.readexactly(with_body)
        self.requests.append((line.strip(), host))
        extra = "".join(f"{name}: {value}\r\n" for name, value in self.headers.items())
        writer.write(f"HTTP/1.1 {self.status} X\r\nContent-Length: 0\r\nConnection: close\r\n{extra}\r\n".encode())
        await writer.drain()
        writer.close()

    async def __aenter__(self) -> _Receiver:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self.tls)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()

    tls: ssl.SSLContext | None = None

    def serve_tls(self, cert: Path, key: Path) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        context.sni_callback = lambda _sock, name, _ctx: self.sni.append(name)
        self.tls = context


async def test_tls_goes_to_the_checked_address_under_the_name_in_the_url(tmp_path, answers, allow):
    """A real handshake: the name is sent as SNI and the certificate checked against it, not the address."""
    cert, key = _certificate(tmp_path, "receiver.test")
    answers["receiver.test"] = ["127.0.0.1"]
    allow("receiver.test")
    receiver = _Receiver()
    receiver.serve_tls(cert, key)
    trusting = ssl.create_default_context(cafile=str(cert))

    async with receiver:
        transport = PinnedTransport(httpx.AsyncHTTPTransport(verify=trusting))
        async with httpx.AsyncClient(transport=transport) as client:
            resp = await client.post(f"https://receiver.test:{receiver.port}/in", json={"a": 1})

    assert resp.status_code == 204
    assert receiver.sni == ["receiver.test"]
    assert receiver.requests == [("POST /in HTTP/1.1", f"receiver.test:{receiver.port}")]


async def test_a_certificate_for_another_name_fails_the_handshake(tmp_path, answers, allow):
    cert, key = _certificate(tmp_path, "receiver.test")
    answers["other.test"] = ["127.0.0.1"]
    allow("other.test")
    receiver = _Receiver()
    receiver.serve_tls(cert, key)
    trusting = ssl.create_default_context(cafile=str(cert))

    async with receiver:
        transport = PinnedTransport(httpx.AsyncHTTPTransport(verify=trusting))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(httpx.ConnectError):
                await client.post(f"https://other.test:{receiver.port}/in")

    assert receiver.requests == []


@pytest.mark.parametrize(("dispatcher", "channel_type", "key"), [
    (WebhookDispatcher(), "webhook", "url"),
    (SlackDispatcher(), "slack", "webhook_url"),
])
async def test_a_redirect_is_a_failed_delivery_and_isnt_followed(dispatcher, channel_type, key, allow):
    allow("127.0.0.1")
    async with _Receiver(status=302, headers={"Location": "http://127.0.0.1:1/metadata"}) as receiver:
        outcome = await dispatcher.deliver(
            _channel(channel_type, {key: f"http://127.0.0.1:{receiver.port}/in"}), "r", "S", "B",
        )
    assert (outcome.delivered, outcome.status_code, outcome.problem) == (False, 302, "http")
    assert len(receiver.requests) == 1


async def test_a_real_delivery_reaches_an_allowed_receiver(allow, answers):
    allow("receiver.test")
    answers["receiver.test"] = ["127.0.0.1"]
    async with _Receiver() as receiver:
        outcome = await WebhookDispatcher().deliver(
            _channel("webhook", {"url": f"http://receiver.test:{receiver.port}/in"}), "r", "S", "B",
        )
    assert outcome.delivered
    assert receiver.requests == [("POST /in HTTP/1.1", f"receiver.test:{receiver.port}")]


# ---------------------------------------------------------------------------
# STARTTLS, against a fake SMTP server
# ---------------------------------------------------------------------------


class _FakeSmtp(threading.Thread):
    """Just enough ESMTP: STARTTLS with the given certificate, AUTH PLAIN, one message."""

    def __init__(self, cert: Path, key: Path, *, starttls: bool = True) -> None:
        super().__init__(daemon=True)
        self._tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls.load_cert_chain(cert, key)
        self._starttls = starttls
        self._sock = socket.create_server(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.tls_used = False
        self.auth_lines: list[str] = []
        self.delivered: list[str] = []

    def run(self) -> None:
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            try:
                self._session(conn)
            except (OSError, ssl.SSLError, ValueError):
                pass
            finally:
                conn.close()

    def _session(self, conn: socket.socket) -> None:
        conn.settimeout(5)
        stream = conn.makefile("rb")
        conn.sendall(b"220 fake ESMTP\r\n")
        while True:
            raw = stream.readline()
            if not raw:
                return
            command = raw.decode(errors="replace").strip()
            verb = command.split(" ")[0].upper()
            if verb in ("EHLO", "HELO"):
                conn.sendall(b"250-fake\r\n" + (b"250-STARTTLS\r\n" if self._starttls else b"") + b"250 AUTH PLAIN\r\n")
            elif verb == "STARTTLS":
                conn.sendall(b"220 go ahead\r\n")
                conn = self._tls.wrap_socket(conn, server_side=True)
                stream = conn.makefile("rb")
                self.tls_used = True
            elif verb == "AUTH":
                self.auth_lines.append(command)
                conn.sendall(b"235 ok\r\n")
            elif verb in ("MAIL", "RCPT", "RSET", "NOOP"):
                conn.sendall(b"250 ok\r\n")
            elif verb == "DATA":
                conn.sendall(b"354 go\r\n")
                body = b""
                while not body.endswith(b"\r\n.\r\n"):
                    chunk = stream.readline()
                    if not chunk:
                        return
                    body += chunk
                self.delivered.append(body.decode(errors="replace"))
                conn.sendall(b"250 queued\r\n")
            elif verb == "QUIT":
                conn.sendall(b"221 bye\r\n")
                return
            else:
                conn.sendall(b"500 what\r\n")

    def stop(self) -> None:
        self._sock.close()


@pytest.fixture
def mail_server(tmp_path, answers, allow):
    """A fake mail server with a certificate for mail.test, allowed by name, and how to trust that certificate."""
    cert, key = _certificate(tmp_path, "mail.test")
    answers["mail.test"] = ["127.0.0.1"]
    answers["other.test"] = ["127.0.0.1"]
    allow("mail.test,other.test")
    server = _FakeSmtp(cert, key)
    server.start()
    server.cert = cert
    yield server
    server.stop()


@pytest.fixture
def trust_the_mail_server(mail_server, monkeypatch):
    real = ssl.create_default_context
    monkeypatch.setattr(email_module.ssl, "create_default_context", lambda: real(cafile=str(mail_server.cert)))


def _email(server: _FakeSmtp, **config) -> NotificationChannel:
    return _channel("email", {
        "smtp_host": "mail.test", "smtp_port": server.port, "username": "ops", "password": "the-password", **config,
    })


async def test_starttls_refuses_a_certificate_it_cant_verify_and_keeps_the_password(mail_server):
    outcome = await EmailDispatcher().deliver(_email(mail_server), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert mail_server.auth_lines == []
    assert mail_server.delivered == []


async def test_starttls_refuses_an_unverified_certificate_on_a_plain_address(mail_server, allow):
    """The same with no name to look up: the certificate's trust alone stops the login."""
    allow("127.0.0.1")
    outcome = await EmailDispatcher().deliver(_email(mail_server, smtp_host="127.0.0.1"), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert mail_server.auth_lines == []
    assert mail_server.delivered == []


async def test_starttls_delivers_to_a_certificate_it_can_verify(mail_server, trust_the_mail_server):
    outcome = await EmailDispatcher().deliver(_email(mail_server), "a@example.com", "S", "B")
    assert outcome.delivered
    assert mail_server.tls_used
    assert len(mail_server.auth_lines) == 1
    assert len(mail_server.delivered) == 1


async def test_starttls_checks_the_name_on_the_certificate(mail_server, trust_the_mail_server):
    """other.test resolves to the same server, and the certificate is trusted, but it isn't for that name."""
    outcome = await EmailDispatcher().deliver(_email(mail_server, smtp_host="other.test"), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert mail_server.auth_lines == []


@pytest.mark.parametrize("off", [False, "false", "False", " FALSE "])
async def test_verify_ssl_explicitly_false_uses_an_unverified_context(mail_server, off):
    outcome = await EmailDispatcher().deliver(_email(mail_server, verify_ssl=off), "a@example.com", "S", "B")
    assert outcome.delivered
    assert mail_server.tls_used


@pytest.mark.parametrize("on", [True, "true", None, 0, "", "no", "off"])
async def test_anything_but_explicitly_false_verifies(mail_server, on):
    outcome = await EmailDispatcher().deliver(_email(mail_server, verify_ssl=on), "a@example.com", "S", "B")
    assert not outcome.delivered
    assert mail_server.auth_lines == []


async def test_the_mail_connection_goes_to_the_checked_address(mail_server, answers):
    """Only the check looks the name up: a name that changes its answer afterwards doesn't move the connection."""
    calls: list[str] = []
    real = socket.create_connection

    def recording(address, *args, **kwargs):
        calls.append(address[0])
        return real(address, *args, **kwargs)

    with patch.object(email_module.socket, "create_connection", recording):
        await EmailDispatcher().deliver(_email(mail_server, use_tls=False), "a@example.com", "S", "B")

    assert calls == ["127.0.0.1"]
    assert len(mail_server.delivered) == 1


# -- verify_ssl off is a new destination for a kept secret -------------------

EMAIL = {"smtp_host": "mail.example.com", "username": "ops@example.com", "password": "Pw_Zq8vR2mXp9KwN4tLmQ"}


@pytest.mark.parametrize("off", [False, "false", "FALSE"])
@pytest.mark.parametrize("stored", [EMAIL, {**EMAIL, "verify_ssl": True}, {**EMAIL, "verify_ssl": "true"}])
def test_turning_verify_ssl_off_needs_the_password_typed_again(stored, off):
    with pytest.raises(DestinationChangedError):
        apply_config_edit(stored, {"verify_ssl": off}, partial=True, channel_type="email")
    typed = apply_config_edit(stored, {"verify_ssl": off, "password": "typed-again-1234"}, partial=True, channel_type="email")
    assert (typed["verify_ssl"], typed["password"]) == (off, "typed-again-1234")


@pytest.mark.parametrize(("before", "after"), [(False, True), (False, "false"), ("false", False), (True, "true")])
def test_turning_verify_ssl_on_or_leaving_it_is_no_change(before, after):
    stored = {**EMAIL, "verify_ssl": before}
    edited = apply_config_edit(stored, {"verify_ssl": after}, partial=True, channel_type="email")
    assert edited["password"] == EMAIL["password"]


def test_verifies_tls_reads_only_explicit_false_as_off():
    assert not verifies_tls({"verify_ssl": False})
    assert not verifies_tls({"verify_ssl": "false"})
    assert all(verifies_tls(c) for c in ({}, {"verify_ssl": True}, {"verify_ssl": None}, {"verify_ssl": 0}, {"verify_ssl": ""}))


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_turning_verify_ssl_off_is_refused_on_both_apis(client, api):
    channel_id = await _saved_channel(client, api, "email", EMAIL)
    refused = await client.patch(f"{api}/{channel_id}", json={"config": {**EMAIL, "password": "…", "verify_ssl": False}})
    assert refused.status_code == 422, refused.text
    assert (refused.json()["error"]["code"], refused.json()["error"]["field"]) == ("destination_changed", "password")
    assert EMAIL["password"] not in refused.text
    assert "verify_ssl" not in await _stored_config(api, channel_id)


def test_the_ip_rules_read_a_mapped_address_as_its_ipv4():
    assert destinations._is_internal(ipaddress.ip_address("::ffff:10.0.0.1"))
    assert not destinations._is_internal(ipaddress.ip_address("::ffff:8.8.8.8"))
