"""A channel's sender: the ordinary RFC 5322 forms work, and what isn't one address is refused.

    saved and sent ──▶ as formataddr writes it: a name quoted where it needs it, a non-ASCII one encoded
    on the envelope ─▶ the address alone
    a row that still can't be used ──▶ named in a warning at startup
"""

from __future__ import annotations

import logging
import uuid
from email import message_from_string
from email.header import decode_header, make_header
from email.utils import parseaddr

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.channel_secrets import clean_sender
from tests.test_mail_addresses import _body, _own_mail_server, _sender_of, own_mail_server  # noqa: F401 - a fixture

CORE = "/api/notifications/channels"
APIS = (CORE, "/api/notification-channels")

ORDINARY = [
    ('"Alerts Team" <alerts@example.com>', "Alerts Team <alerts@example.com>", "Alerts Team"),
    ('"AgentTel, Inc" <alerts@example.com>', '"AgentTel, Inc" <alerts@example.com>', "AgentTel, Inc"),
    ("José <alerts@example.com>", "=?utf-8?b?Sm9zw6k=?= <alerts@example.com>", "José"),
    ("Alerts (prod) <alerts@example.com>", '"Alerts (prod)" <alerts@example.com>', "Alerts (prod)"),
    ("<alerts@example.com>", "alerts@example.com", ""),
    ('"José, Inc" <alerts@example.com>', "=?utf-8?q?Jos=C3=A9=2C_Inc?= <alerts@example.com>", "José, Inc"),
    ("alerts@bücher.example", "alerts@xn--bcher-kva.example", ""),
    (r'"A \"B\" C" <alerts@example.com>', r'"A \"B\" C" <alerts@example.com>', 'A "B" C'),
]

NOT_ONE_ADDRESS = [
    "agenttel", "A <t@x.com", "A <t@x.com> B", "A, B <t@x.com>", "A <t@x.com>, C <d@x.com>", "A <B <t@x.com>>",
    "t@x.com, d@x.com", "t@x.com NOTIFY=NEVER", "Group: t@x.com;", '"unclosed <t@x.com>', "(unclosed <t@x.com>",
    "<@a,@b:t@x.com>", '"a b"@x.com', "A\r\nBcc: e@x.com <t@x.com>", '"A\r\nBcc: e@x.com" <t@x.com>', "A\u0000B <t@x.com>",
    "A B <t@x.com>", "A\tB <t@x.com>", "A <t@x.com\u0000>", "A <t@straße.de>", "A <>", "<>",
    "A\ud800 <t@x.com>", f"{'é' * 400} <t@x.com>",
]


@pytest.mark.parametrize(("sent", "saved", "_name"), ORDINARY, ids=repr)
def test_an_ordinary_sender_is_kept(sent, saved, _name):
    assert clean_sender(sent) == saved


@pytest.mark.parametrize("sent", NOT_ONE_ADDRESS, ids=repr)
def test_what_isnt_one_address_is_refused(sent):
    assert clean_sender(sent) is None


@pytest.mark.parametrize(("sent", "saved", "_name"), ORDINARY, ids=repr)
def test_what_is_saved_reads_the_same_again(sent, saved, _name):
    assert clean_sender(saved) == saved


def test_a_long_non_ascii_name_reads_the_same_when_it_is_sent():
    """A row is checked again at send time: an encoded name mustn't be held to a length only its typed form meets."""
    saved = clean_sender(f"{'é' * 200} <t@x.com>")
    assert saved is not None and saved.isascii()
    assert clean_sender(saved) == saved


@pytest.mark.parametrize("api", APIS)
@pytest.mark.parametrize(("sent", "saved", "_name"), ORDINARY, ids=repr)
async def test_a_new_save_takes_an_ordinary_sender(client, api, sent, saved, _name):
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": sent}))
    assert answer.status_code in (200, 201), answer.text
    assert answer.json()["data"]["config_display"]["from_address"] == saved


@pytest.mark.parametrize(("sent", "saved", "name"), ORDINARY, ids=repr)
async def test_an_older_row_with_an_ordinary_sender_still_sends(client, relay, own_mail_server, install_tenant, sent, saved, name):  # noqa: F811
    channel_id = str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=channel_id, channel_type="email", config=_own_mail_server(relay, sent)))

    answer = await client.post(f"{CORE}/{channel_id}/test")

    assert answer.json()["data"]["delivered"] is True, answer.text
    assert "alerts@" in _sender_of(relay)
    assert "<" in _sender_of(relay) and " <" not in _sender_of(relay).split(":", 1)[1]  # the envelope holds the address alone
    sent_as = message_from_string(relay.delivered[0].replace("\r\n", "\n"))["From"]
    assert sent_as.isascii()
    sent_name, sent_address = parseaddr(sent_as)
    assert (str(make_header(decode_header(sent_name))), sent_address) == (name, parseaddr(saved)[1])


async def test_a_row_that_still_cant_be_used_is_named_at_startup(isolated_test_tenant, caplog):
    bad, good = str(uuid.uuid4()), str(uuid.uuid4())
    await storage.save_channel(NotificationChannel(id=bad, channel_type="email", config={"to": "a@example.com", "from_address": "agenttel"}))
    await storage.save_channel(NotificationChannel(id=good, channel_type="email", config={"to": "a@example.com", "from_address": '"A, B" <a@example.com>'}))

    with caplog.at_level(logging.WARNING):
        await notifications_module.warn_about_unusable_senders()

    assert bad in caplog.text
    assert good not in caplog.text
    assert "agenttel\n" not in caplog.text


async def test_a_failure_reading_the_rows_doesnt_stop_startup(monkeypatch, caplog):
    def broken(*_args, **_kwargs):
        raise RuntimeError("the secret value")

    monkeypatch.setattr(storage.db, "execute", broken)
    await notifications_module.warn_about_unusable_senders()
    assert "the secret value" not in caplog.text
