"""Secrets in notification channel config: shown masked, kept only where they were saved.

Deny by default. A channel's config is shown in clear only where it is known to
hold no secret: a few top-level keys (``CLEAR_KEYS``: the Slack channel, email
recipients, the SMTP host, ...) and the values of a few headers
(``SAFE_HEADERS``). Every other value, at any depth and of any type, is masked:
URLs as the registrable part of their host plus the last 4 characters
(``example.com/…a1b2``; a few well-known shared hosts such as
``hooks.slack.com`` whole; ``…`` when the host isn't a plain IP address,
``localhost`` or a DNS name ending in a TLD-shaped label), other text as its
last 4 (``…a1b2``) or just ``…``. Too little text to give 4 characters away
shows none: a URL whose path, query and fragment are under 12 characters has no
tail, anything else with a scheme (``smtp://``, ``amqp://``, ``token:abc``) is just ``…``, and so
is any value under a password-like key (``password``, ``secret``, ``pin``, ...).
A mask never holds whitespace, so a form that trims text sends it back as shown.
An object key is saved and shown only as a plain field name (``is_field_name``);
one saved before that rule is shown masked. A header name is saved and shown
only as an RFC 7230 token (``is_header_name``), and named in a 422 by its
position otherwise.

Headers are kept in one form. A top-level key whose name ends with ``headers``
is saved, shown, edited and sent as a map ``{header_name: text}``; a list of
``[name, value]`` pairs or of ``{name, value}`` entries is turned into that map.
A header that picks where the request lands (``Host``, ``X-Forwarded-Host`` or
``X_Forwarded_Host``, ``:authority``, ...) can't be saved, and the webhook drops
any saved before.

A config holds at most 64 KB, 1000 values and 16 levels.

A Slack channel sends to ``webhook_url``. A ``url`` without one (what Settings
saves) is read and saved as ``webhook_url``; a config with both is refused, and
one saved before that rule sends to ``webhook_url`` and ignores ``url``.

A PagerDuty channel saves a ``routing_key`` of 32 letters and digits (PagerDuty's
integration key) and a ``region`` of ``us`` or ``eu``, or none (``us``). The key is
where its alerts land and the region the host it goes to, so changing the region
asks for the key again.

An edit (``apply_config_edit``) can send a mask back exactly as it was shown,
at the same place, to keep the stored secret: the form never had the real
value. A mask is never restored anywhere else, never where the edit would show
it, and never saved as a value: a copied, out-of-date or added-to mask is
refused. When the place the channel's dispatcher sends to changes, or an email
channel turns TLS or its certificate check off, every stored secret has to be
typed again so it can't be sent somewhere new, in clear or to whoever answers.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import re
import unicodedata
from collections.abc import Collection, Iterator
from email.utils import formataddr, parseaddr
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

MASK = "…"

# Top-level keys whose values hold no secret, from the dispatchers and the
# channel forms. Shown in clear when the value is text, a number, a flag or a
# list of those, unless it is a URL (a URL can carry a credential).
# ``username`` is in clear only for Slack (the bot's name) or when it is an
# email address: for email it is the SMTP login, which some providers make the
# API token.
CLEAR_KEYS = frozenset({
    # Slack
    "channel", "channel_name", "username", "icon_emoji",
    # email
    "address", "recipients", "to", "cc", "from", "from_address",
    "smtp_host", "smtp_port", "use_tls", "verify_ssl",
    # webhook and PagerDuty
    "method", "timeout", "severity", "service_name", "name", "format", "region",
})

# The only headers whose values are shown. Every other header value is a
# secret: a receiver can take its credential in any header it likes.
SAFE_HEADERS = frozenset({"content-type", "accept", "user-agent"})

# Where each channel type's dispatcher sends: the only keys whose change sends
# the stored secrets somewhere new.
DISPATCHER_DESTINATIONS: dict[str, frozenset[str]] = {
    "webhook": frozenset({"url"}),
    "slack": frozenset({"webhook_url"}),
    "email": frozenset({"smtp_host", "smtp_port"}),
    # The key is the service its alerts open on, and the region the host the key is sent to.
    "pagerduty": frozenset({"routing_key", "region"}),
}
# Where a dispatcher sends when the key is missing, null or empty: email goes to localhost:587, PagerDuty to its US host.
DISPATCHER_DEFAULTS: dict[str, dict[str, Any]] = {
    "email": {"smtp_host": "localhost", "smtp_port": 587},
    "pagerduty": {"region": "us"},
}
# The email dispatcher starts TLS unless ``use_tls`` is set to a false value
# (``uses_tls``). Turning it off sends the SMTP login in clear: as much a new
# destination for a kept password as a new mail server.
TLS_KEY = "use_tls"
# The email dispatcher checks the mail server's certificate unless ``verify_ssl``
# is explicitly false (``verifies_tls``). Turning that off lets anyone on the way
# read the login, so it counts the same.
VERIFY_TLS_KEY = "verify_ssl"
# For any other channel type: every name a destination goes by.
DESTINATION_KEYS = frozenset({"url", "webhook_url", "endpoint", "host", "smtp_host", "smtp_port"})

# Hosts many senders share, shown whole. Any other host may itself be the
# capability (``eo1a2b3c4d5e6f.m.pipedream.net``), so only its registrable part
# is shown.
SHARED_HOSTS = frozenset({
    "hooks.slack.com", "outlook.office.com", "discord.com", "api.pagerduty.com", "events.pagerduty.com",
    "events.eu.pagerduty.com",
})
# Public suffixes of two labels: the registrable part is the last three labels.
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "ltd.uk", "plc.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "co.nz", "net.nz", "org.nz",
    "co.jp", "ne.jp", "or.jp", "co.kr", "co.in", "net.in", "org.in", "co.za", "co.il",
    "com.br", "com.cn", "com.hk", "com.mx", "com.sg", "com.tw", "com.tr", "com.ar",
})

# Headers that pick where a request lands: the host a shared ingress, PaaS
# router or CDN routes by, or the path a proxy rewrites to. AgentTel sends to
# the channel's URL, so a config can't set them, nor an HTTP/2 pseudo-header
# (``:authority``, any name starting with ``:``).
# Names compare ignoring case, with ``_`` read as ``-``: many proxies treat them alike.
ROUTING_HEADERS = frozenset({
    "host", "x-forwarded-host", "x-forwarded-server", "x-original-host", "x-host", "forwarded",
    "x-original-url", "x-rewrite-url",
})
# Headers that say how the request is framed: the HTTP client works them out from the
# body, and a value from a config makes the message arrive cut short or not at all.
_FRAMING_HEADERS = frozenset({"content-length", "transfer-encoding", "connection"})

# Where a pasted space or line break would make another, broken destination: trimmed on save.
_TRIMMED_KEYS = frozenset({"url", "webhook_url", "smtp_host", "routing_key"})

# Where an email channel keeps who it mails, in the order they are read. ``address`` is
# what the Settings form saves; the other channel form saves ``to`` or ``recipients``.
EMAIL_RECIPIENT_KEYS = ("recipients", "to", "address")
_RECIPIENT_FIELDS = frozenset({*EMAIL_RECIPIENT_KEYS, "cc"})
# Where a Slack channel can name the Slack channel it posts in, in the order they are read.
SLACK_CHANNEL_KEYS = ("channel_name", "channel")
MAX_CHANNEL_ADDRESSES = 100  # on one channel, counted after splitting: one comma-separated string is one value to ``check_config_size``
# One address, as it goes on an SMTP RCPT line: no name, no list, no ESMTP parameters, no
# control character or line break. ASCII: smtplib can't send anything else without SMTPUTF8.
_PLAIN_ADDRESS = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9._-]+")
_MAX_ADDRESS_LENGTH = 254  # RFC 5321
_ADDRESS_SEPARATORS = re.compile(r"[,;]")
SENDER_KEY = "from_address"
WEBHOOK_SECRET_KEY = "secret"
# A PagerDuty channel's integration key (a secret: masked) and its service region ("us" or "eu", in clear).
PAGERDUTY_KEY = "routing_key"
PAGERDUTY_REGION_KEY = "region"
PAGERDUTY_REGIONS = ("us", "eu")
# Set by the server each time an edit changes the key or region, so that one put back reads as new. Never shown or taken.
PAGERDUTY_KEYED = "keyed"
# PagerDuty checks only that a key has 32 characters. Not hex: a ruleset's key starts with R.
_PAGERDUTY_KEY_SHAPE = re.compile(r"[A-Za-z0-9]{32}")
PAGERDUTY_KEY_MESSAGE = f"{PAGERDUTY_KEY} must be a PagerDuty integration key: 32 letters and digits"
PAGERDUTY_REGION_MESSAGE = f"{PAGERDUTY_REGION_KEY} must be us or eu"
# What a sender's name or address can't hold once its quotes and comments are out: these start
# another address or a group.
_NOT_IN_A_SENDER = frozenset("<>,;:")
_MAX_SENDER_LENGTH = 900  # a header line can hold 998, and an encoded name can't be folded
# What IDNA2003 converts differently from today's IDNA: see dns_name.
_IDNA_DEVIATIONS = frozenset("ßς\u200c\u200d")
ANOTHER_DOMAIN_MESSAGE = (
    "a domain holding ß, ς or a zero-width joiner can name two different domains, so it can't be used as written: "
    "give its xn-- form instead"
)

# The largest config a channel can save, on create and edit.
MAX_CONFIG_BYTES = 64 * 1024  # serialized as JSON
MAX_CONFIG_VALUES = 1000  # every value at any depth: text, numbers, flags, objects and lists
MAX_CONFIG_DEPTH = 16

# What a mask looks like: "…", "…a1b2", or "example.com/…a1b2". Wider than what
# mask_secret makes (never whitespace), so a mask an earlier build showed (a
# tail or host with whitespace, an empty host) is still known for one. Where
# config_display masks the value, text holding one counts as a mask too, with
# anything before or after it ("https://hooks.slack.com/…a1b2/", "Bearer …a1b2,"):
# see ``holds_mask`` and ``_is_mask_at``.
_MASK_SHAPE = re.compile(r"(?:[^/]*/)?….{0,4}", re.DOTALL)
# "…" starting a token (at the start, or after whitespace or one of
# / = : " ' < ( [ { , ; _ - . & ? # @ ! + | %), then at most 4 letters or digits,
# then the end or anything but a letter or digit.
_MASK_TOKEN = re.compile(r"""(?:^|(?<=[\s/=:"'<(\[{,;_\-.&?#@!+|%]))…[^\W_]{0,4}(?![^\W_])""")

# A URL of any scheme, with or without // (``token:abc``, ``smtp:u:p@h``), or ``//user:pw@host``.
# Only http(s) shows a host and a tail.
_ANY_URL = re.compile(r"[a-z][a-z0-9+.-]*:|//", re.IGNORECASE)
# A URL shows its last 4 characters only when its path, query and fragment have this
# many, so what is left unshown is still most of the secret.
_MIN_URL_SECRET_FOR_TAIL = 12
# A key holding any of these holds a short secret: its value shows no tail at all.
_PASSWORD_WORDS = ("password", "passwd", "pwd", "pass", "secret", "pin", "passphrase")
# An HTTP header name: an RFC 7230 token.
_HEADER_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")

# One label of a DNS name: letters, digits and -, 1 to 63 characters, not
# starting or ending with - (punycode ``xn--`` labels are fine).
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_MAX_DNS_NAME = 253
# The last label of a host that is shown: a top-level domain on this list, or
# punycode (``xn--p1ai``). Deny by default: a letters-only label that isn't a
# known TLD (``api.example.com.zqkvxmwplrt``), a label with a digit in it, or a
# host of one label may be the secret itself, so the host shows nothing.
_PUNYCODE_TLD = re.compile(r"xn--[a-z0-9-]{1,59}")
_SHOWN_TLDS = frozenset(["com", "net", "org", "io", "dev", "ai", "app", "co", "me", "info", "biz", "xyz", "cloud", "tech", "run", "sh", "so", "to", "gg", "tv", "cc", "fm", "ly", "site", "online", "store", "shop", "live", "page", "tools", "services", "systems", "network", "digital", "host", "space", "website", "team", "works", "today", "zone", "link", "click", "one", "top", "world", "global", "group", "inc", "ltd", "company", "solutions", "software", "studio", "email", "chat", "aws", "gov", "edu", "mil", "int", "us", "uk", "eu", "de", "fr", "nl", "be", "ch", "at", "se", "no", "dk", "fi", "es", "it", "pt", "pl", "cz", "ie", "in", "jp", "cn", "kr", "au", "nz", "ca", "br", "mx", "ar", "za", "sg", "hk", "tw", "il", "tr", "ru", "ua", "ro", "gr", "hu", "bg", "hr", "sk", "si", "lt", "lv", "ee", "lu", "is", "example", "test", "invalid", "local", "internal", "lan", "home", "corp"])
# Python's URL parser deletes these anywhere in a URL before it reads the host,
# so the host it reads isn't the text that was saved.
_DELETED_BY_URLSPLIT = frozenset("\t\r\n")

# A plain field name: letters, digits, _ and -, starting with a letter or _.
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,31}")
_FIELD_NAME_SEPARATORS = re.compile(r"[_-]")

_SCALARS = (str, int, float, bool)
Path = tuple[str | int, ...]


class ChannelConfigError(ValueError):
    """A channel config that can't be saved; ``field`` is where, ``code`` what kind."""

    code = "invalid_config"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class InvalidHeadersError(ChannelConfigError):
    """Headers that aren't a map of names to text, a list of pairs or a list of entries."""

    code = "invalid_headers"


class UnsendableHeaderValueError(InvalidHeadersError):
    """A saved header value that can't go on the wire. A save of the form as shown restores it, so a new one has to be typed."""


class MaskedSecretError(ChannelConfigError):
    """A mask sent where it can't stand for the saved secret: the person types the full value."""

    code = "masked_secret"

    MOVED = "a saved secret stays under the name it was saved with"
    STALE = "the saved value changed since it was shown"
    SHOWN = "this edit would show the saved value"
    NOT_SAVED = "a masked value can't be saved"
    DESTINATION_CHANGED = "the destination changed"

    def __init__(self, field: str, reason: str = MOVED) -> None:
        super().__init__(field, f"Enter the full value for {field}: {reason}")


class DestinationChangedError(MaskedSecretError):
    """The channel would send a stored secret to a new destination."""

    code = "destination_changed"

    def __init__(self, field: str) -> None:
        super().__init__(field, MaskedSecretError.DESTINATION_CHANGED)


# ---------------------------------------------------------------------------
# Values
# ---------------------------------------------------------------------------


def is_headers_key(name: str) -> bool:
    """``headers``, ``custom_headers``, ``extra_headers``, ...: a map of header names to values."""
    return name.lower().endswith("headers")


def url_host(value: str) -> str | None:
    """The host of an http(s) URL, or None when it isn't one."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname


def is_field_name(key: object) -> bool:
    """A key saved and shown in clear: a short plain name (``service_name``, ``checkout-api``, ``routingKey``).

    Up to 32 letters, digits, ``_`` and ``-``, starting with a letter or ``_``,
    and not shaped like a key or token: at most 4 digits, and each part between
    ``_`` or ``-`` at most 16 characters, with at most 3 capitals when it mixes
    them with lower case (``X-API-Key`` and ``XmlHttpRequest`` are plain names).
    """
    if not isinstance(key, str) or _FIELD_NAME.fullmatch(key) is None:
        return False
    if sum(c.isdigit() for c in key) > 4:
        return False
    for part in _FIELD_NAME_SEPARATORS.split(key):
        mixed_case = not (part.islower() or part.isupper())
        if len(part) > 16 or (mixed_case and sum(c.isupper() for c in part) > 3):
            return False
    return True


def is_routing_header(name: str) -> bool:
    """``Host``, ``X-Forwarded-Host``, ``x_forwarded_host``, ``:authority``, ...: a header that changes where a request lands."""
    name = name.strip().lower().replace("_", "-")
    return name in ROUTING_HEADERS or name.startswith(":")


def _is_framing_header(name: str) -> bool:
    return name.strip().lower().replace("_", "-") in _FRAMING_HEADERS


def is_header_name(name: object) -> bool:
    """An RFC 7230 token: the only header name that is saved, shown and sent."""
    return isinstance(name, str) and _HEADER_TOKEN.fullmatch(name) is not None


def is_password_key(name: object) -> bool:
    """``password``, ``smtp_passwd``, ``X-Api-Secret``, ``pin``, ...: a value this short shows no tail."""
    lowered = str(name).lower()
    return any(word in lowered for word in _PASSWORD_WORDS)


def display_host(host: str) -> str:
    """The part of a URL's host safe to show: ``eo1a2b3c.m.pipedream.net`` -> ``pipedream.net``.

    A shared host (``hooks.slack.com``) and an IP address are shown whole; any
    other host only as its registrable part (the last two labels, three under a
    two-label public suffix such as ``co.uk``), since a receiver can put its
    credential in the host.
    """
    host = host.rstrip(".").lower()
    if host in SHARED_HOSTS:
        return host
    with contextlib.suppress(ValueError):
        ipaddress.ip_address(host)
        return host
    labels = host.split(".")
    keep = 3 if ".".join(labels[-2:]) in _TWO_LABEL_SUFFIXES else 2
    return ".".join(labels[-keep:])


def _is_http_url(value: object) -> bool:
    return isinstance(value, str) and url_host(value) is not None


def _url_with_credentials(value: str) -> bool:
    """A URL of any scheme carrying a user, a password, a query string or a fragment."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return bool(parts.scheme and parts.netloc and (
        parts.username or parts.password or parts.query or parts.fragment
    ))


