"""Secrets in notification channel config: masked for display, kept when a form sends the mask back.

A Slack or webhook URL is a credential (anyone holding it can post to the
channel), and so are tokens, passwords and keys. The API returns those values
masked, as host plus the last 4 characters (``hooks.slack.com/…a1b2``), and
never the stored value.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

MASK = "…"

# Key names that hold a secret (besides any http(s) URL value): anything naming a
# URL, token, password, secret, key or credential (webhook_url, url, auth_token,
# integration_key, password, secret, Authorization and X-Api-Key headers, ...).
_SECRET_KEY_PARTS = ("url", "token", "password", "secret", "key", "authorization", "credential")


def is_secret_key(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _SECRET_KEY_PARTS)


def is_secret(name: str, value: object) -> bool:
    """A non-empty string under a secret-like key, or any http(s) URL (webhooks are credentials)."""
    if not isinstance(value, str) or not value:
        return False
    return is_secret_key(name) or url_host(value) is not None


def url_host(value: str) -> str | None:
    """The host of an http(s) URL, or None when it isn't one."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return parts.hostname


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


def mask_config(config: dict[str, Any]) -> dict[str, Any]:
    """A copy of a channel config with every secret value masked (nested dicts too)."""
    masked: dict[str, Any] = {}
    for name, value in config.items():
        if isinstance(value, dict):
            masked[name] = mask_config(value)
        elif is_secret(name, value):
            masked[name] = mask_secret(value)
        else:
            masked[name] = value
    return masked


def merge_config_update(stored: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    """The config to save when an edit sends ``update`` over ``stored``.

    A field the update omits keeps its stored value, and a secret sent back
    exactly as it was shown (its mask) keeps the stored secret: the form never
    had the real value. Anything else replaces the stored value.
    """
    merged = dict(stored)
    for name, value in update.items():
        current = stored.get(name)
        if isinstance(value, dict) and isinstance(current, dict):
            merged[name] = merge_config_update(current, value)
        elif is_secret(name, current) and value == mask_secret(current):  # type: ignore[arg-type]
            merged[name] = current
        else:
            merged[name] = value
    return merged
