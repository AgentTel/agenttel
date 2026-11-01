"""A mail server field is a host, a row saved before trimming still sends, and a lookup has a limit.

    smtp_host with anything but host characters ──▶ 422, never asking DNS
    a url or webhook_url saved with spaces ───────▶ trimmed at send too
    a name that hangs ────────────────────────────▶ 5 s, for email as for a webhook, and its
                                                    thread comes from a pool of its own
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import context, destinations
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.dispatchers import webhook as webhook_module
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
    assert (outcome.delivered, outcome.problem) == (False, "lookup_timeout")


async def test_the_servers_mail_server_has_the_limit_too(no_mail_settings, hanging_lookup, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(context, "PLATFORM_TENANT", isolated_test_tenant)
    monkeypatch.setattr(settings, "smtp_host", "slow.example.com")
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.2)
    channel = NotificationChannel(id="c1", channel_type="email", config={"to": "a@example.com"})
    started = time.monotonic()
    outcome = await EmailDispatcher().deliver(channel, "a@example.com", "S", "B")
    assert time.monotonic() - started < 3
    assert (outcome.delivered, outcome.problem) == (False, "lookup_timeout")


async def test_the_refusal_check_has_the_limit_too(no_mail_settings, hanging_lookup, monkeypatch):
    monkeypatch.setattr(destinations, "_LOOKUP_TIMEOUT_SECONDS", 0.2)
    channel = NotificationChannel(id="c1", channel_type="email", config={"smtp_host": "slow.example.com", "to": "a@example.com"})
    started = time.monotonic()
    outcome = await EmailDispatcher().refusal(channel)
    assert time.monotonic() - started < 3
    assert outcome is not None and outcome.problem == "lookup_timeout"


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


# --- a header value, and what the dispatchers log --------------------------------------


class _HeaderHook:
    """A webhook on loopback that records the headers it got."""

    def __init__(self) -> None:
        hook = self
        self.headers: list[dict[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server's naming
                self.rfile.read(int(self.headers["Content-Length"]))
                hook.headers.append({name.lower(): value for name, value in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/hook"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def header_hook(monkeypatch):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    one = _HeaderHook()
    yield one
    one.stop()
    destinations._parse_allowlist.cache_clear()


CONTROL_INSIDE = ["Bearer HDRSECRET\r\nX-Evil: 1", "Bearer HDRSECRET\nX-Evil: 1", "Bearer\x00HDRSECRET", "Bearer\x7fHDRSECRET", "Bearer\x85HDRSECRET"]


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("value", ["Bearer HDRSECRET\r\n", "\tBearer HDRSECRET ", "\nBearer HDRSECRET\n"], ids=repr)
async def test_what_a_paste_leaves_around_a_header_value_is_trimmed_on_save(client, header_hook, api, value):
    answer = await client.post(api, json={"name": "n", "channel_type": "webhook", "config": {"url": header_hook.url, "headers": {"Authorization": value}}})
    assert answer.status_code in (200, 201), answer.text
    channel_id = answer.json()["data"]["id"]
    if api == APIS[0]:
        stored = await storage.get_channel(channel_id)
        assert stored.config["headers"]["Authorization"] == "Bearer HDRSECRET"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("form", ["map", "pairs"])
@pytest.mark.parametrize("value", CONTROL_INSIDE, ids=repr)
async def test_a_control_character_inside_a_header_value_is_refused_on_save(client, header_hook, api, form, value):
    headers = {"Authorization": value} if form == "map" else [["Authorization", value]]
    answer = await client.post(api, json={"name": "n", "channel_type": "webhook", "config": {"url": header_hook.url, "headers": headers}})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_headers"
    assert "HDRSECRET" not in answer.text


@pytest.mark.parametrize("value", [*CONTROL_INSIDE, "Bearer HDRSECRETé"], ids=repr)
async def test_an_older_row_whose_header_cant_be_sent_says_to_type_a_new_one_and_sends_nothing(client, header_hook, caplog, value):
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type="webhook", config={"url": header_hook.url, "headers": {"Authorization": value}},
    ))
    with caplog.at_level(logging.DEBUG):
        answer = await client.post(f"/api/notifications/channels/{channel_id}/test")
    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == "A header value on this channel can't be sent: type a new one in plain ASCII and save"
    assert header_hook.headers == []
    assert "HDRSECRET" not in caplog.text


async def test_saving_the_form_as_shown_keeps_the_bad_value_and_typing_a_new_one_fixes_it(client, header_hook):
    """The sentence says to type a new value because the form's save restores what a mask stands for."""
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type="webhook", config={"url": header_hook.url, "headers": {"X-A": "é"}},
    ))
    api = f"/api/notifications/channels/{channel_id}"
    shown = (await client.get(api)).json()["data"]["config_display"]

    assert (await client.patch(api, json={"config": shown})).status_code == 200
    answer = await client.post(f"{api}/test")
    assert answer.json()["data"]["delivered"] is False
    assert "type a new one" in answer.json()["data"]["message"]

    typed = await client.patch(api, json={"config": {**shown, "headers": {"X-A": "plain"}}})
    assert typed.status_code == 200, typed.text
    answer = await client.post(f"{api}/test")
    assert answer.json()["data"]["delivered"] is True, answer.text
    assert header_hook.headers[0]["x-a"] == "plain"