def _has_space(text: str) -> bool:
    return any(c.isspace() for c in text)


def _is_dns_name(host: str) -> bool:
    """``hooks.slack.com``, ``xn--bcher-kva.example``: dot-separated DNS labels (one trailing dot allowed),
    at least two, the last a known top-level domain (``_SHOWN_TLDS``) or punycode."""
    name = host[:-1] if host.endswith(".") else host
    labels = name.split(".")
    return (
        0 < len(name) <= _MAX_DNS_NAME
        and len(labels) >= 2
        and all(_DNS_LABEL.fullmatch(label) is not None for label in labels)
        and (labels[-1] in _SHOWN_TLDS or _PUNYCODE_TLD.fullmatch(labels[-1]) is not None)
    )


def _is_plain_ip(host: str) -> bool:
    """An IPv4 or IPv6 address with no scope id (``fe80::1%eth0`` has one)."""
    if "%" in host:
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def shown_host(value: object) -> str | None:
    """The part of an http(s) URL's host config_display shows, or None when it shows none.

    Only a host that can't be a secret is shown: a plain IP address (no scope
    id), ``localhost``, or a DNS name of at least two labels (letters, digits
    and ``-``) whose last label is a known top-level domain (``_SHOWN_TLDS``) or
    punycode. None for text that isn't an http(s) URL, and for any other host
    (``example.com;token=…``, ``a.example\\x``, ``api.example.com.9f8e…``,
    ``api.example.com.zqkvxmwplrt``, a single label such as ``zqkvxmwplrt``, an
    IPv6 address with a scope id),
    since what follows the host's last dot may be the secret itself. None too
    for a URL holding a tab or line break (Python's parser deletes them, so the
    host it reads isn't the saved text) or a host with anything but ASCII in it
    (``.lower()`` turns the Kelvin sign into ``k``).
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    host = url_host(text)
    if not host or any(c in _DELETED_BY_URLSPLIT for c in text) or not urlsplit(text).netloc.isascii():
        return None
    if not (_is_plain_ip(host) or host == "localhost" or _is_dns_name(host)):
        return None
    return display_host(host)


def _tail(text: str) -> str:
    """The last 4 characters of ``text`` without trailing whitespace; none when whitespace is still among them."""
    tail = text.rstrip()[-4:]
    return "" if _has_space(tail) else tail


def mask_secret(value: str) -> str:
    """``https://hooks.slack.com/services/T0/B0/xyza1b2`` -> ``hooks.slack.com/…a1b2``.

    An http(s) URL keeps the part of its host ``shown_host`` shows; any value
    keeps its last 4 characters when it is long enough that they give little
    away, so a person can tell two secrets apart: 12 characters of text, or of
    the URL's path, query and fragment (the host isn't the secret part). Anything
    else with a scheme, with or without ``//``, is just ``…``: it can hold a login,
    so the safe way to be wrong is no tail. A mask never holds whitespace: a URL whose host shows nothing
    (one that could be the secret, see ``shown_host``) is just ``…``, and a tail
    with whitespace in it is left out.
    """
    text = value.strip()
    if url_host(text) is not None:
        host = shown_host(text)
        if host is None:
            return MASK
        netloc = urlsplit(text).netloc
        at = text.find(netloc, text.find("//") + 2)
        rest = text[at + len(netloc):] if at >= 0 else ""  # the path, query and fragment
        tail = _tail(rest) if len(rest.strip("/")) >= _MIN_URL_SECRET_FOR_TAIL else ""
        return f"{host}/{MASK}{tail}"
    if _ANY_URL.match(text) is not None:
        return MASK
    return f"{MASK}{_tail(text)}" if len(text) >= 12 else MASK


def looks_like_mask(value: object) -> bool:
    """``…``, ``…a1b2`` or ``example.com/…a1b2``: text shaped like a mask, never a real value.

    Whitespace around the text doesn't count, and a mask an earlier build
    showed with whitespace in it (``…---\\n``) still looks like one.
    """
    return isinstance(value, str) and _MASK_SHAPE.fullmatch(value.strip()) is not None


def holds_mask(value: object) -> bool:
    """Text holding a mask, whatever is around it: ``https://hooks.slack.com/…a1b2/``, ``Bearer …a1b2,``, ``…1b2#``.

    That is ``…`` starting a token (at the start, or after whitespace or one of
    ``/ = : " ' < ( [ { , ; _ - . & ? # @ ! + | %``), then at most 4 letters or
    digits, then the end or anything but a letter or digit. Characters Unicode marks as default
    ignorable (a zero-width space, a byte-order mark, a Hangul filler, a
    variation selector) are dropped first, so they can't hide either end of a
    mask. Checked only where config_display masks the value. Text
    with ``…`` straight after a letter or digit (``Pages on-call…``,
    ``Alerts…``, ``wait… then page``) is a value, and so is ``…`` followed by
    5 or more letters or digits (``…abcde``).
    """
    if not isinstance(value, str):
        return False
    text = "".join(c for c in value if not _is_default_ignorable(c))
    return _MASK_TOKEN.search(text) is not None


# Unicode's Default_Ignorable_Code_Point ranges that aren't format characters (Cf):
# combining grapheme joiner, Hangul fillers, Khmer vowel inherents, Mongolian and
# other variation selectors, and the unassigned ignorables.
_IGNORABLE_RANGES = (
    (0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF),
)


def _is_default_ignorable(c: str) -> bool:
    if unicodedata.category(c) == "Cf":
        return True
    code = ord(c)
    return any(low <= code <= high for low, high in _IGNORABLE_RANGES)


def uses_tls(config: dict[str, Any]) -> bool:
    """Whether the email dispatcher starts TLS: ``use_tls`` as it reads it, on when missing."""
    return bool(config.get(TLS_KEY, True))


def verifies_tls(config: dict[str, Any]) -> bool:
    """Whether the email dispatcher checks the mail server's certificate: on unless explicitly false or ``"false"``."""
    value = config.get(VERIFY_TLS_KEY, True)
    return not (value is False or (isinstance(value, str) and value.strip().lower() == "false"))


# ---------------------------------------------------------------------------
# Headers: one form
# ---------------------------------------------------------------------------

_HEADER_FORMS = (
    "must be a map of header names to values, a list of [name, value] pairs, "
    "or a list of {name, value} entries"
)


_NOT_A_HEADER_NAME = "a header name can hold only letters, digits and ! # $ % & ' * + - . ^ _ ` | ~"
_NOT_A_HEADER_VALUE = "a header value can't hold a line break or other control character"
_NOT_ASCII_HEADER_VALUE = "a header value must be ASCII: HTTP clients can't send anything else reliably"
_LINE_AND_CONTROL_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})


