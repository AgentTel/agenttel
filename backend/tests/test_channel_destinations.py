"""A channel never sends to a private or internal address, however it is written or resolved.

    saved config ──▶ 422 destination_not_allowed for an address or local name, naming the field; no DNS
    a send or Test ─▶ nothing is sent, not even a probe: "This destination isn't allowed" for an address or
                      local name, "Couldn't deliver to this destination" for a name refused or not resolved
    the connection ─▶ looks the name up, checks every address, connects to a checked one
                      with Host and TLS name kept; a redirect is a failed delivery
    STARTTLS ───────▶ checks the certificate and name, unless verify_ssl is explicitly false

The HTTP and SMTP servers here are real, on loopback, reached through the install's allowlist.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import logging
import socket
import ssl
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.dispatchers import email as email_module
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher
from agenttel_server.platform.notifications import notification_service

CHANNEL_APIS = ("/api/notifications/channels", "/api/notification-channels")
PUBLIC = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
NOT_ALLOWED = "This destination isn't allowed"
UNDELIVERABLE = "Couldn't deliver to this destination"
NO_MAIL_SERVER = "No mail server is set for this channel"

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


@pytest.mark.parametrize("host", ["1" * 4301, "1." + "9" * 4400, "0" + "7" * 5000, "0x" + "f" * 5000, "1.1.1." + "1" * 41])
def test_a_number_too_long_to_be_an_address_is_refused(host):
    with pytest.raises(DestinationRefusedError):
        allowed_addresses(host)


def test_a_refusal_says_whether_dns_was_asked(answers):
    answers["redis"] = ["172.18.0.5"]
    with pytest.raises(DestinationRefusedError) as named:
        allowed_addresses("redis")
    assert named.value.after_lookup is True
    for host in ("10.0.0.1", "localhost", "256.1.1.1"):
        with pytest.raises(DestinationRefusedError) as written:
            allowed_addresses(host)
        assert written.value.after_lookup is False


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


@pytest.mark.parametrize(("entry", "allowed", "still_refused"), [
    ("::ffff:10.0.0.0/104", ["10.0.0.1", "[::ffff:10.0.0.1]", "10.255.255.255"], ["172.16.0.1", "[fd12::1]"]),
    ("::ffff:10.0.0.7", ["10.0.0.7", "[::ffff:10.0.0.7]"], ["10.0.0.8"]),
    ("127.1", ["127.1", "127.0.0.1", "0x7f.1"], ["127.0.0.2"]),
    ("2130706433", ["2130706433", "127.0.0.1"], ["127.0.0.2"]),
    ("0x7f.1", ["127.0.0.1"], ["127.0.0.2"]),
    ("0177.0.0.1", ["127.0.0.1"], ["127.0.0.2"]),
    ("[fd12::1]", ["[fd12::1]"], ["[fd12::2]"]),
])
def test_an_allowlist_entry_is_read_as_the_address_it_is(allow, entry, allowed, still_refused):
    allow(entry)
    for host in allowed:
        assert allowed_addresses(host), host
    for host in still_refused:
        with pytest.raises(DestinationRefusedError):
            allowed_addresses(host)


@pytest.mark.parametrize("entry", [
    "::ffff:0:0/90", "::/0",  # wider than the IPv4 addresses inside IPv6, which are read as IPv4
    "*.internal", "hook.internal:8080", "10.0.0.0/33", "256.1.1.1", "1.2.3.4.5", "foo.0x7f", "http://relay.example",
])
def test_an_unusable_allowlist_entry_logs_a_warning_at_startup(allow, entry, caplog):
    """A wrong entry fails closed, and would otherwise leave the operator guessing."""
    allow(f"{entry},192.168.0.0/16")
    destinations._parse_allowlist.cache_clear()

    class StopError(Exception):
        pass

    from agenttel_server import main

    with (
        caplog.at_level(logging.WARNING, logger=destinations.logger.name),
        patch.object(main.redis_client, "initialize", AsyncMock(side_effect=StopError)),
        pytest.raises(StopError),
    ):
        asyncio.run(_start(main))

    assert any(entry in r.getMessage() and "NOTIFY_ALLOWED_PRIVATE_DESTINATIONS" in r.getMessage() for r in caplog.records)


async def _start(main) -> None:
    async with main.lifespan(main.app):
        raise AssertionError("startup went on")


@pytest.mark.parametrize("entry", ["10.0.0.0/8", "::ffff:10.0.0.0/104", "127.1", "2130706433", "mail.corp.example", "fd00::/8"])
def test_a_usable_allowlist_entry_logs_nothing(allow, entry, caplog):
    allow(entry)
    destinations._parse_allowlist.cache_clear()
    with caplog.at_level(logging.WARNING, logger=destinations.logger.name):
        destinations.warn_about_unusable_allowlist()
    assert caplog.records == []


# ---------------------------------------------------------------------------
# Refused when saved, on both channel APIs: addresses and local names, never a DNS question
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
    ("slack", {"webhook_url": "http://10.0.0.1/services/x"}, "webhook_url"),
    ("slack", {"url": "http://10.0.0.1/services/x"}, "webhook_url"),
    ("email", {"smtp_host": "127.0.0.1"}, "smtp_host"),
    ("email", {"smtp_host": "localhost"}, "smtp_host"),
    ("email", {"smtp_host": "192.168.1.10", "smtp_port": 25}, "smtp_host"),
    # Numbers too long to be an address, and any way of overflowing the parser.
    ("webhook", {"url": "http://" + "1" * 4301 + "/"}, "url"),
    ("webhook", {"url": "http://0" + "7" * 5000 + "/"}, "url"),
    ("webhook", {"url": "http://0x" + "f" * 5000 + "/"}, "url"),
    ("email", {"smtp_host": "9" * 5000}, "smtp_host"),
    ("slack", {"webhook_url": "http://1." + "9" * 4400 + "/"}, "webhook_url"),
    # Local names: no DNS is asked, and a name's answer isn't what refuses them.
    ("webhook", {"url": "http://localhost.localdomain/in"}, "url"),
    ("webhook", {"url": "http://ip6-localhost/in"}, "url"),
    ("webhook", {"url": "http://ip6-loopback/in"}, "url"),
    ("webhook", {"url": "http://anything.localhost/in"}, "url"),
])
async def test_a_new_channel_cant_save_an_internal_destination(client, api, channel_type, config, field):
    before = await client.get(api)
    _assert_refused(await _post(client, api, channel_type, config), field, "127.0.0.1", "10.0.0.1", "169.254")
    assert len((await client.get(api)).json()["data"]) == len(before.json()["data"])


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "config"), [
    ("webhook", {"url": "http://redis:6379/"}),
    ("webhook", {"url": "http://nope:6379/"}),
    ("slack", {"webhook_url": "https://rebind.example.com/in"}),
    ("email", {"smtp_host": "mail.internal"}),
])
async def test_saving_a_name_asks_no_dns_question(client, api, monkeypatch, channel_type, config):
    """What a name resolves to isn't an answer a save can give: any tenant admin could list internal names."""
    monkeypatch.setattr(destinations, "_lookup", MagicMock(side_effect=AssertionError("a save asked DNS")))
    await _saved_channel(client, api, channel_type, config)
    destinations._lookup.assert_not_called()


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_name_saved_public_that_resolves_internal_is_refused_at_send(client, api, answers):
    answers["rebind.example.com"] = [PUBLIC, "10.0.0.7"]
    await _saved_channel(client, api, "webhook", {"url": "https://rebind.example.com/in"})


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
    await _saved_channel(client, api, "webhook", {"url": "https://not-yet.example.com/in"})  # checked at send
    await _saved_channel(client, api, "email", {"smtp_host": "hooks.example.com"})


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_the_install_allowlist_lets_a_channel_save_an_internal_destination(client, api, allow):
    allow("10.0.0.0/8,mail.corp.example")
    await _saved_channel(client, api, "webhook", {"url": "http://10.1.2.3/in"})
    await _saved_channel(client, api, "email", {"smtp_host": "mail.corp.example"})


