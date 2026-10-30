"""An email recipient is one plain address, wherever it comes from.

    the digest's body ──▶ 422
    a channel's to, address, recipients ──▶ split at commas and semicolons, then 422 on save
    an older row, at send ──▶ the same check: a bad one isn't sent to, with or without the rest

Nothing here depends on smtplib refusing a line break: the check is ours, for any Python.
"""

from __future__ import annotations

import json
import smtplib
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.core.notifications import notification_service as core_service
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform import channel_secrets
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.notifications import notification_service
from tests.test_server_mail import _addressed, _rcpts

APIS = ("/api/notifications/channels", "/api/notification-channels")
CORE = APIS[0]
RECIPIENT_KEYS = ("to", "address", "recipients")

NOT_PLAIN = [
    "a@example.com\r\nBcc: evil@example.com", "a@example.com\nSubject: pwn", "a@example.com\r\n.\r\nMAIL FROM:<x@x>",
    "a@example.com\n", "\na@example.com", "a@example.com\r", "a@exa\tmple.com",
    "<a@example.com>", "<a@example.com> NOTIFY=NEVER", "a@example.com NOTIFY=NEVER", "a@example.com SIZE=1",
    "a@example.com>\r\nRCPT TO:<evil@example.com", "A <a@example.com>", "A B@example.com",
    "@", "a@", "@example.com", "a@b@example.com", "ops-team", "a\u0000@example.com", "\u0000@x", "a@example.com\u0000",
    "é@example.com", "a@éxample.com", "ａ@example.com", "a＠example.com", "a‮@example.com", "a\x7f@example.com",
    "a" * 300 + "@example.com",
]
PLAIN = ["a@example.com", "first.last+tag@sub.example.co.uk", "ops_team-1@example.com", "a@localhost", "A@EXAMPLE.COM"]


@pytest.fixture(autouse=True)
def _this_tests_tenant_is_the_installs(install_tenant):
    pass


def _body(api: str, config: dict) -> dict:
    return {"channel_type": "email", "config": config, **({"name": "n"} if api == APIS[1] else {})}


@pytest.mark.parametrize("address", NOT_PLAIN, ids=lambda one: repr(one)[:40])
def test_what_isnt_plain(address):
    assert channel_secrets.is_plain_address(address) is False


@pytest.mark.parametrize("address", PLAIN)
def test_what_is_plain(address):
    assert channel_secrets.is_plain_address(address) is True


@pytest.mark.parametrize("value", [None, 5, True, ["a@example.com"], {"a": "b"}])
def test_only_text_is_an_address(value):
    assert channel_secrets.is_plain_address(value) is False


# --- the digest ------------------------------------------------------------------


@pytest.mark.parametrize("address", [*NOT_PLAIN, "a@example.com, b@example.com", "a@example.com;b@example.com", "", " "], ids=lambda one: repr(one)[:40])
async def test_the_digest_refuses_it_and_sends_to_no_one(client, monkeypatch, address):
    send = AsyncMock()
    monkeypatch.setattr(core_service, "send", send)
    answer = await client.post("/api/digest/send", json={"recipients": ["good@example.com", address]})
    assert answer.status_code == 422
    send.assert_not_awaited()
    assert answer.json()["detail"][0]["msg"] == "Value error, each recipient must be one plain email address, like team@example.com"


async def test_half_a_surrogate_pair_in_the_digest_is_a_422(isolated_test_tenant):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=True), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant, "content-type": "application/json"},
    ) as client:
        answer = await client.post("/api/digest/send", content=rb'{"recipients": ["\ud800@example.com"]}')
    assert answer.status_code == 422


async def test_a_digest_address_with_spaces_around_it_is_sent_without_them(client, monkeypatch):
    send = AsyncMock(return_value=NotificationRecord(
        id=str(uuid.uuid4()), channel_type="email", recipient="a@example.com", subject="S", body="B", status="sent",
    ))
    monkeypatch.setattr(core_service, "send", send)
    answer = await client.post("/api/digest/send", json={"recipients": [" a@example.com "]})
    assert answer.status_code == 200
    assert send.await_args.kwargs["recipient"] == "a@example.com"


