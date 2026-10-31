"""A channel's sender: the ordinary RFC 5322 forms work, and what isn't one address is refused.

    saved and sent ──▶ as formataddr writes it: a name quoted where it needs it, a non-ASCII one encoded
    on the envelope ─▶ the address alone
    a row that still can't be used ──▶ named in a warning at startup
"""

from __future__ import annotations

import encodings.idna
import json
import logging
import sys
import uuid
from email import message_from_string
from email.header import decode_header, make_header
from email.utils import parseaddr
from time import perf_counter
from unittest.mock import MagicMock

import pytest

from agenttel_server.api.digest import DigestSendBody
from agenttel_server.api.notifications import new_channel_config
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import channel_secrets, destinations
from agenttel_server.platform import notifications as notifications_module
from agenttel_server.platform.channel_secrets import (
    ChannelConfigError,
    clean_sender,
    dns_name,
    is_plain_address,
    names_another_domain,
    tidy_address,
)
from agenttel_server.platform.destinations import DestinationRefusedError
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
    # Strict parseaddr can't read these names as written: the name is quoted first.
    ("[Prod] Alerts <alerts@example.com>", '"[Prod] Alerts" <alerts@example.com>', "[Prod] Alerts"),
    ("Team [ops] <alerts@example.com>", '"Team [ops]" <alerts@example.com>', "Team [ops]"),
    ("Ops@Acme <alerts@example.com>", '"Ops@Acme" <alerts@example.com>', "Ops@Acme"),
    ("Alerts @ Prod <alerts@example.com>", '"Alerts @ Prod" <alerts@example.com>', "Alerts @ Prod"),
    ("[José] <alerts@example.com>", "=?utf-8?b?W0pvc8OpXQ==?= <alerts@example.com>", "[José]"),
    ('"A" [B] <alerts@example.com>', r'"\"A\" [B]" <alerts@example.com>', '"A" [B]'),
]

