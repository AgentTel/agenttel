"""An email recipient is one plain address, wherever it comes from.

    the digest's body ──▶ 422
    a channel's to, address, recipients ──▶ split at commas and semicolons, then 422 on save
    an older row, at send ──▶ the same check: a bad one isn't sent to, with or without the rest
    more than 100 on a channel, counted after splitting ──▶ 422 on save; at send, nothing is sent

Nothing here depends on smtplib refusing a line break: the check is ours, for any Python.
"""

from __future__ import annotations

import json
import smtplib
import uuid
from itertools import islice, product
from string import ascii_lowercase, digits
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
# Tidied into a plain address before the check: what a paste leaves around one, and a Unicode domain.
TIDIED = ["a@example.com\n", "\na@example.com", "a@example.com\r", "a@éxample.com"]
REFUSED = [address for address in NOT_PLAIN if address not in TIDIED]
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


@pytest.mark.parametrize("address", [*REFUSED, "a@example.com, b@example.com", "a@example.com;b@example.com", "", " "], ids=lambda one: repr(one)[:40])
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
@pytest.mark.parametrize("address", REFUSED, ids=lambda one: repr(one)[:40])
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


def _addresses(count: int) -> list[str]:
    return [f"person{position}@example.com" for position in range(count)]


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("written", [",".join, ";".join, list], ids=["commas", "semicolons", "a list"])
async def test_a_channel_holds_at_most_100_addresses_counted_after_splitting(client, api, written):
    """One comma-separated string is one value to the size check, so it can't be what counts them."""
    refused = await client.post(api, json=_body(api, {"to": written(_addresses(101))}))

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert (error["code"], error["field"]) == ("invalid_config", "to")
    assert "at most 100 addresses" in error["message"]
    assert "person0" not in refused.text

    saved = await client.post(api, json=_body(api, {"to": written(_addresses(100))}))
    assert saved.status_code in (200, 201)


async def test_the_size_of_a_string_of_addresses_doesnt_get_it_past_the_limit(client):
    """The input that got through before: under 64 KB, one value, 10,900 addresses."""
    addresses = ",".join("".join(local) + "@b" for local in islice(product(ascii_lowercase + digits, repeat=3), 10_900))
    assert len(addresses) < channel_secrets.MAX_CONFIG_BYTES

    answer = await client.post(CORE, json=_body(CORE, {"to": addresses}))

    assert answer.status_code == 422
    assert answer.json()["error"]["field"] == "to"


@pytest.mark.parametrize("api", APIS)
async def test_an_edit_is_held_to_it_too(client, api):
    made = await client.post(api, json=_body(api, {"to": "team@example.com"}))
    answer = await client.patch(f"{api}/{made.json()['data']['id']}", json={"config": {"to": _addresses(101)}})

    assert answer.status_code == 422
    assert answer.json()["error"]["field"] == "to"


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


# --- what a paste leaves, and an international domain -----------------------------------


@pytest.mark.parametrize(("sent", "plain"), [
    ("a@x.com\n", "a@x.com"), ("a@x.com\t", "a@x.com"), (" a@x.com", "a@x.com"), (" a@x.com\r\n", "a@x.com"),
    ("a@bücher.example", "a@xn--bcher-kva.example"), ("a@xn--bcher-kva.example", "a@xn--bcher-kva.example"),
    ("first.last+tag@sub.example.co.uk", "first.last+tag@sub.example.co.uk"), ("a@example.photography", "a@example.photography"),
], ids=repr)
def test_an_address_is_tidied_before_the_check(sent, plain):
    assert channel_secrets.email_addresses(sent) == [plain]
    assert channel_secrets.is_plain_address(plain) is True


