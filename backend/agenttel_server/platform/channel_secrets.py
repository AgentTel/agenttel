"""Secrets in notification channel config: shown masked, kept only where they were saved.

Deny by default. A channel's config is shown in clear only where it is known to
hold no secret: a few top-level keys (``CLEAR_KEYS``: the Slack channel, email
recipients, the SMTP host, ...) and the values of a few headers
(``SAFE_HEADERS``). Every other value, at any depth and of any type, is masked:
URLs as the registrable part of their host plus the last 4 characters
(``example.com/…a1b2``; a few well-known shared hosts such as
``hooks.slack.com`` whole), other text as its last 4 (``…a1b2``) or just ``…``.

Headers are kept in one form. A top-level key whose name ends with ``headers``
is saved, shown, edited and sent as a map ``{header_name: text}``; a list of
``[name, value]`` pairs or of ``{name, value}`` entries is turned into that map.

An edit (``apply_config_edit``) can send a mask back exactly as it was shown,
at the same place, to keep the stored secret: the form never had the real
value. A mask is never restored anywhere else, never where the edit would show
it, and never saved as a value: a copied or out-of-date mask is refused. When
the place the channel's dispatcher sends to changes, every stored secret has
to be typed again so it can't be sent somewhere new.
"""

from __future__ import annotations

import contextlib
import ipaddress
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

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
}
# Where a dispatcher sends when the key is missing or null: email goes to localhost:587.
DISPATCHER_DEFAULTS: dict[str, dict[str, Any]] = {
    "email": {"smtp_host": "localhost", "smtp_port": 587},
}
# For any other channel type: every name a destination goes by.
DESTINATION_KEYS = frozenset({"url", "webhook_url", "endpoint", "host", "smtp_host", "smtp_port"})

# Hosts many senders share, shown whole. Any other host may itself be the
# capability (``eo1a2b3c4d5e6f.m.pipedream.net``), so only its registrable part
# is shown.
SHARED_HOSTS = frozenset({
    "hooks.slack.com", "outlook.office.com", "discord.com", "api.pagerduty.com", "events.pagerduty.com",
})
# Public suffixes of two labels: the registrable part is the last three labels.
_TWO_LABEL_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "ltd.uk", "plc.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "co.nz", "net.nz", "org.nz",
    "co.jp", "ne.jp", "or.jp", "co.kr", "co.in", "net.in", "org.in", "co.za", "co.il",
    "com.br", "com.cn", "com.hk", "com.mx", "com.sg", "com.tw", "com.tr", "com.ar",
})

# What a mask looks like: "…", "…a1b2", or "example.com/…a1b2".
_MASK_SHAPE = re.compile(r"(?:[^\s/]+/)?…\S{0,4}")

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


def mask_secret(value: str) -> str:
    """``https://hooks.slack.com/services/T0/B0/xyza1b2`` -> ``hooks.slack.com/…a1b2``.

    A URL keeps the part of its host ``display_host`` shows; any value keeps its
    last 4 characters when it is long enough that they give little away, so a
    person can tell two secrets apart.
    """
    host = url_host(value)
    if host is not None:
        text = value.strip()
        netloc = urlsplit(text).netloc
        at = text.find(netloc, text.find("//") + 2)
        rest = text[at + len(netloc):] if at >= 0 else ""  # the path, query and fragment
        tail = rest[-4:] if len(rest.strip("/")) > 8 else ""
        return f"{display_host(host)}/{MASK}{tail}"
    tail = value[-4:] if len(value) >= 12 else ""
    return f"{MASK}{tail}"


def looks_like_mask(value: object) -> bool:
    """``…``, ``…a1b2`` or ``example.com/…a1b2``: text shaped like a mask, never a real value."""
    return isinstance(value, str) and _MASK_SHAPE.fullmatch(value) is not None


# ---------------------------------------------------------------------------
# Headers: one form
# ---------------------------------------------------------------------------

_HEADER_FORMS = (
    "must be a map of header names to values, a list of [name, value] pairs, "
    "or a list of {name, value} entries"
)