# -- What gets pasted --------------------------------------------------------


_URL_FIELDS = [("webhook", "url"), ("slack", "webhook_url"), ("slack", "url")]


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "key"), _URL_FIELDS)
@pytest.mark.parametrize("pasted", [
    "  https://hooks.example.com/in",
    "https://hooks.example.com/in  ",
    "  https://hooks.example.com/in  ",
    "https://hooks.example.com/in\n",
    "\thttps://hooks.example.com/in\r\n",
])
async def test_a_pasted_url_is_saved_trimmed(client, api, channel_type, key, pasted):
    channel_id = await _saved_channel(client, api, channel_type, {key: pasted})
    field = "webhook_url" if channel_type == "slack" else key
    assert await _stored_config(api, channel_id) == {field: "https://hooks.example.com/in"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("pasted", ["  mail.example.com", "mail.example.com  ", "mail.example.com\n"])
async def test_a_pasted_mail_server_is_saved_trimmed(client, api, pasted):
    channel_id = await _saved_channel(client, api, "email", {"smtp_host": pasted})
    assert (await _stored_config(api, channel_id))["smtp_host"] == "mail.example.com"


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "key"), _URL_FIELDS)
async def test_an_edit_trims_too(client, api, channel_type, key):
    channel_id = await _saved_channel(client, api, channel_type, {key: "https://hooks.example.com/in"})
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {key: " https://hooks.example.com/other\n"}})
    assert edited.status_code == 200, edited.text
    field = "webhook_url" if channel_type == "slack" else key
    assert (await _stored_config(api, channel_id))[field] == "https://hooks.example.com/other"


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_url_saved_with_spaces_before_is_cleaned_by_the_next_edit(client, api):
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    await _store_as_is(api, channel_id, {"url": " https://hooks.example.com/in\n", "name": "a"})
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {"url": " https://hooks.example.com/in\n", "name": "b"}})
    assert edited.status_code == 200, edited.text
    assert await _stored_config(api, channel_id) == {"url": "https://hooks.example.com/in", "name": "b"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "key"), [("webhook", "url"), ("slack", "webhook_url")])
