"""Secrets in notification channel config: masked for display, kept when a form sends the mask back.

A Slack or webhook URL is a credential (anyone holding it can post to the
channel), and so are tokens, passwords, keys and a URL carrying a user or a
query string. So is every custom header a webhook sends (X-Honeycomb-Team,
Cookie, X-Sentry-Auth, ...), whatever it is called, except a few known-safe
ones such as Content-Type. The API returns those values masked, as host plus
the last 4 characters (``hooks.slack.com/…a1b2``), and never the stored value.

Headers can be a map (``{"X-Api-Key": "..."}``), a list of ``[name, value]``
pairs, or a list of ``{"name": ..., "value": ...}`` entries; the names stay
visible, the values are masked.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

MASK = "…"

# Key names that hold a secret (besides any http(s) URL value): anything naming a
# URL, token, password, secret, key or credential (webhook_url, url, auth_token,
# integration_key, password, secret, Authorization and X-Api-Key headers, ...).
_SECRET_KEY_PARTS = ("url", "token", "password", "secret", "key", "authorization", "credential")

# The only headers whose values are shown. Every other value under a headers key
# is a secret: a receiver can take its credential in any header it likes.
SAFE_HEADERS = frozenset({"content-type", "accept", "user-agent"})

# A header given as an entry: {"name": "X-Api-Key", "value": "..."} (or "key").
_HEADER_NAME_FIELDS = ("name", "key")


def is_secret_key(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _SECRET_KEY_PARTS)


def is_headers_key(name: str) -> bool:
    """``headers``, ``custom_headers``, ``extra_headers``, ...: every value under it is a header."""
    return name.lower().endswith("headers")


def is_secret(name: str, value: object) -> bool:
    """A non-empty string under a secret-like key, or a URL that is a credential.

    Any http(s) URL is one (webhooks are credentials), and so is a URL of any
    scheme that carries a user, a password or a query string
    (``amqp://user:pass@mq/``, ``smtp://...?password=...``).
    """
    if not isinstance(value, str) or not value:
        return False
    return is_secret_key(name) or url_host(value) is not None or _url_with_credentials(value)


def url_host(value: str) -> str | None:
    """The host of an http(s) URL, or None when it isn't one."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname


def _url_with_credentials(value: str) -> bool:
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return bool(parts.scheme and parts.netloc and (parts.username or parts.password or parts.query))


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


@dataclass(frozen=True)
class _Where:
    """Where a value sits in a config: under which key, and under which header inside headers."""

    key: str = ""
    in_headers: bool = False
    header: str | None = None  # the header this value belongs to, once known

    def child(self, name: str) -> _Where:
        """The place of ``name``'s value in a dict at this place."""
        if self.in_headers:
            return _Where(self.key, True, self.header if self.header is not None else name)
        if is_headers_key(name):
            return _Where(name, True)
        return _Where(name)

    def under(self, header: str) -> _Where:
        return _Where(self.key, True, header)


def _secret_at(where: _Where, value: object) -> bool:
    if where.in_headers:
        return isinstance(value, str) and bool(value) and (where.header or "").lower() not in SAFE_HEADERS
    return is_secret(where.key, value)


def _header_entry_name(value: dict, where: _Where) -> str | None:
    """The name field of a header entry (``{"name": "X-Api-Key", "value": ...}``), or None."""
    if not where.in_headers or where.header is not None or "value" not in value:
        return None
    return next((f for f in _HEADER_NAME_FIELDS if isinstance(value.get(f), str)), None)


def _is_header_pair(value: object, where: _Where) -> bool:
    """``["X-Api-Key", "..."]`` in a list of headers."""
    return (
        where.in_headers and where.header is None and isinstance(value, (list, tuple))
        and len(value) == 2 and isinstance(value[0], str)
    )


def mask_config(config: dict[str, Any]) -> dict[str, Any]:
    """A copy of a channel config with every secret value masked (nested dicts and lists too)."""
    return _mask(config, _Where())


def _mask(value: Any, where: _Where) -> Any:
    if isinstance(value, dict):
        name_field = _header_entry_name(value, where)
        if name_field is not None:
            header = value[name_field]
            return {f: v if f == name_field else _mask(v, where.under(header)) for f, v in value.items()}
        return {name: _mask(item, where.child(name)) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask_item(item, where) for item in value]
    return mask_secret(value) if _secret_at(where, value) else value


def _mask_item(item: Any, where: _Where) -> Any:
    if _is_header_pair(item, where):
        return [item[0], _mask(item[1], where.under(item[0]))]
    return _mask(item, where)


class MaskedSecretError(ValueError):
    """An edit sent a secret's mask under a name the secret wasn't saved under.

    A mask is kept only at its own place: moving it would put the secret wherever
    the edit says, and some places show their value in clear. The person has to
    type the full value under the new name.
    """

    def __init__(self, field: str) -> None:
        super().__init__(f"Enter the full value for {field}: a saved secret stays under the name it was saved with")
        self.field = field


def merge_config_update(stored: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """The config to save when an edit sends ``update`` over ``stored``.

    A field the update omits keeps its stored value, and a secret sent back
    exactly as it was shown (its mask), at the same place, keeps the stored
    secret: the form never had the real value. Anything else replaces the stored
    value. A mask sent anywhere else raises ``MaskedSecretError``.
    """
    return _refuse_moved_masks(stored, _restore(stored, update, _Where(), keep_omitted=True))


def restore_masked_secrets(stored: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """The config to save when an edit sends the whole config: ``update`` replaces ``stored``.

    A field the update leaves out is removed; a secret sent back exactly as it
    was shown (its mask), at the same place, keeps the stored secret. A mask sent
    anywhere else (a renamed field) raises ``MaskedSecretError``.
    """
    return _refuse_moved_masks(stored, _restore(stored, update, _Where(), keep_omitted=False))


def _refuse_moved_masks(stored: dict[str, Any], saved: dict[str, Any]) -> dict[str, Any]:
    """``saved``, unless a mask of a stored secret is still in it (it wasn't sent back at its place)."""
    masks = set(_shown_masks(stored, mask_config(stored)))
    for field, value in _leaves(saved, ""):
        if value in masks:
            raise MaskedSecretError(field)
    return saved


def _shown_masks(stored: Any, shown: Any) -> Iterator[str]:
    """Each mask a secret in ``stored`` is shown as (``shown`` is ``mask_config(stored)``)."""
    if isinstance(stored, dict) and isinstance(shown, dict):
        for name, item in stored.items():
            yield from _shown_masks(item, shown.get(name))
    elif isinstance(stored, (list, tuple)) and isinstance(shown, list):
        for item, shown_item in zip(stored, shown):
            yield from _shown_masks(item, shown_item)
    elif isinstance(shown, str) and shown != stored:
        yield shown


def _leaves(value: Any, path: str) -> Iterator[tuple[str, Any]]:
    """Every scalar in a config with its path (``headers.X-Api-Key``, ``extra_headers[0][1]``)."""
    if isinstance(value, dict):
        for name, item in value.items():
            yield from _leaves(item, f"{path}.{name}" if path else str(name))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            yield from _leaves(item, f"{path}[{i}]")
    else:
        yield path, value


def _restore(current: Any, value: Any, where: _Where, *, keep_omitted: bool) -> Any:
    """``value`` with each mask of a secret in ``current`` (at the same place) swapped back for the secret."""
    if isinstance(value, dict) and isinstance(current, dict):
        return _restore_dict(current, value, where, keep_omitted=keep_omitted)
    if isinstance(value, list) and isinstance(current, (list, tuple)):
        return _restore_list(current, value, where, keep_omitted=keep_omitted)
    if _secret_at(where, current) and value == mask_secret(current):
        return current
    return value


def _field_place(config: dict, name_field: str | None, name: str, where: _Where) -> _Where:
    """Where ``config[name]`` sits: under its header in a header entry, otherwise under ``name``."""
    return where.under(config[name_field]) if name_field is not None else where.child(name)


def _restore_dict(current: dict, value: dict, where: _Where, *, keep_omitted: bool) -> dict:
    name_field = _header_entry_name(value, where)
    restored = dict(current) if keep_omitted else {}
    for name, item in value.items():
        if name == name_field or name not in current:
            restored[name] = item
        else:
            place = _field_place(value, name_field, name, where)
            restored[name] = _restore(current[name], item, place, keep_omitted=keep_omitted)
    return restored


def _restore_list(current: list | tuple, value: list, where: _Where, *, keep_omitted: bool) -> list:
    unused = list(range(len(current)))
    restored = []
    for i, item in enumerate(value):
        # An item sent back exactly as shown is the stored item, wherever it now sits.
        candidates = ([i] if i in unused else []) + [j for j in unused if j != i]
        same = next((j for j in candidates if _mask_item(current[j], where) == item), None)
        if same is not None:
            unused.remove(same)
            restored.append(current[same])
        elif i in unused and _is_header_pair(item, where) and _is_header_pair(current[i], where):
            value_place = where.under(item[0])
            restored.append([item[0], _restore(current[i][1], item[1], value_place, keep_omitted=keep_omitted)])
        elif i in unused:  # an edited item: its unchanged secrets are still masks
            restored.append(_restore(current[i], item, where, keep_omitted=keep_omitted))
        else:
            restored.append(item)
    return restored
