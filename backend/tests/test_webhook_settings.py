"""A webhook's settings that can't be sent are refused when saved, with an answer that helps.

    non-ASCII in a header value ─────▶ 422 at save; an older row says so at send
    a secret that isn't text ────────▶ 422 at save; an older row says so at send, with no trace
    Content-Length and its kin ──────▶ 422 at save; dropped from an older row at send
    a tab inside a value ────────────▶ HTTP allows it: saved and sent

The webhook's server here is real, on loopback.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations

CORE = "/api/notifications/channels"
APIS = (CORE, "/api/notification-channels")
URL = "https://hooks.example.com/hook"


def _body(api: str, config: dict) -> dict:
    return {"channel_type": "webhook", "config": config, **({"name": "n"} if api == APIS[1] else {})}


@pytest.fixture
def receiver(monkeypatch):
    arrived: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server's naming
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            arrived.append({"headers": dict(self.headers.items()), "body": body})
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    server.arrived = arrived
    server.url = f"http://127.0.0.1:{server.server_address[1]}/hook"
    yield server
    server.shutdown()
    server.server_close()
    destinations._parse_allowlist.cache_clear()


async def _row(config: dict) -> str:
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="webhook", config=config))
    return channel_id


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("value", ["José", "a b", "Bearer …a1b2 and more"], ids=repr)
async def test_non_ascii_in_a_header_value_is_refused_on_save(client, api, value):
    answer = await client.post(api, json=_body(api, {"url": URL, "headers": {"X-Name": value}}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] in ("invalid_headers", "masked_secret")
    assert value not in answer.text


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("name", ["Content-Length", "content-length", "Content_Length", "Transfer-Encoding", "Connection"])
async def test_a_header_that_frames_the_request_is_refused_on_save(client, api, name):
    answer = await client.post(api, json=_body(api, {"url": URL, "headers": {name: "0"}}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_headers"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("secret", [123, True, ["a"], {"a": "b"}, 1.5], ids=repr)
async def test_a_secret_that_isnt_text_is_refused_on_save(client, api, secret):
    answer = await client.post(api, json=_body(api, {"url": URL, "secret": secret}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_config"
    assert answer.json()["error"]["field"] == "secret"


async def test_a_masked_header_sent_back_still_keeps_the_stored_value(client):
    saved = await client.post(CORE, json=_body(CORE, {"url": URL, "headers": {"Authorization": "Bearer stored-secret-value"}}))
    channel_id = saved.json()["data"]["id"]
    shown = saved.json()["data"]["config_display"]["headers"]["Authorization"]

    answer = await client.patch(f"{CORE}/{channel_id}", json={"config": {"headers": {"Authorization": shown}}})

    assert answer.status_code == 200, answer.text


async def test_an_older_rows_non_ascii_header_can_be_kept_while_something_else_changes(client):
    channel_id = await _row({"url": URL, "headers": {"X-Name": "José"}, "severity": "low"})
    answer = await client.patch(f"{CORE}/{channel_id}", json={"config": {"severity": "high"}})
    assert answer.status_code == 200, answer.text


async def test_a_tab_inside_a_value_is_saved_and_sent(client, receiver):
    saved = await client.post(CORE, json=_body(CORE, {"url": receiver.url, "headers": {"X-Tab": "a\tb"}}))
    assert saved.status_code == 200, saved.text

    answer = await client.post(f"{CORE}/{saved.json()['data']['id']}/test")

    assert answer.json()["data"]["delivered"] is True, answer.text
    assert receiver.arrived[0]["headers"]["X-Tab"] == "a\tb"


async def test_an_older_rows_framing_header_is_dropped_and_the_message_arrives(client, receiver):
    channel_id = await _row({"url": receiver.url, "headers": {"Content-Length": "0", "X-Kept": "yes"}})

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["delivered"] is True, answer.text
    assert json.loads(receiver.arrived[0]["body"])["event"] == "notification"
    assert receiver.arrived[0]["headers"]["X-Kept"] == "yes"


@pytest.mark.parametrize("secret", [123, True, ["a"]], ids=repr)
async def test_an_older_rows_secret_says_so_and_sends_nothing(client, receiver, caplog, secret):
    channel_id = await _row({"url": receiver.url, "secret": secret})

    with caplog.at_level(logging.WARNING):
        answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == "This channel's secret can't be used: type a new one and save"
    assert receiver.arrived == []
    assert "Traceback" not in caplog.text


async def test_saving_the_form_as_shown_keeps_the_bad_secret_and_typing_a_new_one_fixes_it(client, receiver):
    channel_id = await _row({"url": receiver.url, "secret": 12345})
    api = f"{CORE}/{channel_id}"
    shown = (await client.get(api)).json()["data"]["config_display"]

    assert (await client.patch(api, json={"config": shown})).status_code == 200
    answer = await client.post(f"{api}/test")
    assert answer.json()["data"]["delivered"] is False
    assert "type a new one" in answer.json()["data"]["message"]

    typed = await client.patch(api, json={"config": {**shown, "secret": "a-new-secret"}})
    assert typed.status_code == 200, typed.text
    assert (await client.post(f"{api}/test")).json()["data"]["delivered"] is True