def normalize_headers(value: Any, field: str = "headers", *, saved: bool = False) -> dict[str, str]:
    """Headers as a map ``{name: text}``, from any of the forms a config may hold.

    A map of names to values, a list of ``[name, value]`` pairs, or a list of
    ``{"name" or "key": name, "value": value}`` entries (field names in any
    case). Numbers and flags become text. Anything else, a missing or repeated
    name (names ignore case), or a value that is a list or an object, raises
    ``InvalidHeadersError``. ``None`` is no headers.

    A value is trimmed: a paste can leave a line break around it. A header that
    picks where the request lands (``is_routing_header``), a name that isn't an
    RFC 7230 token (``is_header_name``), or a control character inside a value,
    is refused too, unless ``saved``: reading headers saved before those rules.
    Routing headers are shown masked and never sent, and a channel with a name
    that isn't a token or a value that can't go on the wire doesn't send
    (``sendable_headers``). A name that isn't a token is never repeated in an
    error, nor is a value: the header goes by its position.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        pairs = [
            (name, item, f"{field}.{name}" if is_header_name(name) else f"{field}[{i}]")
            for i, (name, item) in enumerate(value.items())
        ]
    elif isinstance(value, (list, tuple)):
        pairs = [_header_pair(item, f"{field}[{i}]") for i, item in enumerate(value)]
    else:
        raise InvalidHeadersError(field, f"{field} {_HEADER_FORMS}")

    headers: dict[str, str] = {}
    seen: set[str] = set()
    for name, item, where in pairs:
        if not isinstance(name, str):
            raise InvalidHeadersError(where, f"{where}: a header name must be text")
        if not name.strip():
            raise InvalidHeadersError(where, f"{where} needs a header name")
        token = is_header_name(name)
        if name.lower() in seen:
            who = name if token else "this header"
            raise InvalidHeadersError(where, f"{field}: {who} is given twice (header names ignore case)")
        if not saved and is_routing_header(name):
            reason = (
                "AgentTel sets Host from the URL" if name.strip().lower() == "host"
                else "this header changes where the request goes; AgentTel sends to the URL"
            )
            raise InvalidHeadersError(where, f"{where}: {reason}")
        if not saved and _is_framing_header(name):
            raise InvalidHeadersError(where, f"{where}: AgentTel works this header out from the message")
        if not saved and not token:
            raise InvalidHeadersError(where, f"{where}: {_NOT_A_HEADER_NAME}")
        seen.add(name.lower())
        place = f"{field}.{name}" if token else where
        text = _header_text(item, place).strip()
        if not saved and _holds_control_character(text):
            raise InvalidHeadersError(where, f"{place}: {_NOT_A_HEADER_VALUE}")
        headers[name] = text
    return headers


def sendable_headers(value: Any) -> dict[str, str]:
    """The saved headers a webhook sends: every one but those that pick where the request lands.

    httpx sets Host from the URL. Raises ``InvalidHeadersError`` for headers
    that can't be read, or a name saved before only tokens could be: it can't go
    on the wire, and leaving it out could drop the channel's credential. The same
    for a value with a control character or non-ASCII text, which the HTTP client
    would refuse, quoting it.
    """
    headers = normalize_headers(value, saved=True)
    sendable = {name: text for name, text in headers.items() if not is_routing_header(name) and not _is_framing_header(name)}
    for i, (name, text) in enumerate(sendable.items()):
        if not is_header_name(name):
            raise InvalidHeadersError(f"headers[{i}]", f"headers[{i}]: {_NOT_A_HEADER_NAME}")
        if _holds_control_character(text) or not text.isascii():
            raise UnsendableHeaderValueError(f"headers[{i}]", f"headers[{i}]: {_NOT_A_HEADER_VALUE}")
    return sendable


def _holds_control_character(text: str) -> bool:
    """A tab is allowed: RFC 9110 lets a field value hold one."""
    return any(unicodedata.category(char) in _LINE_AND_CONTROL_CATEGORIES for char in text if char != "\t")


def _header_pair(item: Any, where: str) -> tuple[Any, Any, str]:
    """``(name, value, where)`` from ``[name, value]`` or ``{name|key, value}``."""
    if isinstance(item, (list, tuple)):
        if len(item) != 2:
            raise InvalidHeadersError(where, f"{where} must be [name, value]")
        return item[0], item[1], where
    if isinstance(item, dict):
        fields = {str(f).lower(): v for f, v in item.items()}
        if len(fields) != len(item):
            raise InvalidHeadersError(where, f"{where} repeats a field (field names ignore case)")
        extra = sorted(set(fields) - {"name", "key", "value"})
        if extra:
            raise InvalidHeadersError(where, f"{where} has a field other than name and value: {extra[0]}")
        if "name" in fields and "key" in fields:
            raise InvalidHeadersError(where, f"{where} has both name and key: give one")
        if "name" not in fields and "key" not in fields:
            raise InvalidHeadersError(where, f"{where} needs a header name")
        if "value" not in fields:
            raise InvalidHeadersError(where, f"{where} needs a value")
        return fields.get("name", fields.get("key")), fields["value"], where
    raise InvalidHeadersError(where, f"{where} must be [name, value] or {{name, value}}")


def _header_text(value: Any, where: str) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, _SCALARS):
        return str(value)
    raise InvalidHeadersError(where, f"{where}: a header value must be text or a number")


_TOO_LARGE = f"config is too large: at most {MAX_CONFIG_VALUES} values and {MAX_CONFIG_BYTES // 1024} KB"
_TOO_DEEP = f"config is nested too deeply: at most {MAX_CONFIG_DEPTH} levels"
_NOT_TEXT = "config holds text that isn't valid Unicode"


def check_config_size(config: Any) -> None:
    """Raises ``ChannelConfigError`` (``invalid_config``) for a config over 1000 values, 16 levels or 64 KB.

    Every value at any depth counts, objects and lists too. Checked before any
    other work on what is sent, so a huge config is refused at once.
    """
    # Objects and lists to walk, each with its depth (the config itself is 1).
    stack: list[tuple[Any, int]] = [(config, 1)] if isinstance(config, (dict, list, tuple)) else []
    values = 0
    while stack:
        value, depth = stack.pop()
        for item in value.values() if isinstance(value, dict) else value:
            values += 1
            if values > MAX_CONFIG_VALUES:
                raise ChannelConfigError("config", _TOO_LARGE)
            if isinstance(item, (dict, list, tuple)):
                if depth + 1 > MAX_CONFIG_DEPTH:
                    raise ChannelConfigError("config", _TOO_DEEP)
                stack.append((item, depth + 1))
    try:
        size = len(json.dumps(config, ensure_ascii=False, separators=(",", ":"), default=str).encode())
    except UnicodeEncodeError:  # half a surrogate pair: JSON can carry it, and no text can be stored or answered with it
        raise ChannelConfigError("config", _NOT_TEXT) from None
    if size > MAX_CONFIG_BYTES:
        raise ChannelConfigError("config", _TOO_LARGE)


def _check_field_names(value: Any, path: Path) -> None:
    """Every object key at any depth outside a headers map is a plain field name (``is_field_name``)."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not is_field_name(key):
                where = _field((*path, key), hide_keys=False)  # the key as sent, to the one who sent it
                raise ChannelConfigError(
                    where,
                    f"{where}: a field name must be a plain name (up to 32 letters, digits, _ or -), "
                    "not a URL, key or token",
                )
            if not (len(path) == 0 and is_headers_key(key)):  # header names are checked as headers
                _check_field_names(item, (*path, key))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _check_field_names(item, (*path, i))