@pytest.mark.parametrize("value", [
    "hooks.example.com/in", "  hooks.example.com/in  ", "ftp://hooks.example.com/in", "file:///etc/passwd", "mailto:a@example.com",
    "not a url", "https://", "//hooks.example.com/in", 7, True, ["https://hooks.example.com/in"], {"a": 1},
])
async def test_what_isnt_an_http_url_says_so(client, api, channel_type, key, value):
    answer = await _post(client, api, channel_type, {key: value})
    assert answer.status_code == 422, answer.text
    message = f"{key} must be an http:// or https:// URL"
    assert answer.json()["error"] == {"code": "invalid_config", "message": message, "field": key}
    assert answer.json()["detail"] == message


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_edit_says_so_too(client, api):
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    answer = await client.patch(f"{api}/{channel_id}", json={"config": {"url": "hooks.example.com/in"}})
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "invalid_config"
    assert await _stored_config(api, channel_id) == {"url": "https://hooks.example.com/in"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("url", ["http://localhost:9000/hook", " http://10.0.0.5/hook ", "http://127.0.0.1/\n", "http://169.254.169.254/"])
async def test_a_real_address_or_local_name_stays_not_allowed(client, api, url):
    answer = await _post(client, api, "webhook", {"url": url})
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "destination_not_allowed"


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "key"), [("webhook", "url"), ("slack", "webhook_url"), ("email", "smtp_host")])
@pytest.mark.parametrize("blank", ["", "   ", "\n"])
async def test_a_blank_destination_saves_and_is_empty(client, api, channel_type, key, blank):
    channel_id = await _saved_channel(client, api, channel_type, {key: blank})
    assert (await _stored_config(api, channel_id))[key] == ""


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_masked_url_with_spaces_around_it_still_keeps_the_stored_one(client, api):
    secret = "https://hooks.example.com/services/T0ABC/B0DEF/abcdefghijkl"
    channel_id = await _saved_channel(client, api, "webhook", {"url": secret})
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]["url"]
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {"url": f" {shown}\n", "name": "b"}})
    assert edited.status_code == 200, edited.text
    assert (await _stored_config(api, channel_id))["url"] == secret


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_email_channel_without_a_mail_server_saves_and_is_checked_at_send(client, api):
    """Nothing was picked: localhost:587 is the dispatcher's default. The send refuses it (below)."""
    await _saved_channel(client, api, "email", {"address": "ops@example.com"})


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("config", [
    {"url": "http://\ud800.example.com/"},
    {"url": "https://example.com/\ud800"},
    {"\ud800": "x"},
    {"nested": {"deep": ["\udfff"]}},
])
async def test_a_config_with_a_broken_character_is_a_422_on_create_and_edit(client, api, config):
    """JSON can carry half a surrogate pair, and no text can be stored or answered with one."""
    name = ', "name": "a channel"' if api == CHANNEL_APIS[1] else ""
    raw = json.dumps(config).encode()
    created = await client.post(
        api, content=b'{"channel_type": "webhook", "config": ' + raw + name.encode() + b"}",
        headers={"Content-Type": "application/json"},
    )
    assert created.status_code == 422, created.text
    assert created.json()["error"]["code"] == "invalid_input"

    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    edited = await client.patch(
        f"{api}/{channel_id}", content=b'{"config": ' + raw + b"}", headers={"Content-Type": "application/json"},
    )
    assert edited.status_code == 422, edited.text
    assert edited.json()["error"]["code"] == "invalid_input"
    assert await _stored_config(api, channel_id) == {"url": "https://hooks.example.com/in"}