# --- saving a channel --------------------------------------------------------------


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("key", RECIPIENT_KEYS)
@pytest.mark.parametrize("address", NOT_PLAIN, ids=lambda one: repr(one)[:40])
async def test_a_channel_cant_save_it(client, api, key, address):
    answer = await client.post(api, json=_body(api, {key: address}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_config"
    assert answer.json()["error"]["field"] == key
    assert answer.json()["error"]["message"] == f"{key} must be one plain email address or a list of them, like team@example.com"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("value", [5, True, {"a": "b"}, ["a@example.com", None], ["a@example.com", 5], [[]], [{"a": 1}]], ids=repr)
async def test_a_channel_cant_save_what_isnt_text(client, api, value):
    answer = await client.post(api, json=_body(api, {"to": value}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_config"


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize(("sent", "saved"), [
    ("team@example.com, lead@example.com", ["team@example.com", "lead@example.com"]),
    ("team@example.com,lead@example.com", ["team@example.com", "lead@example.com"]),
    ("team@example.com;lead@example.com", ["team@example.com", "lead@example.com"]),
    ("team@example.com ; lead@example.com ,", ["team@example.com", "lead@example.com"]),
    (["team@example.com, lead@example.com", "c@example.com"], ["team@example.com", "lead@example.com", "c@example.com"]),
    ([" team@example.com", ""], ["team@example.com"]),
    (" team@example.com ", "team@example.com"),
    ("team@example.com,", "team@example.com"),
    ("team@example.com", "team@example.com"),
])
async def test_addresses_are_split_on_save(client, api, sent, saved):
    answer = await client.post(api, json=_body(api, {"address": sent}))
    assert answer.status_code in (200, 201), answer.text
    assert answer.json()["data"]["config_display"]["address"] == saved


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("value", ["", None, []], ids=repr)
async def test_no_address_can_still_be_saved(client, api, value):
    assert (await client.post(api, json=_body(api, {"to": value}))).status_code in (200, 201)


@pytest.mark.parametrize("api", APIS)
async def test_an_edit_splits_and_checks_too(client, api):
    created = await client.post(api, json=_body(api, {"to": "a@example.com"}))
    channel_id = created.json()["data"]["id"]
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {"to": "a@example.com, b@example.com"}})
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"]["config_display"]["to"] == ["a@example.com", "b@example.com"]
    refused = await client.patch(f"{api}/{channel_id}", json={"config": {"to": "a@example.com\r\nBcc: evil@example.com"}})
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid_config"


async def test_other_channel_types_keep_their_fields_as_they_are(client):
    answer = await client.post(CORE, json={"channel_type": "slack", "config": {"to": "not an address, at all"}})
    assert answer.status_code == 200, answer.text


async def test_the_form_field_with_two_addresses_reaches_both(client, relay):
    saved = await client.post(CORE, json={"channel_type": "email", "config": {"address": "team@example.com, lead@example.com"}})
    record = await notification_service.send("email", "ops-team", "S", "B")
    assert saved.status_code == 200
    assert record.status == "sent"
    assert _rcpts(relay) == _addressed("team@example.com", "lead@example.com")


# --- an older row, at send ----------------------------------------------------------


async def _old_row(config: dict) -> NotificationChannel:
    channel = NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config=config)
    await storage.save_channel(channel)
    return channel


@pytest.mark.parametrize("line_break", ["\r\n", "\n", "\r"], ids=repr)
@pytest.mark.parametrize("named_by", ["caller", "channel"])
async def test_a_line_break_never_reaches_smtplib(relay, line_break, named_by):
    """On any Python: smtplib's own refusal of a line break isn't what stops it."""
    evil = f"a@example.com{line_break}RCPT TO:<evil@example.com>"
    channel = NotificationChannel(id="c1", channel_type="email", config={"to": evil if named_by == "channel" else "x@example.com"})
    with patch.object(smtplib.SMTP, "sendmail") as sendmail:
        outcome = await EmailDispatcher().deliver(channel, evil if named_by == "caller" else "ops-team", "S", "B")
    sendmail.assert_not_called()
    assert (outcome.delivered, outcome.problem) == (False, "bad_address")
    assert relay.envelope == []


async def test_an_old_row_with_one_string_of_two_addresses_reaches_both(relay):
    await _old_row({"to": "a@example.com, b@example.com"})
    record = await notification_service.send("email", "ops-team", "S", "B")
    assert record.status == "sent"
    assert _rcpts(relay) == _addressed("a@example.com", "b@example.com")


async def test_an_old_row_with_one_bad_address_sends_to_the_rest(relay, caplog):
    await _old_row({"recipients": ["a@example.com", "b@example.com\r\nBcc: evil@example.com", 5]})
    record = await notification_service.send("email", "ops-team", "S", "B")
    assert record.status == "sent"
    assert _rcpts(relay) == _addressed("a@example.com")
    assert "evil@example.com" not in caplog.text


async def test_a_test_of_an_old_row_with_no_usable_address_says_so(client, relay):
    channel = await _old_row({"to": "no-at-sign"})
    answer = await client.post(f"{CORE}/{channel.id}/test")
    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == "This channel's address can't be used: save it again"
    assert relay.envelope == []


async def test_a_bad_address_isnt_retried(relay, monkeypatch):
    from agenttel_server.platform.dispatchers import base as dispatchers_base

    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    await _old_row({"to": "no-at-sign"})
    record = await notification_service.send("email", "ops-team", "S", "B")
    assert record.status == "failed"
    sleep.assert_not_awaited()


async def test_the_address_in_a_refusal_is_never_repeated(client):
    answer = await client.post(CORE, content=json.dumps({"channel_type": "email", "config": {"to": "SECRETMARK@example.com NOTIFY=NEVER"}}), headers={"content-type": "application/json"})
    assert answer.status_code == 422
    assert "SECRETMARK" not in answer.text