async def test_an_older_row_with_a_line_break_around_a_header_value_still_sends(header_hook):
    channel = NotificationChannel(id="c1", channel_type="webhook", config={"url": header_hook.url, "headers": {"Authorization": "Bearer HDRSECRET\r\n"}})

    outcome = await WebhookDispatcher().deliver(channel, "r", "S", "B")

    assert outcome.delivered is True
    assert header_hook.headers[0]["authorization"] == "Bearer HDRSECRET"


async def test_bad_headers_arent_retried(header_hook, monkeypatch):
    from agenttel_server.platform.dispatchers import base as dispatchers_base

    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    channel = NotificationChannel(id="c1", channel_type="webhook", config={"url": header_hook.url, "headers": {"Authorization": "a\nb"}})

    outcome = await WebhookDispatcher().deliver_with_retry(channel, "r", "S", "B")

    assert outcome.problem == "bad_header_value"
    sleep.assert_not_awaited()


def _channel_for(kind: str) -> tuple[Any, NotificationChannel]:
    if kind == "webhook":
        return WebhookDispatcher(), NotificationChannel(id="c1", channel_type="webhook", config={"url": "http://127.0.0.1:9/hook"})
    return SlackDispatcher(), NotificationChannel(id="c1", channel_type="slack", config={"webhook_url": "http://127.0.0.1:9/hook"})


@pytest.mark.parametrize("kind", ["webhook", "slack"])
@pytest.mark.parametrize("error", [httpx.ConnectError("HDRSECRET"), httpx.LocalProtocolError("Illegal header value b'HDRSECRET'"), RuntimeError("HDRSECRET")], ids=lambda one: type(one).__name__)
async def test_a_dispatcher_logs_the_errors_type_never_its_text(monkeypatch, caplog, kind, error):
    """httpx's message for a bad header quotes the header, which can be the channel's secret."""
    module = webhook_module if kind == "webhook" else slack_module

    class Failing:
        def __init__(self, **_options: object) -> None:
            pass

        async def __aenter__(self):
            raise error

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    monkeypatch.setattr(module, "delivery_client", Failing)
    dispatcher, channel = _channel_for(kind)
    try:
        with caplog.at_level(logging.DEBUG):
            outcome = await dispatcher.deliver(channel, "r", "S", "B")
    finally:
        destinations._parse_allowlist.cache_clear()
    assert outcome.delivered is False
    assert "HDRSECRET" not in caplog.text
    assert type(error).__name__ in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


async def test_a_dispatcher_that_raises_is_logged_by_type_too(caplog, monkeypatch):
    from agenttel_server.platform.dispatchers import base as dispatchers_base

    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", AsyncMock())
    dispatcher = WebhookDispatcher()
    monkeypatch.setattr(dispatcher, "deliver", AsyncMock(side_effect=RuntimeError("HDRSECRET")))
    channel = NotificationChannel(id="c1", channel_type="webhook", config={"url": "https://example.com/x"})

    with caplog.at_level(logging.DEBUG):
        outcome = await dispatcher.deliver_with_retry(channel, "r", "S", "B")

    assert outcome.problem == "error"
    assert "HDRSECRET" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
