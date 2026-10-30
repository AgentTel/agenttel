"""A mail server field is a host, a row saved before trimming still sends, and a lookup has a limit.

    smtp_host with anything but host characters ──▶ 422, never asking DNS
    a url or webhook_url saved with spaces ───────▶ trimmed at send too
    a name that hangs ────────────────────────────▶ 5 s, for email as for a webhook, and its
                                                    thread comes from a pool of its own
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import context, destinations
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher

APIS = ("/api/notifications/channels", "/api/notification-channels")
SMTP_HOST_MESSAGE = "smtp_host must be a host name; put the port in smtp_port"


def _body(api: str, config: dict) -> dict:
    return {"channel_type": "email", "config": config, **({"name": "n"} if api == APIS[1] else {})}


@pytest.fixture
def no_dns(monkeypatch):
    def lookup(host: str) -> list[str]:
        raise AssertionError(f"a save asked DNS about {host}")

    monkeypatch.setattr(destinations, "_lookup", lookup)


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("host", [
    "a b.example.com", "a\nb.example.com", "a\r\nb", "a\tb.example.com", "http://mail.example.com", "mail.example.com:2525",
    "mail.example.com/x", "user@mail.example.com", "mail.example.com#", "mail.example.com%00", "mail.example.com?x", "a\\b.example.com",
], ids=repr)
async def test_anything_but_host_characters_is_refused(client, no_dns, api, host):
    answer = await client.post(api, json=_body(api, {"smtp_host": host, "to": "a@example.com"}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_config"
    assert answer.json()["error"]["message"] == SMTP_HOST_MESSAGE
    assert answer.json()["error"]["field"] == "smtp_host"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("host", [
    "mail.example.com", "MAIL.Example.COM.", "mail_1.example.com", "mail-1.example.com", "xn--bcher-kva.example.com", "bücher.example.com",
    "2001:4860:4860::8888", "[2001:4860:4860::8888]", "8.8.8.8", " mail.example.com\n",
], ids=repr)
async def test_a_host_is_saved(client, no_dns, api, host):
    answer = await client.post(api, json=_body(api, {"smtp_host": host, "to": "a@example.com"}))
    assert answer.status_code in (200, 201), answer.text


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]", "2130706433", "0x7f.1"])
async def test_a_private_address_is_still_refused_as_one(client, no_dns, api, host):
    answer = await client.post(api, json=_body(api, {"smtp_host": host, "to": "a@example.com"}))
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "destination_not_allowed"


# --- saved before trimming ------------------------------------------------------------


class _Hook(BaseHTTPRequestHandler):
    paths: list[str] = []

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("content-length", 0)))
        _Hook.paths.append(self.path)
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def hook(monkeypatch):
    _Hook.paths = []
    server = HTTPServer(("127.0.0.1", 0), _Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    yield f"http://127.0.0.1:{server.server_address[1]}/hook"
    server.shutdown()
    destinations._parse_allowlist.cache_clear()


@pytest.mark.parametrize(("dispatcher", "channel_type", "key"), [
    (WebhookDispatcher, "webhook", "url"),
    (SlackDispatcher, "slack", "webhook_url"),
    (SlackDispatcher, "slack", "url"),
])
@pytest.mark.parametrize("pad", [("  ", ""), ("", "\n"), (" \t", " \r\n")], ids=repr)
async def test_a_url_saved_with_spaces_sends(hook, dispatcher, channel_type, key, pad):
    channel = NotificationChannel(id="c1", channel_type=channel_type, config={key: f"{pad[0]}{hook}{pad[1]}"})
    outcome = await dispatcher().deliver(channel, "ops-team", "S", "B")
    assert outcome.delivered is True, outcome
    assert _Hook.paths == ["/hook"]


@pytest.mark.parametrize(("channel_type", "key"), [("webhook", "url"), ("slack", "webhook_url")])
async def test_a_test_of_such_a_row_answers_with_its_host(client, hook, channel_type, key):
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type=channel_type, config={key: f"  {hook}  "})
    await storage.save_channel(channel)
    answer = await client.post(f"{APIS[0]}/{channel.id}/test")
    assert answer.json()["data"] == {"delivered": True, "message": "Delivered to 127.0.0.1", "channel_id": channel.id}


async def test_only_spaces_is_no_url(hook):
    channel = NotificationChannel(id="c1", channel_type="webhook", config={"url": "   "})
    outcome = await WebhookDispatcher().deliver(channel, "ops-team", "S", "B")
    assert (outcome.delivered, outcome.problem) == (False, "no_target")


def test_the_url_check_reads_a_trimmed_url():
    assert destinations._url_host(" https://hooks.example.com/abc\n") == "hooks.example.com"


# --- the lookup limit -------------------------------------------------------------------


@pytest.fixture
def hanging_lookup(monkeypatch):
    release = threading.Event()

    def lookup(host: str) -> list[str]:
        release.wait(20)
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(destinations, "_lookup", lookup)
    yield release
    release.set()


async def test_emails_lookup_has_the_same_limit_as_a_webhooks(no_mail_settings, hanging_lookup, monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.2)
    channel = NotificationChannel(id="c1", channel_type="email", config={"smtp_host": "slow.example.com", "to": "a@example.com"})
    started = time.monotonic()
    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")
    assert time.monotonic() - started < 3
    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")


async def test_the_servers_mail_server_has_the_limit_too(no_mail_settings, hanging_lookup, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(context, "PLATFORM_TENANT", isolated_test_tenant)
    monkeypatch.setattr(settings, "smtp_host", "slow.example.com")
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.2)
    channel = NotificationChannel(id="c1", channel_type="email", config={"to": "a@example.com"})
    started = time.monotonic()
    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")
    assert time.monotonic() - started < 3
    assert (outcome.delivered, outcome.problem) == (False, "unresolved_name")


async def test_the_refusal_check_has_the_limit_too(no_mail_settings, hanging_lookup, monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.2)
    channel = NotificationChannel(id="c1", channel_type="email", config={"smtp_host": "slow.example.com", "to": "a@example.com"})
    started = time.monotonic()
    outcome = await EmailDispatcher().refusal(channel)
    assert time.monotonic() - started < 3
    assert outcome is not None and outcome.problem == "unresolved_name"


async def test_names_that_hang_dont_use_up_the_threads_the_rest_of_the_app_runs_on(hanging_lookup, monkeypatch):
    """The default executor runs every to_thread in the app. Its pool is at most 32 threads."""
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 15.0)
    checks = [asyncio.create_task(destinations.check_host(f"slow{i}.example.com")) for i in range(64)]
    await asyncio.sleep(0.05)
    try:
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 2) == "free"
    finally:
        hanging_lookup.set()
        await asyncio.gather(*checks, return_exceptions=True)