@pytest.mark.parametrize(("api", "body"), [
    (CHANNEL_APIS[1], b'{"name": "\\ud800", "channel_type": "webhook", "config": {}}'),
    (CHANNEL_APIS[0], b'{"channel_type": "\\ud800", "config": {}}'),
])
async def test_a_broken_character_in_the_name_or_type_is_a_422_too(client, api, body):
    resp = await client.post(api, content=body, headers={"Content-Type": "application/json"})
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "invalid_input"), resp.text


async def test_a_broken_character_in_a_new_name_is_a_422(client):
    api = CHANNEL_APIS[1]
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    resp = await client.patch(
        f"{api}/{channel_id}", content=b'{"name": "\\ud800"}', headers={"Content-Type": "application/json"},
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "invalid_input"), resp.text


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


@pytest.mark.parametrize(("config", "problem"), [
    ({"smtp_host": "127.0.0.1"}, "not_allowed"),
    ({"smtp_host": "0x7f.1"}, "not_allowed"),
    ({"smtp_host": 7}, "not_allowed"),
    ({"smtp_host": "metadata.example.com"}, "refused_name"),
    ({"smtp_host": "gone.example.com"}, "unresolved_name"),
])
async def test_the_email_dispatcher_sends_nothing_to_a_refused_mail_server(config, problem, answers):
    answers["metadata.example.com"] = ["169.254.169.254"]
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        outcome = await EmailDispatcher().deliver(_channel("email", {"use_tls": False, **config}), "a@b.c", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, problem)


NO_SERVER = [{}, {"smtp_host": None}, {"smtp_host": ""}, {"smtp_port": 6379}]


@pytest.mark.parametrize("config", NO_SERVER)
async def test_email_with_no_mail_server_says_so_and_tries_nothing(config):
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        outcome = await EmailDispatcher().deliver(_channel("email", {"use_tls": False, **config}), "a@b.c", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "no_mail_server")


@pytest.mark.parametrize("allowlist", ["localhost", "127.0.0.0/8"])
async def test_email_with_no_mail_server_uses_localhost_when_the_install_allows_it(allow, allowlist, install_tenant):
    allow(allowlist)
    smtp = MagicMock()
    with patch.object(email_module, "PinnedSMTP", smtp):
        outcome = await EmailDispatcher().deliver(_channel("email", {"use_tls": False}), "a@b.c", "S", "B")
    assert outcome.delivered
    assert smtp.call_args.args[:2] == ("localhost", 587)


async def test_a_core_test_of_email_with_no_mail_server_answers_plainly(client):
    api = CHANNEL_APIS[0]
    channel_id = await _saved_channel(client, api, "email", {"address": "a@example.com"})
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        resp = await client.post(f"{api}/{channel_id}/test")
    assert resp.json()["data"] == {"delivered": False, "message": NO_MAIL_SERVER, "channel_id": channel_id}
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["last_test_status"] == "failed"