@pytest.mark.parametrize("sent", [
    "a@exa\tmple.com", "a@bücher.example\r\nBcc: e@x.com", "é@example.com", "a‮@example.com", "a@" + "ü" * 80 + ".example",
    "a@ü\nü.example", "a@bücher..example",
], ids=repr)
def test_what_stays_refused_after_it(sent):
    assert not all(channel_secrets.is_plain_address(one) for one in channel_secrets.email_addresses(sent))


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("key", RECIPIENT_KEYS)
async def test_a_channel_saves_the_tidied_form(client, api, key):
    answer = await client.post(api, json=_body(api, {key: "a@bücher.example\n"}))
    assert answer.status_code in (200, 201), answer.text
    assert answer.json()["data"]["config_display"][key] == "a@xn--bcher-kva.example"


@pytest.mark.parametrize("sent", ["a@x.com\n", "a@x.com\t", " a@x.com", "a@bücher.example"], ids=repr)
async def test_the_digest_takes_the_tidied_form(client, monkeypatch, sent):
    send = AsyncMock(return_value=NotificationRecord(
        id=str(uuid.uuid4()), channel_type="email", recipient="r", subject="S", body="B", status="sent",
    ))
    monkeypatch.setattr(core_service, "send", send)
    answer = await client.post("/api/digest/send", json={"recipients": [sent]})
    assert answer.status_code == 200, answer.text
    assert send.await_args.kwargs["recipient"] == channel_secrets.email_addresses(sent)[0]


@pytest.mark.parametrize("row", ["a@x.com\n", " a@x.com\t"], ids=repr)
async def test_an_older_row_with_a_paste_left_in_it_still_sends(relay, row):
    channel = NotificationChannel(id="c1", channel_type="email", config={"to": row})
    outcome = await EmailDispatcher().deliver(channel, "ops-team", "S", "B")
    assert outcome.delivered is True
    assert _rcpts(relay) == _addressed("a@x.com")


# --- the sender ----------------------------------------------------------------------------


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("sender", ["alerts@example.com", "Alerts <alerts@example.com>", "AgentTel Alerts <alerts@example.com>", "  alerts@example.com\n"], ids=repr)
async def test_a_sender_can_be_an_address_or_a_simple_name_and_address(client, api, sender):
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": sender}))
    assert answer.status_code in (200, 201), answer.text
    assert answer.json()["data"]["config_display"]["from_address"] == sender.strip()


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("sender", [
    5, True, ["x@y.com"], {"a": "b"}, "not an address", "t@x.com\r\nBcc: e@x.com", "t@x.com\nX: y", "A\r\nBcc: e@x.com <t@x.com>",
    "A <t@x.com", "A <t@x.com> B", "A, B <t@x.com>", "A <t@x.com>, C <d@x.com>", "A <B <t@x.com>>",
    "t@x.com NOTIFY=NEVER", "A <t@x.com\u0000>", "A" * 1000 + " <t@x.com>",
], ids=lambda one: repr(one)[:30])
async def test_a_sender_that_cant_be_used_is_refused_on_save(client, api, sender):
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": sender}))
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_config"
    assert answer.json()["error"]["field"] == "from_address"
    assert "e@x.com" not in answer.text


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize("blank", ["", "   ", None], ids=repr)
async def test_a_blank_sender_on_save_is_the_default_sender(client, api, blank):
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": blank}))
    assert answer.status_code in (200, 201), answer.text
    assert "from_address" not in answer.json()["data"]["config_display"]


def _sender_of(relay) -> str:
    return next(line for line in relay.envelope if line.upper().startswith("MAIL"))


def _own_mail_server(relay, sender: object) -> dict:
    return {"to": "a@example.com", "smtp_host": "own.test", "smtp_port": relay.port, "use_tls": False, "from_address": sender}


@pytest.fixture
def own_mail_server(monkeypatch, answers):
    from agenttel_server.config import settings
    from agenttel_server.platform import destinations

    answers["own.test"] = ["127.0.0.1"]
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "own.test")
    destinations._parse_allowlist.cache_clear()
    yield
    destinations._parse_allowlist.cache_clear()


@pytest.mark.parametrize("blank", ["", "   ", None], ids=repr)
async def test_an_older_row_with_a_blank_sender_gets_the_default(relay, own_mail_server, blank):
    outcome = await EmailDispatcher().deliver(
        NotificationChannel(id="c1", channel_type="email", config=_own_mail_server(relay, blank)), "ops-team", "S", "B",
    )
    assert outcome.delivered is True
    assert "agenttel@localhost" in _sender_of(relay)