_SLACK_URL = "url"
_SLACK_WEBHOOK_URL = "webhook_url"
_BOTH_SLACK_URLS = (
    f"{_SLACK_URL}: a Slack channel sends only to {_SLACK_WEBHOOK_URL}; "
    f"give the webhook URL once, as {_SLACK_WEBHOOK_URL}"
)
_warned: set[str] = set()  # what was logged already, so a message read on every request is logged once


def _warn_once(what: str, message: str) -> None:
    if what not in _warned:
        _warned.add(what)
        logger.warning(message)


def _given(value: Any) -> bool:
    return value is not None and value != ""


def _slack_webhook_url(config: dict[str, Any], channel_type: str | None, *, saved: bool) -> dict[str, Any]:
    """A Slack config with its ``url`` as ``webhook_url``, the one key the Slack dispatcher reads.

    Settings saved a Slack channel's webhook as ``url``, so it never delivered.
    A ``url`` with no ``webhook_url`` (missing, null or empty) is renamed, in
    its place; a ``url`` that is null or empty beside a ``webhook_url`` is
    dropped. Both given is a ``ChannelConfigError`` (``invalid_config``) on a
    write; reading a config ``saved`` before that rule keeps ``webhook_url``,
    ignores ``url`` and logs it once.
    """
    if channel_type != "slack" or _SLACK_URL not in config:
        return config
    url_given, webhook_url_given = _given(config[_SLACK_URL]), _given(config.get(_SLACK_WEBHOOK_URL))
    if url_given and webhook_url_given and not saved:
        raise ChannelConfigError(_SLACK_URL, _BOTH_SLACK_URLS)
    if webhook_url_given:
        if url_given:
            _warn_once("slack-url", (
                "A Slack channel has both webhook_url and url saved: it sends to webhook_url and "
                "ignores url. Saving the channel again removes url."
            ))
        return {key: value for key, value in config.items() if key != _SLACK_URL}
    return {
        (_SLACK_WEBHOOK_URL if key == _SLACK_URL else key): value
        for key, value in config.items() if key != _SLACK_WEBHOOK_URL
    }