# -- A refused name and one that doesn't resolve look the same ---------------


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "key"), [("webhook", "url"), ("slack", "webhook_url")])
async def test_a_test_says_the_same_for_a_refused_name_and_an_unresolved_one(client, api, answers, channel_type, key):
    """Otherwise any tenant admin could list internal service names."""
    answers["redis"] = ["172.18.0.5"]
    refused = await _saved_channel(client, api, channel_type, {key: "http://redis:6379/"})
    unresolved = await _saved_channel(client, api, channel_type, {key: "http://nope:6379/"})

    with _no_connection():
        answer_refused = await client.post(f"{api}/{refused}/test")
        answer_unresolved = await client.post(f"{api}/{unresolved}/test")

    assert answer_refused.status_code == answer_unresolved.status_code == 200
    one, other = answer_refused.json()["data"], answer_unresolved.json()["data"]
    one.pop("channel_id", None), other.pop("channel_id", None), one.pop("tested_at", None), other.pop("tested_at", None)
    assert one == other
    assert one["message"] == UNDELIVERABLE


async def test_the_email_test_says_the_same_for_a_refused_name_and_an_unresolved_one(client, answers):
    api = CHANNEL_APIS[0]
    answers["mail.internal"] = ["10.0.0.25"]
    refused = await _saved_channel(client, api, "email", {"smtp_host": "mail.internal"})
    unresolved = await _saved_channel(client, api, "email", {"smtp_host": "nope.internal"})
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        for channel_id in (refused, unresolved):
            resp = await client.post(f"{api}/{channel_id}/test")
            assert resp.json()["data"] == {"delivered": False, "message": UNDELIVERABLE, "channel_id": channel_id}


async def test_neither_builds_a_client_or_asks_dns_twice(answers, monkeypatch):
    """The two paths do the same work, so a Test's time doesn't tell them apart beyond DNS itself."""
    answers["redis"] = ["172.18.0.5"]
    lookups: list[str] = []
    real = destinations._lookup

    def counting(host: str) -> list[str]:
        lookups.append(host)
        return real(host)

    monkeypatch.setattr(destinations, "_lookup", counting)
    with _no_connection():
        one = await WebhookDispatcher().deliver(_channel("webhook", {"url": "http://redis/"}), "r", "S", "B")
        other = await WebhookDispatcher().deliver(_channel("webhook", {"url": "http://nope/"}), "r", "S", "B")
    assert (one.problem, other.problem) == ("refused_name", "unresolved_name")
    assert lookups == ["redis", "nope"]


async def test_a_literal_address_still_gets_the_plain_refusal(client):
    """It was typed: nothing about DNS can be learnt from the answer."""
    api = CHANNEL_APIS[0]
    channel_id = await _saved_channel(client, api, "webhook", {"url": "https://hooks.example.com/in"})
    await _store_as_is(api, channel_id, {"url": "http://10.0.0.1/in"})
    assert (await client.post(f"{api}/{channel_id}/test")).json()["data"]["message"] == NOT_ALLOWED


# -- What is refused for good isn't retried; a refused name costs what an unresolved one does -----