def normalize_headers(value: Any, field: str = "headers") -> dict[str, str]:
    """Headers as a map ``{name: text}``, from any of the forms a config may hold.

    A map of names to values, a list of ``[name, value]`` pairs, or a list of
    ``{"name" or "key": name, "value": value}`` entries (field names in any
    case). Numbers and flags become text. Anything else, a missing or repeated
    name (names ignore case), or a value that is a list or an object, raises
    ``InvalidHeadersError``. ``None`` is no headers.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        pairs = [(name, item, f"{field}.{name}") for name, item in value.items()]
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
        if name.lower() in seen:
            raise InvalidHeadersError(where, f"{field}: {name} is given twice (header names ignore case)")
        seen.add(name.lower())
        headers[name] = _header_text(item, f"{field}.{name}")
    return headers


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


def normalize_config(config: dict[str, Any]) -> dict[str, Any]:
    """``config`` with every headers key as a map; raises ``InvalidHeadersError``. Used on every write."""
    return {
        key: normalize_headers(value, key) if is_headers_key(key) else value
        for key, value in config.items()
    }


def new_config(config: dict[str, Any]) -> dict[str, Any]:
    """A new channel's config to save: headers as maps, and no mask in place of a value.

    A config copied from another channel's ``config_display`` holds masks, not
    secrets: raises ``MaskedSecretError`` for the first one, and
    ``InvalidHeadersError`` for headers that can't be read.
    """
    config = normalize_config(config)
    for path, leaf in _leaves(config, ()):
        if looks_like_mask(leaf):
            raise MaskedSecretError(_field(path), MaskedSecretError.NOT_SAVED)
    return config


def _readable(config: dict[str, Any]) -> dict[str, Any]:
    """A stored config with its headers as maps where they can be read; other shapes stay as stored.

    Configs saved before headers had one form may hold other shapes. Those that
    can't be read as headers are shown fully masked and never sent.
    """
    readable = {}
    for key, value in config.items():
        readable[key] = value
        if is_headers_key(key):
            with contextlib.suppress(InvalidHeadersError):
                readable[key] = normalize_headers(value, key)
    return readable


# ---------------------------------------------------------------------------
# Display: deny by default
# ---------------------------------------------------------------------------


def mask_config(config: dict[str, Any], channel_type: str | None = None) -> dict[str, Any]:
    """A copy of a channel config safe to show: only known non-secret values in clear.

    ``channel_type`` decides whether ``username`` is a name (Slack) or a login.
    """
    shown: dict[str, Any] = {}
    for key, value in _readable(config).items():
        if is_headers_key(key) and isinstance(value, dict) and _is_header_map(value):
            shown[key] = {
                name: text if name.lower() in SAFE_HEADERS else mask_secret(text)
                for name, text in value.items()
            }
        elif _is_clear(key, value, channel_type):
            shown[key] = _show_clear(value)
        else:
            shown[key] = _mask_all(value)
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


def _mask_all(value: Any) -> Any:
    """Every leaf masked: text as ``mask_secret``, numbers and flags as ``…``; None stays None."""
    if value is None:
        return None
    if isinstance(value, dict):
        return {name: _mask_all(item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_all(item) for item in value]
    if isinstance(value, str):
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
    headers map or a nested object too). Otherwise (``PATCH
    /api/notification-channels/{id}``) ``update`` replaces ``stored``.

    A value sent back exactly as it was shown, at the same place (same key,
    same header, same position), where it was shown masked, keeps the stored
    value. Raises ``MaskedSecretError`` when any other text shaped like a mask
    is sent (copied from another place, or out of date) unless it is the stored
    text at that place, or when a kept secret would be shown after the edit;
    ``DestinationChangedError`` when the place ``channel_type``'s dispatcher
    sends to changes and a stored secret would go with it (``None``: every
    destination name counts); ``InvalidHeadersError`` for headers that can't be
    read.
    """
    sent = {key: value for key, value in update.items() if not (partial and value is None)}
    sent = normalize_config(sent)
    current = _readable(stored)
    shown = mask_config(current, channel_type)

    restored_at: list[Path] = []
    sent = {key: _restore(value, (key,), current, shown, restored_at) for key, value in sent.items()}
    _refuse_masks_left(sent, current, shown, restored_at)

    if partial:
        result = {key: value for key, value in current.items() if update.get(key, ...) is not None}
        result.update(sent)
    else:
        result = sent

    _refuse_secrets_for_new_destination(current, shown, result, set(sent), restored_at, channel_type)
    _refuse_restored_secrets_shown(result, current, restored_at, channel_type)
    return result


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


