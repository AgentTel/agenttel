"""Secrets in notification channel config: shown masked, kept only where they were saved.

Deny by default. A channel's config is shown in clear only where it is known to
hold no secret: a few top-level keys (``CLEAR_KEYS``: the Slack channel, email
recipients, the SMTP host, ...) and the values of a few headers
(``SAFE_HEADERS``). Every other value, at any depth and of any type, is masked:
URLs as host plus the last 4 characters (``hooks.slack.com/…a1b2``), other text
as its last 4 (``…a1b2``) or just ``…``.

Headers are kept in one form. A top-level key whose name ends with ``headers``
is saved, shown, edited and sent as a map ``{header_name: text}``; a list of
``[name, value]`` pairs or of ``{name, value}`` entries is turned into that map.

An edit (``apply_config_edit``) can send a mask back exactly as it was shown,
at the same place, to keep the stored secret: the form never had the real
value. A mask is never restored anywhere else, a copied mask is refused, and
when a destination (a URL or the mail server) changes, every stored secret has
to be typed again so it can't be sent somewhere new.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

MASK = "…"

# Top-level keys whose values hold no secret, from the dispatchers and the
# channel forms. Shown in clear when the value is text, a number, a flag or a
# list of those, unless it is a URL (a URL can carry a credential).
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

# Top-level keys naming where a channel sends. Any top-level key holding an
# http(s) URL is one too.
DESTINATION_KEYS = frozenset({"url", "webhook_url", "endpoint", "host", "smtp_host", "smtp_port"})

_SCALARS = (str, int, float, bool)
Path = tuple[str | int, ...]


class ChannelConfigError(ValueError):
    """A channel config that can't be saved; ``field`` is where, in plain words."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


class InvalidHeadersError(ChannelConfigError):
    """Headers that aren't a map of names to text, a list of pairs or a list of entries."""


class MaskedSecretError(ChannelConfigError):
    """An edit would keep a saved secret somewhere it wasn't saved, or send it somewhere new."""

    MOVED = "a saved secret stays under the name it was saved with"
    DESTINATION_CHANGED = "the destination changed"

    def __init__(self, field: str, reason: str = MOVED) -> None:
        super().__init__(field, f"Enter the full value for {field}: {reason}")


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

    A URL keeps its host; any value keeps its last 4 characters when it is long
    enough that they give little away, so a person can tell two secrets apart.
    """
    host = url_host(value)
    if host is not None:
        rest = value.strip().split(host, 1)[-1]
        tail = rest[-4:] if len(rest.strip("/")) > 8 else ""
        return f"{host}/{MASK}{tail}"
    tail = value[-4:] if len(value) >= 12 else ""
    return f"{MASK}{tail}"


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


def mask_config(config: dict[str, Any]) -> dict[str, Any]:
    """A copy of a channel config safe to show: only known non-secret values in clear."""
    shown: dict[str, Any] = {}
    for key, value in _readable(config).items():
        if is_headers_key(key) and isinstance(value, dict) and _is_header_map(value):
            shown[key] = {
                name: text if name.lower() in SAFE_HEADERS else mask_secret(text)
                for name, text in value.items()
            }
        elif key.lower() in CLEAR_KEYS and _is_clear_shape(value):
            shown[key] = _show_clear(value)
        else:
            shown[key] = _mask_all(value)
    return shown


def _is_header_map(value: dict) -> bool:
    return all(isinstance(name, str) and isinstance(text, str) for name, text in value.items())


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


def apply_config_edit(stored: dict[str, Any], update: dict[str, Any], *, partial: bool) -> dict[str, Any]:
    """The config to save when an edit sends ``update`` over ``stored``.

    ``partial`` (``PATCH /api/notifications/channels/{id}``) is a JSON Merge
    Patch of the top-level keys: a key sent as null is removed, a key left out
    keeps its stored value, a key sent replaces the stored value whole (a
    headers map or a nested object too). Otherwise (``PATCH
    /api/notification-channels/{id}``) ``update`` replaces ``stored``.

    A value sent back exactly as it was shown, at the same place (same key,
    same header, same position), where it was shown masked, keeps the stored
    value. Raises ``MaskedSecretError`` when a mask is sent anywhere else, or
    when a destination changes and a stored secret would be carried over to it;
    raises ``InvalidHeadersError`` for headers that can't be read.
    """
    sent = {key: value for key, value in update.items() if not (partial and value is None)}
    sent = normalize_config(sent)
    current = _readable(stored)
    shown = mask_config(current)

    restored_at: list[Path] = []
    sent = {key: _restore(value, (key,), current, shown, restored_at) for key, value in sent.items()}
    _refuse_copied_masks(sent, current, shown, restored_at)

    if partial:
        result = {key: value for key, value in current.items() if update.get(key, ...) is not None}
        result.update(sent)
    else:
        result = sent

    _refuse_secrets_for_new_destination(current, shown, result, set(sent), restored_at)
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


def _refuse_copied_masks(sent: dict, current: dict, shown: dict, restored_at: list[Path]) -> None:
    """A mask left in what the edit sent is a secret's mask copied to another place: refuse it."""
    masks = {mask for _, mask in _masked_leaves(current, shown)}
    restored = set(restored_at)
    for path, leaf in _leaves(sent, ()):
        if path in restored or not isinstance(leaf, str) or leaf not in masks:
            continue
        found, stored = _at(current, path)
        if found and stored == leaf:  # saved as this text at this place already: nothing moves
            continue
        raise MaskedSecretError(_field(path))


def _refuse_secrets_for_new_destination(
    current: dict, shown: dict, result: dict, sent_keys: set[str], restored_at: list[Path],
) -> None:
    """When a destination changes, no stored secret is carried over: it has to be typed again."""
    destinations = {
        key for key in (*current, *result)
        if key.lower() in DESTINATION_KEYS or _is_http_url(current.get(key)) or _is_http_url(result.get(key))
    }
    if all(current.get(key, ...) == result.get(key, ...) for key in destinations):
        return
    for key, value in result.items():
        if key in destinations and not isinstance(value, (dict, list, tuple)):
            continue  # the destination itself, not a secret sent to it
        if key in sent_keys:  # sent: only what was restored from a mask is carried over
            carried = [path for path in restored_at if path[0] == key]
        else:  # left out: every stored secret under it is carried over
            carried = [path for path, _ in _masked_leaves(current, shown, (key,))]
        if carried:
            raise MaskedSecretError(_field(carried[0]), MaskedSecretError.DESTINATION_CHANGED)


def _field(path: Path) -> str:
    """``("headers", "Authorization")`` -> ``headers.Authorization``; positions as ``[0]``."""
    text = ""
    for part in path:
        if isinstance(part, int):
            text += f"[{part}]"
        else:
            text += f".{part}" if text else str(part)
    return text