def trimmed(value: Any) -> Any:
    """A destination as it is used: text without the space or line break a paste left around it. A row saved before saves were trimmed can hold one."""
    return value.strip() if isinstance(value, str) else value


def slack_channel_key(config: dict[str, Any]) -> str | None:
    """The key of the Slack channel a Slack channel's config names: the first of ``SLACK_CHANNEL_KEYS`` that holds
    text once trimmed, or None. A ``channel_name`` of only spaces names nothing, so a ``channel`` beside it is read.
    """
    return next((key for key in SLACK_CHANNEL_KEYS if isinstance(config.get(key), str) and config[key].strip()), None)


def _trimmed_destinations(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` with what is pasted into a form trimmed: ``url``, ``webhook_url``, ``smtp_host`` and ``routing_key``."""
    return {
        key: trimmed(value) if key.lower() in _TRIMMED_KEYS else value
        for key, value in config.items()
    }


def _unsendable_header_text(config: dict[str, Any], stored: dict[str, Any]) -> None:
    """Refuses non-ASCII text in a header value, unless it is what the row already holds.

    Checked after a mask is read, since a mask holds ``…``. An older row's value stays until
    someone changes it, and a Test says it can't be sent.
    """
    for key, headers in config.items():
        if not is_headers_key(key) or not isinstance(headers, dict):
            continue
        kept = stored.get(key)
        for name, text in headers.items():
            if isinstance(text, str) and not text.isascii() and not (isinstance(kept, dict) and kept.get(name) == text):
                where = f"{key}.{name}" if is_header_name(name) else key
                raise InvalidHeadersError(where, f"{where}: {_NOT_ASCII_HEADER_VALUE}")


def is_plain_address(value: object) -> bool:
    """Whether ``value`` is text holding one plain email address and nothing else, on any Python: see ``_PLAIN_ADDRESS``."""
    return isinstance(value, str) and len(value) <= _MAX_ADDRESS_LENGTH and _PLAIN_ADDRESS.fullmatch(value) is not None


def distinct_addresses(addresses: list[str]) -> list[str]:
    """Each mailbox once, as it was first written. A domain ignores case by definition, and no mail
    server worth the name tells two local parts apart by it, so ``A@x.com`` and ``a@X.com`` are one."""
    first: dict[str, str] = {}
    for address in addresses:
        first.setdefault(address.lower(), address)
    return list(first.values())


def email_addresses(value: Any) -> list[Any]:
    """What a recipient field names, one entry per address: text split at commas and semicolons, a list flattened.

    Each goes through ``tidy_address`` and empty entries are left out. Anything else
    stays as it is, for ``is_plain_address`` to refuse.
    """
    addresses: list[Any] = []
    for item in value if isinstance(value, (list, tuple)) else [value]:
        if isinstance(item, str):
            addresses.extend(tidy_address(part) for part in _ADDRESS_SEPARATORS.split(item) if part.strip())
        else:
            addresses.append(item)
    return addresses


def tidy_address(text: str) -> str:
    """An address as it is checked and sent: what a paste left around it gone, and a Unicode domain in punycode.

    What can't be converted stays as it is, for ``is_plain_address`` to refuse.
    """
    address = text.strip()
    local, at, domain = address.rpartition("@")
    if not at or domain.isascii():
        return address
    try:
        return f"{local}@{dns_name(domain)}"
    except UnicodeError:
        return address


def dns_name(name: str) -> str:
    """A non-ASCII name as DNS reads it, or ``UnicodeError`` when it can't be one or converting it would name another domain.

    Python's ``idna`` codec is IDNA2003, which maps ß to ss, ς to σ and drops the zero-width
    joiners. ``straße.de`` and ``strasse.de`` are separate domains, with separate owners.
    A name too long for DNS is refused before anything is converted, as typed and once normalized:
    IDNA takes seconds on 64 KB, and a single character can normalize to 18.
    """
    if len(name) > _MAX_DNS_NAME or len(unicodedata.normalize("NFKC", name)) > _MAX_DNS_NAME:
        raise UnicodeError("this name is too long for DNS")
    if _holds_idna_deviation(name):
        raise UnicodeError("this name would be converted to another domain")
    return name.encode("idna").decode("ascii")


def _holds_idna_deviation(name: str) -> bool:
    return not _IDNA_DEVIATIONS.isdisjoint(unicodedata.normalize("NFKC", name).lower())


def names_another_domain(address: object) -> bool:
    """Whether the domain in an address or a sender is one ``dns_name`` refuses to convert, so a caller can say why."""
    return isinstance(address, str) and "@" in address and names_another_host(address.rpartition("@")[2])


def names_another_host(host: str) -> bool:
    """Whether ``host`` is one ``dns_name`` refuses to convert, so a caller can say why. One too long for DNS is refused for that."""
    return len(host) <= _MAX_DNS_NAME and _holds_idna_deviation(host)


def _without_quotes_and_comments(text: str) -> str | None:
    """``text`` with its quoted strings and comments taken out, to see its shape. None when one isn't closed."""
    kept: list[str] = []
    quoted, comment_depth, escaped = False, 0, False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\" and (quoted or comment_depth):
            escaped = True
        elif quoted:
            quoted = char != '"'
        elif char == "(":
            comment_depth += 1
        elif char == ")" and comment_depth:
            comment_depth -= 1
        elif comment_depth:
            pass
        elif char == '"':
            quoted = True
        else:
            kept.append(char)
    return None if quoted or comment_depth or escaped else "".join(kept)


def _sender_shape(shape: str) -> tuple[str, str | None] | None:
    """``(text, address)`` from a sender with its quotes and comments out: at most one ``<address>``, at the end, and text before it. None for anything else.

    By hand, in one pass: a regular expression whose name part can also match the spaces before ``<`` is cubic on them.
    """
    text = shape.rstrip()
    address = None
    if text.endswith(">"):
        text, opening, address = text[:-1].rpartition("<")
        if not opening:
            return None
    if not _NOT_IN_A_SENDER.isdisjoint(text) or (address is not None and not _NOT_IN_A_SENDER.isdisjoint(address)):
        return None
    return text.rstrip(), address


def _with_name_quoted(text: str) -> str | None:
    """``text`` with all it has before its last ``<`` as one quoted name, or None when it doesn't end in ``<address>``."""
    name, opening, address = text.rstrip().removesuffix(">").rpartition("<")
    if not opening or not name.strip() or not text.rstrip().endswith(">"):
        return None
    escaped = name.strip().replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}" <{address}>'


def _sender_parts(text: str) -> tuple[str, str] | None:
    """``(name, address)`` for one RFC 5322 mailbox, with a plain address. None for anything else: several, a group, a route.

    Strict ``parseaddr`` refuses a name like ``[Prod] Alerts`` or ``Ops@Acme`` as written. The shape
    has already found the one address, so such a name is read as if it had been quoted.
    """
    shape = _without_quotes_and_comments(text)
    if shape is None or _holds_control_character(text) or "\t" in text:
        return None
    found = _sender_shape(shape)
    if found is None:
        return None
    has_angle_address = found[1] is not None
    address = tidy_address(found[1] if has_angle_address else found[0])
    if not is_plain_address(address):
        return None
    name, parsed = parseaddr(text)
    if tidy_address(parsed) != address and has_angle_address:
        quoted = _with_name_quoted(text)
        if quoted is not None:
            name, parsed = parseaddr(quoted)
    if tidy_address(parsed) != address:
        return None
    return name, address


def clean_sender(value: object) -> str | None:
    """A channel's sender as it is saved and sent: ``formataddr`` writes it, quoting a name that needs it and encoding a non-ASCII one. None when it can't be used.

    What it writes reads back the same, so a row checked again at send time doesn't change.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) > _MAX_SENDER_LENGTH:  # before any parsing: this runs on the event loop
        return None
    try:
        parts = _sender_parts(text)
        if parts is None:
            return None
        sender = formataddr(parts)
    except (UnicodeError, RecursionError):  # half a surrogate pair in an older row; comments nested past what parseaddr can follow
        return None
    return sender if len(sender) <= _MAX_SENDER_LENGTH else None


def _checked_recipients(config: dict[str, Any], channel_type: str | None) -> dict[str, Any]:
    """An email channel's recipient fields as they are saved: text naming several addresses becomes a list. Refuses what isn't plain."""
    if channel_type != "email":
        return config
    checked = dict(config)
    if SENDER_KEY in config:
        sender = config[SENDER_KEY]
        if sender is None or (isinstance(sender, str) and not sender.strip()):
            del checked[SENDER_KEY]  # blank is the default sender
        else:
            cleaned = clean_sender(sender)
            if cleaned is None and names_another_domain(sender):
                raise ChannelConfigError(SENDER_KEY, f"{SENDER_KEY}: {ANOTHER_DOMAIN_MESSAGE}")
            if cleaned is None:
                raise ChannelConfigError(SENDER_KEY, f"{SENDER_KEY} must be one plain email address, or a name and address like Alerts <team@example.com>")
            checked[SENDER_KEY] = cleaned
    for key in EMAIL_RECIPIENT_KEYS:
        value = config.get(key)
        if value is None or value == "":
            continue
        addresses = email_addresses(value)
        if len(addresses) > MAX_CHANNEL_ADDRESSES:
            raise ChannelConfigError(key, f"{key} can hold at most {MAX_CHANNEL_ADDRESSES} addresses")
        if any(names_another_domain(address) for address in addresses):
            raise ChannelConfigError(key, f"{key}: {ANOTHER_DOMAIN_MESSAGE}")
        if not all(is_plain_address(address) for address in addresses):
            raise ChannelConfigError(key, f"{key} must be one plain email address or a list of them, like team@example.com")
        if isinstance(value, str) and len(addresses) <= 1:
            checked[key] = addresses[0] if addresses else ""
        else:
            checked[key] = addresses
    return checked


def _checked_secret(config: dict[str, Any], channel_type: str | None) -> None:
    """A webhook's signing secret is text: anything else can't sign."""
    secret = config.get(WEBHOOK_SECRET_KEY)
    if channel_type == "webhook" and secret not in (None, "") and not isinstance(secret, str):
        raise ChannelConfigError(WEBHOOK_SECRET_KEY, f"{WEBHOOK_SECRET_KEY} must be text")


def check_pagerduty_config(
    config: dict[str, Any], channel_type: str | None, keys: Collection[str] = (PAGERDUTY_KEY, PAGERDUTY_REGION_KEY),
) -> None:
    """A PagerDuty channel's ``keys`` as saved: a key of 32 letters and digits, and a region of us or eu, or none.

    ``ChannelConfigError`` naming the field otherwise. Any other channel type passes.
    """
    if channel_type != "pagerduty":
        return
    if PAGERDUTY_KEY in keys:
        key = config.get(PAGERDUTY_KEY)
        if not isinstance(key, str) or _PAGERDUTY_KEY_SHAPE.fullmatch(key) is None:
            raise ChannelConfigError(PAGERDUTY_KEY, PAGERDUTY_KEY_MESSAGE)
    if PAGERDUTY_REGION_KEY in keys:
        region = config.get(PAGERDUTY_REGION_KEY)
        if region is not None and region != "" and region not in PAGERDUTY_REGIONS:
            raise ChannelConfigError(PAGERDUTY_REGION_KEY, PAGERDUTY_REGION_MESSAGE)


def normalize_config(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """``config`` as it is saved: only plain field names, every headers key as a map, Slack's ``url`` as ``webhook_url``, a pasted destination trimmed, an email channel's recipients split.

    Used on every write. Raises ``InvalidHeadersError`` for headers that can't
    be read or that pick where the request lands, and ``ChannelConfigError``
    for another key, a Slack config with both ``url`` and ``webhook_url``, or a
    recipient that isn't one plain address.
    """
    _check_field_names(config, ())
    config = _trimmed_destinations(config)
    config = _slack_webhook_url(config, channel_type, saved=False)
    config = _checked_recipients(config, channel_type)
    _checked_secret(config, channel_type)
    return {
        key: normalize_headers(value, key) if is_headers_key(key) else value
        for key, value in config.items()
    }


def new_config(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """A new channel's config to save: as ``normalize_config`` saves it, and no mask in place of a value.

    A config copied from another channel's ``config_display`` holds masks, not
    secrets: raises ``MaskedSecretError`` for the first text shaped like a mask,
    or holding one where config_display would mask it (``_is_mask_at``);
    ``InvalidHeadersError`` for headers that can't be read; and
    ``ChannelConfigError`` for a config too large, a key that isn't a plain
    field name, a Slack config with both ``url`` and ``webhook_url``, or a
    PagerDuty config without a key of 32 letters and digits or with a region
    other than us or eu (``check_pagerduty_config``).
    """
    check_config_size(config)
    config = normalize_config(config, channel_type)
    view = _mask_values(config, channel_type)
    for path, leaf in _leaves(config, ()):
        if _is_mask_at(view, path, leaf):
            raise MaskedSecretError(_field(path), MaskedSecretError.NOT_SAVED)
    _unsendable_header_text(config, {})
    check_pagerduty_config(config, channel_type)
    return config


def readable_config(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """A stored config as it is shown, edited and sent.

    Headers are maps where they can be read; other shapes stay as stored.
    Configs saved before headers had one form may hold other shapes, and those
    that can't be read as headers are shown fully masked and never sent. A
    Slack ``url`` is read as ``webhook_url``, and ignored beside one.
    """
    readable = {}
    for key, value in _slack_webhook_url(config, channel_type, saved=True).items():
        readable[key] = value
        if is_headers_key(key):
            with contextlib.suppress(InvalidHeadersError):
                readable[key] = normalize_headers(value, key, saved=True)
    return readable


# ---------------------------------------------------------------------------
# Display: deny by default
# ---------------------------------------------------------------------------


def mask_config(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """A copy of a channel config safe to show: only known non-secret values in clear.

    ``channel_type`` decides whether ``username`` is a name (Slack) or a login.
    An object key that isn't a plain field name (saved before only those could
    be) is shown masked too, and so is a header name that isn't a token.
    """
    return _hide_keys(_mask_values(config, channel_type), ())


def hide_recipients(masked: dict[str, Any]) -> dict[str, Any]:
    """``mask_config``'s answer for someone who isn't an admin: who an email goes to is a mask per address, so the count still shows."""
    hidden = dict(masked)
    for key in _RECIPIENT_FIELDS & masked.keys():
        marks = ["…" for _ in email_addresses(masked[key])]
        hidden[key] = ", ".join(marks) if isinstance(masked[key], str) else marks
    return hidden


def _key_shown(parent: Path, key: Any) -> bool:
    """A header name that is a token, under a top-level headers key; elsewhere, a plain field name."""
    if len(parent) == 1 and isinstance(parent[0], str) and is_headers_key(parent[0]):
        return is_header_name(key)
    return is_field_name(key)


def _hide_keys(value: Any, path: Path) -> Any:
    """``value`` with every key ``_key_shown`` refuses masked; a mask shown twice in one object is numbered."""
    if isinstance(value, dict):
        shown: dict[str, Any] = {}
        last_number: dict[str, int] = {}  # per mask, so numbering many keys stays linear
        for key, item in value.items():
            name = key if _key_shown(path, key) else mask_secret(str(key))
            if name in shown:
                n = last_number.get(name, 1)
                numbered = name
                while numbered in shown:
                    n += 1
                    numbered = f"{name} ({n})"
                last_number[name] = n
                name = numbered
            shown[name] = _hide_keys(item, (*path, key))
        return shown
    if isinstance(value, (list, tuple)):
        return [_hide_keys(item, (*path, i)) for i, item in enumerate(value)]
    return value


def _mask_values(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """``mask_config`` with the stored keys kept: what an edit's masks are matched against, place by place."""
    shown: dict[str, Any] = {}
    for key, value in readable_config(config, channel_type).items():
        if is_headers_key(key) and isinstance(value, dict) and _is_header_map(value):
            shown[key] = {
                name: text if name.lower() in SAFE_HEADERS else _mask_all(text, is_password_key(key) or is_password_key(name))
                for name, text in value.items()
            }
        elif _is_clear(key, value, channel_type):
            shown[key] = _show_clear(value)
        else:
            shown[key] = _mask_all(value, is_password_key(key))
    return shown


def _is_header_map(value: dict) -> bool:
    return all(isinstance(name, str) and isinstance(text, str) for name, text in value.items())


def _is_clear(key: str, value: Any, channel_type: str | None) -> bool:
    name = key.lower()
    if name not in CLEAR_KEYS or not _is_clear_shape(value):
        return False
    if name == "username":  # Slack's bot name; else an SMTP login, which may be the API token
        return channel_type == "slack" or (isinstance(value, str) and "@" in value)
    return True


def _is_clear_shape(value: Any) -> bool:
    if isinstance(value, (list, tuple)):
        return all(item is None or isinstance(item, _SCALARS) for item in value)
    return value is None or isinstance(value, _SCALARS)


def _show_clear(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_show_clear(item) for item in value]
    if isinstance(value, str) and (_is_http_url(value) or _url_with_credentials(value)):
        return mask_secret(value)
    return value


def _mask_all(value: Any, password: bool = False) -> Any:
    """Every leaf masked: text as ``mask_secret``, numbers and flags as ``…``; None stays None.

    Under a password-like key (``password``: at this key or any above it) text is just ``…``.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        return {name: _mask_all(item, password or is_password_key(name)) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_all(item, password) for item in value]
    if isinstance(value, str) and not password:
        return mask_secret(value)
    return MASK


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------


def apply_config_edit(
    stored: dict[str, Any], update: dict[str, Any], *, partial: bool, channel_type: str | None = None,
) -> dict[str, Any]:
    """The config to save when an edit sends ``update`` over ``stored``.

    ``partial`` (``PATCH /api/notifications/channels/{id}``) is a JSON Merge
    Patch of the top-level keys: a key sent as null is removed, a key left out
    keeps its stored value, a key sent replaces the stored value whole (a
    headers map or a nested object too). Otherwise ``update`` replaces ``stored``.

    A value sent back exactly as it was shown, at the same place (same key,
    same header, same position), where it was shown masked, keeps the stored
    value. Raises ``MaskedSecretError`` when any other text shaped like a mask
    is sent (copied from another place, or out of date), or text holding a
    mask where config_display masks the value (anything before or after it,
    ``holds_mask``), unless it is the stored text at that place, or when a
    kept secret would be shown after the edit; ``DestinationChangedError`` when the place
    ``channel_type``'s dispatcher sends to changes, or an email channel turns
    TLS or its certificate check off, and a stored secret would go with it
    (``None``: every destination name counts); ``InvalidHeadersError`` for headers that can't be read or
    that pick where the request lands; ``ChannelConfigError`` for a config too
    large (what is sent, or the result), a key that isn't a plain field name,
    or a Slack config with both ``url`` and ``webhook_url``, or a PagerDuty
    ``routing_key`` or ``region`` the edit sends that ``check_pagerduty_config``
    refuses (a key sent back as its mask keeps the stored one, unchecked; one
    sent as null is no key).

    On a Slack channel, ``url`` is ``webhook_url`` when that isn't sent too, in
    the stored config and in ``update`` (``{"url": null}`` removes the webhook).
    """
    check_config_size(update)
    update = _slack_webhook_url(_trimmed_destinations(update), channel_type, saved=False)
    sent = {key: value for key, value in update.items() if not (partial and value is None)}
    sent = normalize_config(sent, channel_type)
    current = readable_config(stored, channel_type)
    shown = _mask_values(current, channel_type)

    restored_at: list[Path] = []
    sent = {key: _restore(value, (key,), current, shown, restored_at) for key, value in sent.items()}
    _refuse_masks_left(sent, current, shown, restored_at, channel_type)
    _unsendable_header_text(sent, current)

    if partial:
        result = {key: value for key, value in current.items() if update.get(key, ...) is not None}
        result.update(sent)
    else:
        result = sent
    result = _trimmed_destinations(result)  # one saved with a space in it before this rule, left out of the edit

    _refuse_secrets_for_new_destination(current, shown, result, set(sent), restored_at, channel_type)
    _refuse_restored_secrets_shown(result, shown, restored_at, channel_type)
    check_pagerduty_config(result, channel_type, {key for key in update if (key,) not in restored_at})
    check_config_size(result)
    return result


def changed_config_keys(
    stored: dict[str, Any], updated: dict[str, Any], channel_type: str | None = None,
) -> list[str]:
    """The top-level keys an edit changed, for the audit log: never a value, and a key that isn't a plain name as ``…``."""
    before = readable_config(stored, channel_type)
    keys = {
        key for key in (*before, *updated)
        if key not in before or key not in updated or before[key] != updated[key]
    }
    return sorted({key if is_field_name(key) else MASK for key in keys})


def _at(value: Any, path: Path) -> tuple[bool, Any]:
    """``(found, value)`` at ``path`` (dict keys and list positions)."""
    for part in path:
        in_dict = isinstance(value, dict) and isinstance(part, str) and part in value
        in_list = isinstance(value, (list, tuple)) and isinstance(part, int) and 0 <= part < len(value)
        if not (in_dict or in_list):
            return False, None
        value = value[part]
    return True, value


def _leaves(value: Any, path: Path) -> Iterator[tuple[Path, Any]]:
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _leaves(item, (*path, name))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            yield from _leaves(item, (*path, i))
    else:
        yield path, value


def _masked_leaves(current: dict[str, Any], shown: dict[str, Any], path: Path = ()) -> Iterator[tuple[Path, str]]:
    """``(path, mask)`` for each stored value that is shown masked."""
    root = _at(current, path)[1] if path else current
    for leaf_path, leaf in _leaves(root, path):
        found, mask = _at(shown, leaf_path)
        if found and mask != leaf:
            yield leaf_path, mask


def _restore(value: Any, path: Path, current: dict, shown: dict, restored_at: list[Path]) -> Any:
    """``value`` with each mask sent back at the place it was shown swapped for the stored value."""
    if isinstance(value, dict):
        return {name: _restore(item, (*path, name), current, shown, restored_at) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_restore(item, (*path, i), current, shown, restored_at) for i, item in enumerate(value)]
    found, stored = _at(current, path)
    if not found or isinstance(stored, (dict, list, tuple)) or not isinstance(value, str):
        return value
    mask = _at(shown, path)[1]
    if mask != stored and value == mask:
        restored_at.append(path)
        return stored
    return value


def _is_mask_at(view: dict, path: Path, leaf: Any) -> bool:
    """``leaf`` is a mask at ``path``: shaped like one, or, where ``view`` (config_display) masks it, holding one.

    So a mask with something before or after it (``https://hooks.slack.com/…a1b2/``,
    ``Bearer …a1b2,``) is a mask wherever a secret is shown masked, while a
    field shown in clear (``channel_name``) can still hold ``Alerts…``.
    """
    if not isinstance(leaf, str):
        return False
    if looks_like_mask(leaf):
        return True
    found, shown_as = _at(view, path)
    return holds_mask(leaf) and not (found and shown_as == leaf)


def _refuse_masks_left(
    sent: dict, current: dict, shown: dict, restored_at: list[Path], channel_type: str | None,
) -> None:
    """A mask left in what the edit sent wasn't restored: it was copied from another place, or is out of date.

    Text shaped like a mask, holding one where it would be shown masked, or
    equal to a stored secret's mask, is kept only when it is the stored text at
    that same place.
    """
    masks = {mask for _, mask in _masked_leaves(current, shown)}
    restored = set(restored_at)
    view = _mask_values(sent, channel_type)
    for path, leaf in _leaves(sent, ()):
        if path in restored or not isinstance(leaf, str) or not (leaf in masks or _is_mask_at(view, path, leaf)):
            continue
        found, stored = _at(current, path)
        if found and stored == leaf:  # saved as this text at this place already: nothing moves
            continue
        reason = MaskedSecretError.MOVED if leaf in masks else MaskedSecretError.STALE
        raise MaskedSecretError(_field(path), reason)


def _same_destination(before: Any, after: Any) -> bool:
    """Equal, or the same number or text either way (a form sends the port 587 back as "587"; spaces around it mean nothing)."""
    if before == after:
        return True
    texts = (str, int, float)
    return (
        isinstance(before, texts) and isinstance(after, texts)
        and not isinstance(before, bool) and not isinstance(after, bool)
        and str(before).strip() == str(after).strip()
    )


def _refuse_secrets_for_new_destination(
    current: dict, shown: dict, result: dict, sent_keys: set[str], restored_at: list[Path],
    channel_type: str | None,
) -> None:
    """When a destination changes, no stored secret is carried over: it has to be typed again.

    The destinations are the keys ``channel_type``'s dispatcher sends to. Null
    and a missing key are the same: the dispatcher's default, or none. Email's
    dispatcher sends to localhost:587 when smtp_host or smtp_port is missing,
    null or empty, so removing a mail server other than that is a new
    destination. Turning email's TLS off (``use_tls`` from on, the default, to
    a false value, as ``uses_tls`` reads it) is one too: the login would go in
    clear. So is turning its certificate check off (``verify_ssl`` to false, as
    ``verifies_tls`` reads it): the login would go to whoever answers. Any other destination removed is no new destination; one set again
    later is. Every stored secret kept, by leaving its key out or sending its
    mask back, is carried, whatever it holds (a URL too); only the new
    destination's own value isn't. Linear in the size of the config.
    """
    destinations = DISPATCHER_DESTINATIONS.get(channel_type or "", DESTINATION_KEYS)
    defaults = DISPATCHER_DEFAULTS.get(channel_type or "", {})

    def where(config: dict, key: str) -> Any:
        value = config.get(key)
        return (value or defaults[key]) if key in defaults else value  # as the dispatcher reads it

    changed = {
        key for key in (*current, *result)
        if key.lower() in destinations and where(result, key) is not None
        and not _same_destination(where(current, key), where(result, key))
    }
    if channel_type == "email" and uses_tls(current) and not uses_tls(result):
        changed.add(TLS_KEY)  # not where() above: it would read False as missing, so as on
    if channel_type == "email" and verifies_tls(current) and not verifies_tls(result):
        changed.add(VERIFY_TLS_KEY)
    if not changed:
        return
    restored_under: dict[str | int, Path] = {}  # the first restored path under each top-level key
    for path in restored_at:
        restored_under.setdefault(path[0], path)
    for key, value in result.items():
        if key in changed and not isinstance(value, (dict, list, tuple)):
            continue  # the new destination itself, not a secret sent to it
        if key in sent_keys:  # sent: only what was restored from a mask is carried over
            carried = restored_under.get(key)
        else:  # left out: every stored secret under it is carried over
            carried = next((path for path, _ in _masked_leaves(current, shown, (key,))), None)
        if carried is not None:
            raise DestinationChangedError(_field(carried))


def _refuse_restored_secrets_shown(
    result: dict, shown: dict, restored_at: list[Path], channel_type: str | None,
) -> None:
    """A secret kept from its mask must be shown after the edit exactly as the mask that was sent back.

    Whether and how a value is shown can depend on what is around it (a list
    under a known key, a headers map that can now be read, a number read as a
    header's text): the person never saw more than that mask.
    """
    if not restored_at:
        return
    view = _mask_values(result, channel_type)
    for path in restored_at:
        found, shown_now = _at(view, path)
        if not found or shown_now != _at(shown, path)[1]:
            raise MaskedSecretError(_field(path), MaskedSecretError.SHOWN)


def _field(path: Path, *, hide_keys: bool = True) -> str:
    """``("headers", "Authorization")`` -> ``headers.Authorization``; positions as ``[0]``.

    A key config_display shows masked is named by that mask, unless ``hide_keys`` is False.
    """
    text = ""
    for i, part in enumerate(path):
        if isinstance(part, int):
            text += f"[{part}]"
            continue
        name = part if not hide_keys or _key_shown(path[:i], part) else mask_secret(str(part))
        text += f".{name}" if text else str(name)
    return text