@pytest.fixture
def no_wait(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    return sleep


@pytest.mark.parametrize(("channel_type", "config"), [
    ("webhook", {"url": "http://10.0.0.1/in"}),
    ("slack", {"webhook_url": "http://169.254.169.254/in"}),
    ("email", {"smtp_host": "10.0.0.1"}),
    ("email", {}),
])
async def test_a_refused_address_or_no_mail_server_stops_at_once(no_wait, channel_type, config):
    channel = _channel(channel_type, config)
    dispatcher = notification_service._dispatchers[channel_type]
    with _no_connection(), patch.object(dispatcher, "deliver", wraps=dispatcher.deliver) as deliver:
        assert await dispatcher.dispatch_with_retry(channel, "r", "S", "B") is False
    assert deliver.await_count == 1
    no_wait.assert_not_awaited()


@pytest.mark.parametrize(("channel_type", "config_for"), [
    ("webhook", lambda name: {"url": f"http://{name}/in"}),
    ("slack", lambda name: {"webhook_url": f"http://{name}/in"}),
    ("email", lambda name: {"smtp_host": name}),
])
async def test_a_refused_name_and_an_unresolved_one_take_the_same_attempts_and_sleeps(
    answers, no_wait, channel_type, config_for,
):
    """Else a digest's time would list internal names: the send waits on the retries."""
    answers["redis"] = ["172.18.0.5"]
    dispatcher = notification_service._dispatchers[channel_type]
    taken = []
    for name in ("redis", "nope"):
        no_wait.reset_mock()
        with (
            _no_connection(),
            patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")),
            patch.object(dispatcher, "deliver", wraps=dispatcher.deliver) as deliver,
        ):
            assert await dispatcher.dispatch_with_retry(_channel(channel_type, config_for(name)), "a@b.c", "S", "B") is False
        taken.append((deliver.await_count, [call.args for call in no_wait.await_args_list]))
    assert taken[0] == taken[1] == (3, [(1,), (2,)])


@pytest.mark.parametrize(("channel_type", "config"), [
    ("webhook", {"url": "http://redis/in"}),
    ("slack", {"webhook_url": "http://redis/in"}),
    ("email", {"smtp_host": "redis"}),
])
async def test_each_attempt_at_a_refused_name_checks_it_again_and_connects_to_nothing(
    answers, no_wait, monkeypatch, channel_type, config,
):
    answers["redis"] = ["172.18.0.5"]
    looked_up: list[str] = []
    real = destinations._lookup

    def counting(host: str) -> list[str]:
        looked_up.append(host)
        return real(host)

    monkeypatch.setattr(destinations, "_lookup", counting)
    dispatcher = notification_service._dispatchers[channel_type]
    with _no_connection(), patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        outcome = await dispatcher.deliver_with_retry(_channel(channel_type, config), "a@b.c", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "refused_name")
    assert looked_up == ["redis"] * 3


async def test_a_digest_takes_as_long_for_a_refused_name_as_for_an_unresolved_one(client, answers, no_wait):
    answers["mail.internal"] = ["10.0.0.25"]
    waits = []
    for position, host in enumerate(("mail.internal", "nope.internal")):
        channel = _channel("email", {"smtp_host": host, "to": "a@example.com"}).model_copy(update={"id": f"c{position}-{id(no_wait)}"})
        await storage.save_channel(channel)
        no_wait.reset_mock()
        with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
            answer = await client.post("/api/digest/send", json={"recipients": ["a@example.com"]})
        assert answer.status_code == 200
        waits.append(no_wait.await_count)
        await storage.delete_channel(channel.id)
    assert waits == [2, 2]


async def test_a_name_that_doesnt_resolve_is_still_retried(answers, no_wait):
    """DNS can be down for a moment."""
    dispatcher = WebhookDispatcher()
    with _no_connection():
        assert await dispatcher.dispatch_with_retry(_channel("webhook", {"url": "http://nope/"}), "r", "S", "B") is False
    assert no_wait.await_count == 2


async def test_a_real_send_records_no_mail_server_and_doesnt_retry(client, no_wait):
    await storage.save_channel(_channel("email", {"address": "a@example.com"}).model_copy(update={"id": f"c-{id(no_wait)}"}))
    with patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        record = await notification_service.send("email", "ops@example.com", "S", "B")
    assert (record.status, record.error) == ("failed", NO_MAIL_SERVER)
    no_wait.assert_not_awaited()


async def test_a_real_send_records_a_refused_destination_and_doesnt_retry(client, no_wait):
    await storage.save_channel(_channel("webhook", {"url": "http://10.0.0.1/in"}).model_copy(update={"id": f"c-{id(no_wait)}"}))
    with _no_connection():
        record = await notification_service.send("webhook", "ops", "S", "B")
    assert (record.status, record.error) == ("failed", NOT_ALLOWED)
    no_wait.assert_not_awaited()


# -- The in-memory API's Test sends nothing, and says so ---------------------


@pytest.mark.parametrize(("channel_type", "config"), [
    ("webhook", {"url": "https://hooks.example.com/in"}),
    ("slack", {"webhook_url": "https://hooks.example.com/in"}),
    ("email", {"smtp_host": "mail.example.com"}),
])
async def test_the_other_apis_test_says_it_sent_nothing(client, channel_type, config):
    api = CHANNEL_APIS[1]
    channel_id = await _saved_channel(client, api, channel_type, config)
    with _no_connection(), patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        resp = await client.post(f"{api}/{channel_id}/test")
    data = resp.json()["data"]
    assert data["status"] == "not_sent"
    assert data["message"] == "This Test sends nothing: it only checks that the destination is allowed"
    assert "latency_ms" not in data
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["last_test_status"] == "not_sent"


@pytest.mark.parametrize(("channel_type", "config", "stored", "message"), [
    ("email", {"address": "a@example.com"}, None, NO_MAIL_SERVER),
    ("webhook", {"url": "http://redis/in"}, None, UNDELIVERABLE),
    ("webhook", {"url": "http://nope/in"}, None, UNDELIVERABLE),
    ("webhook", {"url": "https://hooks.example.com/in"}, {"url": "http://10.0.0.1/in"}, NOT_ALLOWED),
    ("webhook", {"url": "https://hooks.example.com/in"}, {}, "This channel has no webhook URL saved"),
    ("slack", {"webhook_url": "https://hooks.example.com/in"}, {"webhook_url": "http://127.0.0.1/in"}, NOT_ALLOWED),
    ("pagerduty", {"key": "abc"}, None, "AgentTel can't send to pagerduty channels"),
])
async def test_the_other_apis_test_refuses_what_the_real_path_refuses(client, answers, channel_type, config, stored, message):
    api = CHANNEL_APIS[1]
    answers["hooks.example.com"] = [PUBLIC]
    answers["redis"] = ["172.18.0.5"]
    channel_id = await _saved_channel(client, api, channel_type, config)
    if stored is not None:
        await _store_as_is(api, channel_id, stored)
    with _no_connection(), patch.object(email_module, "PinnedSMTP", side_effect=AssertionError("connected")):
        resp = await client.post(f"{api}/{channel_id}/test")
    data = resp.json()["data"]
    assert (data["status"], data["message"]) == ("failed", message)
    assert "latency_ms" not in data
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["last_test_status"] == "failed"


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


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.ConnectError])
async def test_the_next_checked_address_is_tried_after_a_connect_timeout_or_error(answers, error):
    """A network that silently drops IPv6 times out, and that isn't the channel's fault."""
    answers["dual.example.com"] = [PUBLIC_V6, PUBLIC]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == PUBLIC_V6:
            raise error("no answer")
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        assert (await client.post("https://dual.example.com/x", content=b"body")).status_code == 204
    assert seen == [PUBLIC_V6, PUBLIC]