async def test_an_older_row_with_a_name_and_address_sends_from_the_address(relay, own_mail_server):
    outcome = await EmailDispatcher().deliver(
        NotificationChannel(id="c1", channel_type="email", config=_own_mail_server(relay, "Alerts <alerts@example.com>")), "ops-team", "S", "B",
    )
    assert outcome.delivered is True
    assert "<alerts@example.com>" in _sender_of(relay)
    assert "From: Alerts <alerts@example.com>" in relay.delivered[0]


@pytest.mark.parametrize("sender", [5, ["x@y.com"], "t@x.com\r\nBcc: e@x.com", "not an address"], ids=repr)
async def test_an_older_row_with_a_bad_sender_says_so_and_sends_nothing(client, relay, own_mail_server, sender):
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="email", config=_own_mail_server(relay, sender)))
    answer = await client.post(f"{CORE}/{channel_id}/test")
    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == "This channel's sender can't be used: save it again"
    assert relay.envelope == []


async def test_a_bad_sender_isnt_retried(relay, own_mail_server, monkeypatch):
    from agenttel_server.platform.dispatchers import base as dispatchers_base

    sleep = AsyncMock()
    monkeypatch.setattr(dispatchers_base.asyncio, "sleep", sleep)
    channel = NotificationChannel(id="c1", channel_type="email", config=_own_mail_server(relay, 5))

    outcome = await EmailDispatcher().deliver_with_retry(channel, "ops-team", "S", "B")

    assert outcome.problem == "bad_sender"
    sleep.assert_not_awaited()


async def test_the_operators_sender_isnt_held_to_the_channels_rule(relay, monkeypatch):
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "smtp_from", "Zoë's Alerts <alerts@example.com>")
    outcome = await EmailDispatcher().deliver(NotificationChannel(id="c1", channel_type="email", config={"to": "a@example.com"}), "ops-team", "S", "B")
    assert outcome.delivered is True
    assert "<alerts@example.com>" in _sender_of(relay)


# --- an older row where only some of it can be used ---------------------------------------


OLDER_ROWS = [
    ({"to": "a@x.com,Team <b@x.com>"}, ["a@x.com"]),
    ({"to": "a@x.com, b@x.com, Team <c@x.com>"}, ["a@x.com", "b@x.com"]),
    ({"recipients": ["a@x.com", "Team <b@x.com>"]}, ["a@x.com"]),
]


@pytest.mark.parametrize(("config", "used"), OLDER_ROWS, ids=lambda one: repr(one)[:40])
async def test_an_agents_send_says_what_was_left_out_on_the_record(relay, config, used):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config=config))

    record = await notification_service.send("email", "ops-team", "S", "B")

    assert record.status == "sent"
    assert _rcpts(relay) == _addressed(*used)
    assert record.note == "1 address on this channel isn't one plain address and was left out"
    assert "Team" not in record.note
    saved = await storage.list_notifications(limit=50)
    assert next(one for one in saved if one.id == record.id).note == record.note


async def test_a_record_with_nothing_left_out_has_no_note(relay):
    await storage.save_channel(NotificationChannel(id=str(uuid.uuid4()), channel_type="email", config={"to": "a@x.com"}))
    record = await notification_service.send("email", "ops-team", "S", "B")
    assert record.status == "sent"
    assert record.note is None


async def test_a_test_names_only_the_addresses_it_used(client, relay):
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="email", config={"to": "a@x.com,Team <b@x.com>"}))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["delivered"] is True
    assert answer.json()["data"]["message"] == "Delivered to a@x.com (1 address left out)"
    assert _rcpts(relay) == _addressed("a@x.com")


async def test_a_test_to_a_row_with_two_good_addresses_names_both(client, relay):
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="email", config={"to": "a@x.com, b@x.com"}))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["message"] == "Delivered to a@x.com, b@x.com"