def _refuse_masks_left(sent: dict, current: dict, shown: dict, restored_at: list[Path]) -> None:
    """A mask left in what the edit sent wasn't restored: it was copied from another place, or is out of date.

    Text shaped like a mask, or equal to a stored secret's mask, is kept only
    when it is the stored text at that same place.
    """
    masks = {mask for _, mask in _masked_leaves(current, shown)}
    restored = set(restored_at)
    for path, leaf in _leaves(sent, ()):
        if path in restored or not isinstance(leaf, str) or not (leaf in masks or looks_like_mask(leaf)):
            continue
        found, stored = _at(current, path)
        if found and stored == leaf:  # saved as this text at this place already: nothing moves
            continue
        reason = MaskedSecretError.MOVED if leaf in masks else MaskedSecretError.STALE
        raise MaskedSecretError(_field(path), reason)


def _same_destination(before: Any, after: Any) -> bool:
    """Equal, or the same number or text either way (a form sends the port 587 back as "587")."""
    if before == after:
        return True
    texts = (str, int, float)
    return (
        isinstance(before, texts) and isinstance(after, texts)
        and not isinstance(before, bool) and not isinstance(after, bool)
        and str(before) == str(after)
    )


def _refuse_secrets_for_new_destination(
    current: dict, shown: dict, result: dict, sent_keys: set[str], restored_at: list[Path],
    channel_type: str | None,
) -> None:
    """When a destination changes, no stored secret is carried over: it has to be typed again.

    The destinations are the keys ``channel_type``'s dispatcher sends to. Null
    and a missing key are the same: the dispatcher's default (email's
    localhost:587), or none. A destination removed is no new destination; one
    set again later is. Every stored secret kept, by leaving its key out or
    sending its mask back, is carried, whatever it holds (a URL too); only the
    new destination's own value isn't.
    """
    destinations = DISPATCHER_DESTINATIONS.get(channel_type or "", DESTINATION_KEYS)
    defaults = DISPATCHER_DEFAULTS.get(channel_type or "", {})

    def where(config: dict, key: str) -> Any:
        value = config.get(key)
        return defaults.get(key) if value is None else value

    changed = {
        key for key in (*current, *result)
        if key.lower() in destinations and where(result, key) is not None
        and not _same_destination(where(current, key), where(result, key))
    }
    if not changed:
        return
    for key, value in result.items():
        if key in changed and not isinstance(value, (dict, list, tuple)):
            continue  # the new destination itself, not a secret sent to it
        if key in sent_keys:  # sent: only what was restored from a mask is carried over
            carried = [path for path in restored_at if path[0] == key]
        else:  # left out: every stored secret under it is carried over
            carried = [path for path, _ in _masked_leaves(current, shown, (key,))]
        if carried:
            raise DestinationChangedError(_field(carried[0]))


def _refuse_restored_secrets_shown(
    result: dict, current: dict, restored_at: list[Path], channel_type: str | None,
) -> None:
    """A secret kept from its mask must still be masked after the edit.

    Whether a value is shown can depend on what is around it (a list under a
    known key, a headers map that can now be read): the person never saw it.
    """
    if not restored_at:
        return
    view = mask_config(result, channel_type)
    for path in restored_at:
        found, shown_now = _at(view, path)
        if not found or shown_now == _at(current, path)[1]:
            raise MaskedSecretError(_field(path), MaskedSecretError.SHOWN)


def _field(path: Path) -> str:
    """``("headers", "Authorization")`` -> ``headers.Authorization``; positions as ``[0]``."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text