async def test_every_address_failing_raises_the_last_error(answers):
    answers["dual.example.com"] = [PUBLIC_V6, PUBLIC]

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no answer")

    async with httpx.AsyncClient(transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.post("https://dual.example.com/x")


async def test_the_addresses_share_the_clients_connect_limit(answers, monkeypatch):
    """A name with many addresses that drop every packet can't hold a send for longer than the client allows."""
    answers["many.example.com"] = ["93.184.216.34", "93.184.216.35", "93.184.216.36", "93.184.216.37"]
    now = [1000.0]
    monkeypatch.setattr(destinations, "monotonic", lambda: now[0])
    given: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        given.append(request.extensions["timeout"]["connect"])
        now[0] += given[-1]  # each address takes all the time it is given
        raise httpx.ConnectTimeout("no answer")

    async with httpx.AsyncClient(timeout=10.0, transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        with pytest.raises(httpx.ConnectTimeout):
            await client.post("https://many.example.com/x")

    assert given == pytest.approx([2.5, 2.5, 2.5, 2.5])
    assert sum(given) <= 10.0 + 1e-6


async def test_a_quick_failure_leaves_its_time_to_the_next_address(answers, monkeypatch):
    answers["dual.example.com"] = [PUBLIC_V6, PUBLIC]
    now = [1000.0]
    monkeypatch.setattr(destinations, "monotonic", lambda: now[0])
    given: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        given.append(request.extensions["timeout"]["connect"])
        if request.url.host == PUBLIC_V6:
            now[0] += 0.5
            raise httpx.ConnectError("no route")
        return httpx.Response(204)

    async with httpx.AsyncClient(timeout=10.0, transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        await client.post("https://dual.example.com/x")

    assert given == pytest.approx([5.0, 9.5])


async def test_one_address_gets_the_clients_whole_limit(answers):
    answers["one.example.com"] = [PUBLIC]
    given: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        given.append(request.extensions["timeout"]["connect"])
        return httpx.Response(204)

    async with httpx.AsyncClient(timeout=10.0, transport=PinnedTransport(httpx.MockTransport(handler))) as client:
        await client.post("https://one.example.com/x")
    assert given == pytest.approx([10.0], abs=0.2)


async def test_the_mail_addresses_share_the_time_too(answers, monkeypatch, allow):
    answers["mail.example.com"] = [PUBLIC_V6, PUBLIC]
    now = [1000.0]
    monkeypatch.setattr(email_module, "monotonic", lambda: now[0])
    given: list[float] = []

    def refuse(address, timeout, source=None):
        given.append(timeout)
        now[0] += timeout
        raise TimeoutError

    monkeypatch.setattr(email_module.socket, "create_connection", refuse)
    outcome = await EmailDispatcher().deliver(_channel("email", {"smtp_host": "mail.example.com"}), "a@b.c", "S", "B")
    assert not outcome.delivered
    assert given == pytest.approx([5.0, 5.0])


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

    assert (outcome.delivered, outcome.problem) == (False, "refused_name")


async def test_the_connection_refuses_a_private_answer_by_itself(answers):
    answers["rebind.example.com"] = ["10.0.0.1"]
    seen: list[httpx.Request] = []
    async with httpx.AsyncClient(transport=PinnedTransport(_recording_transport(seen))) as client:
        with pytest.raises(DestinationRefusedError):
            await client.post("https://rebind.example.com/in")
    assert seen == []


async def test_a_slow_answer_from_dns_is_a_name_that_doesnt_resolve(monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.01)

    def slow(host: str) -> list[str]:
        threading.Event().wait(0.2)
        return ["10.0.0.1"]

    monkeypatch.setattr(destinations, "_lookup", slow)
    outcome = await WebhookDispatcher().deliver(_channel("webhook", {"url": "https://slow.example.com/in"}), "r", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")


async def test_a_name_that_doesnt_resolve_is_only_that(answers):
    outcome = await WebhookDispatcher().deliver(_channel("webhook", {"url": "https://gone.example.com/in"}), "r", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")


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
        self.envelope: list[str] = []  # MAIL FROM and RCPT TO, as sent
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
                if verb in ("MAIL", "RCPT"):
                    self.envelope.append(command)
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


@pytest.mark.parametrize("host", ["mail.stra\u00dfe.example", "mail.STRA\u1e9eE.example", "mail.\u03c2.example", "mail.a\u200db.example", "mail.a\u200cb.example"], ids=ascii)
@pytest.mark.parametrize("api", ["/api/notifications/channels", "/api/notification-channels"])
async def test_a_host_that_can_name_two_domains_asks_for_its_xn_form(client, api, host):
    """It isn't a private address: the refusal says what to type."""
    body = {"name": "n", "channel_type": "email", "config": {"smtp_host": host, "to": "a@example.com"}}

    answer = await client.post(api, json=body)

    assert answer.status_code == 422, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_config", "smtp_host")
    assert "xn--" in error["message"] and "smtp_host" in error["message"]
    assert "private" not in answer.text


async def test_the_same_host_in_its_xn_form_saves(client):
    answer = await client.post("/api/notifications/channels", json={"channel_type": "email", "config": {"smtp_host": "mail.xn--strae-oqa.example", "to": "a@example.com"}})
    assert answer.status_code in (200, 201), answer.text


async def test_an_edit_to_such_a_host_gets_the_same_sentence(client):
    saved = await client.post("/api/notifications/channels", json={"channel_type": "email", "config": {"smtp_host": "mail.example.com", "to": "a@example.com"}})
    channel_id = saved.json()["data"]["id"]

    answer = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {"smtp_host": "mail.stra\u00dfe.example"}})

    assert answer.status_code == 422, answer.text
    assert "xn--" in answer.json()["error"]["message"]


async def test_a_non_ascii_host_that_is_a_private_address_is_still_refused_as_one(client):
    answer = await client.post("/api/notifications/channels", json={"channel_type": "email", "config": {"smtp_host": "\u2460\u2461\u2466.\u24ea.\u24ea.\u2460", "to": "a@example.com"}})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "destination_not_allowed"