NOT_ONE_ADDRESS = [
    "agenttel", "A <t@x.com", "A <t@x.com> B", "A, B <t@x.com>", "A <t@x.com>, C <d@x.com>", "A <B <t@x.com>>",
    "t@x.com, d@x.com", "t@x.com NOTIFY=NEVER", "Group: t@x.com;", '"unclosed <t@x.com>', "(unclosed <t@x.com>",
    "<@a,@b:t@x.com>", '"a b"@x.com', "A\r\nBcc: e@x.com <t@x.com>", '"A\r\nBcc: e@x.com" <t@x.com>', "A\u0000B <t@x.com>",
    "A B <t@x.com>", "A\tB <t@x.com>", "A <t@x.com\u0000>", "A <t@straße.de>", "A <>", "<>",
    "A\ud800 <t@x.com>", f"{'é' * 400} <t@x.com>",
    "[Prod] <t@x.com> B", "[Prod], B <t@x.com>", "[Prod]: <t@x.com>", "[Prod] <t@x.com>, C <d@x.com>", "[Prod] <<t@x.com>>", "[Prod] <>",
    "(comment) [Prod] <t@x.com", '"[Prod] <t@x.com>',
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


def test_a_quoted_name_keeps_the_envelope_to_the_one_address():
    """What a name holds can't become a second address: only what follows the last < is one."""
    assert parseaddr(clean_sender('"a@evil.example" <<t@x.com>') or "")[1] == ""
    assert parseaddr(clean_sender("a@evil.example <t@x.com>"))[1] == "t@x.com"
    assert parseaddr(clean_sender(r'x\" <e@evil.example> "y <t@x.com>'))[1] == "t@x.com"


# Each is what the shape check saw most of. The value after the longest is well inside the 64 KB a config can hold.
SLOW_SHAPES = [
    "a" + " " * 60000 + "<",
    " " * 60000 + "<",
    "a" + " " * 60000 + "x",
    "a" + " \t" * 30000 + "<b",
    "a" + " " * 880 + "<",
    "(" * 30000 + ")" * 30000 + "a@example.com",
    '"' + "\\" * 30000 + '"',
]


@pytest.mark.parametrize("value", SLOW_SHAPES, ids=lambda value: f"{value[:6]!r}x{len(value)}")
def test_a_long_sender_is_refused_in_no_time(value):
    """It was checked with a regular expression that took 24 s at 3200 spaces, on the event loop."""
    started = perf_counter()
    assert clean_sender(value) is None
    assert perf_counter() - started < 0.5


@pytest.mark.parametrize("api", APIS)
async def test_a_long_sender_doesnt_hold_up_the_api(client, api):
    started = perf_counter()
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": "a" + " " * 60000 + "<"}))
    assert (answer.status_code, answer.json()["error"]["field"]) == (422, "from_address")
    assert perf_counter() - started < 2


# Each converts or normalizes to something much longer than it is, before anything says it is too long.
LONG_NAMES = ["\ufdfa" * 100000, "\u0301\u0323" * 50000, "é." * 50000]


@pytest.mark.parametrize("name", LONG_NAMES, ids=lambda name: repr(name[:2]))
def test_a_domain_too_long_for_dns_is_refused_in_no_time(name):
    """Not a regular expression, but the same wait on the event loop: IDNA took 2 s on 65536 characters."""
    started = perf_counter()
    assert not is_plain_address(tidy_address(f"a@{name}"))
    assert names_another_domain(f"a@{name}") is False
    assert names_another_domain(f"a@{name}ß") is False  # too long to matter which reason it gets
    with pytest.raises(UnicodeError):
        dns_name(name)
    assert perf_counter() - started < 0.5


def test_fifty_recipients_with_long_domains_are_refused_in_no_time():
    """A digest's body can hold 16 MB, and each recipient was converted before its length was looked at."""
    started = perf_counter()
    with pytest.raises(ValueError, match="plain email address"):
        DigestSendBody(recipients=["a@" + "\ufdfa" * 100000] * 50)
    assert perf_counter() - started < 0.5


# Inside the 253 characters DNS allows, and 18 times that once normalized: the worst case for a name that passes a length check on what was typed.
WORST_DOMAIN = "\ufdfa" * 250


@pytest.mark.parametrize("name", [WORST_DOMAIN, ".".join(["\ufdfa" * 62] * 4)], ids=["one label", "four labels"])
def test_a_name_too_long_once_normalized_is_refused_before_it_is_converted(monkeypatch, name):
    converted = MagicMock(side_effect=encodings.idna.ToASCII)
    monkeypatch.setattr(encodings.idna, "ToASCII", converted)

    with pytest.raises(UnicodeError):
        dns_name(name)
    assert not is_plain_address(tidy_address(f"a@{name}"))
    converted.assert_not_called()


def test_a_digests_fifty_worst_domains_cost_next_to_nothing():
    recipients = [f"{i}@{WORST_DOMAIN}" for i in range(50)]
    started = perf_counter()
    with pytest.raises(ValueError, match="plain email address"):
        DigestSendBody(recipients=recipients)
    assert perf_counter() - started < 0.1


def test_a_channels_worst_domains_cost_next_to_nothing():
    """Just under the 64 KB a config can hold, which counts them as what they are in UTF-8."""
    to = ",".join(f"{i}@{WORST_DOMAIN}" for i in range(84))
    assert len(json.dumps({"to": to}, ensure_ascii=False).encode()) < 65536
    started = perf_counter()
    with pytest.raises(ChannelConfigError):
        new_channel_config({"to": to}, "email")
    assert perf_counter() - started < 0.2


@pytest.mark.parametrize(("name", "converted"), [("\ufb01.example", "fi.example"), ("bücher.example", "xn--bcher-kva.example")], ids=repr)
def test_a_name_that_normalizes_a_little_still_converts(name, converted):
    assert dns_name(name) == converted


def test_a_long_host_is_refused_in_no_time():
    started = perf_counter()
    with pytest.raises(DestinationRefusedError):
        destinations._plain_host("\ufdfa" * 100000)
    assert perf_counter() - started < 0.5


def test_a_domain_at_dns_length_still_converts():
    domain = ".".join(["é" * 40] * 3)
    assert tidy_address(f"a@{domain}").isascii()


def test_the_longest_sender_kept_isnt_cut_short_and_one_over_is_refused():
    address = " <t@x.com>"
    longest = "a" * (900 - len(address)) + address
    assert clean_sender(longest) == longest
    assert clean_sender("a" + longest) is None


def test_outer_whitespace_doesnt_count_against_the_length():
    assert clean_sender(" " * 2000 + "t@x.com" + " " * 2000) == "t@x.com"


def test_parseaddr_giving_up_on_nesting_is_an_unusable_sender(monkeypatch):
    """Comments nested deep enough hit the recursion limit, which depends on how deep the caller already is."""

    def too_deep(_text):
        raise RecursionError

    monkeypatch.setattr(channel_secrets, "parseaddr", too_deep)
    assert clean_sender("A <t@x.com>") is None


def test_deeply_nested_comments_inside_the_length_are_refused_or_read_never_raised():
    value = "(" * 440 + ")" * 440 + "t@x.com"
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(150)  # as if the caller were already deep in a stack
    try:
        assert clean_sender(value) in (None, "t@x.com")
    finally:
        sys.setrecursionlimit(limit)


@pytest.mark.parametrize("api", APIS)
async def test_a_sender_of_nested_comments_is_a_422(client, api):
    answer = await client.post(api, json=_body(api, {"to": "a@example.com", "from_address": "(" * 1000 + ")" * 1000 + "a@example.com"}))
    assert (answer.status_code, answer.json()["error"]["field"]) == (422, "from_address")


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
