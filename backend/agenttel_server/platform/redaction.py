"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret,
                                                                       password, Authorization, cookie, ... at
                                                                       any depth, whatever the case)
    text that reads as a login ("Bearer …", "Basic …") ──▶ "[redacted]"
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py).
"""

from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "[redacted]"
TOO_DEEP = "[too deep]"
_MAX_DEPTH = 32

# A key holding one of these, letters and digits only (so ``api-key``, ``apiKey`` and ``API_KEY`` alike)
_SECRET_WORDS = (
    "token", "secret", "password", "passwd", "passphrase", "authorization", "cookie", "credential",
    "apikey", "privatekey", "accesskey", "signature", "bearer",
)
# A key with one of these as a whole word of it (``auth_header``, ``X-Auth``, ``signing_key``)
_SECRET_PARTS = frozenset({"key", "keys", "pwd", "pin", "auth", "sid", "session", "otp", "jwt", "sig"})
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_LOGIN_TEXT = re.compile(r"^\s*(bearer|basic|token)\s+\S", re.IGNORECASE)


def is_secret_key(name: object) -> bool:
    """Whether a value under this key is taken for a secret."""
    text = str(name)
    compact = re.sub(r"[^a-z0-9]", "", text.lower())
    if any(word in compact for word in _SECRET_WORDS):
        return True
    return any(part in _SECRET_PARTS for part in re.split(r"[^a-z0-9]+", _CAMEL.sub(r"\1_\2", text).lower()))


def redact(value: Any, _depth: int = 0) -> Any:
    """``value`` with every secret-looking value replaced, at any depth. The original is untouched."""
    if _depth > _MAX_DEPTH:
        return TOO_DEEP
    if isinstance(value, dict):
        return {
            key: REDACTED if is_secret_key(key) and item is not None else redact(item, _depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, _depth + 1) for item in value]
    if isinstance(value, str) and _LOGIN_TEXT.match(value):
        return REDACTED
    return value


def capped(value: Any, max_bytes: int) -> Any:
    """``value`` when its JSON is at most ``max_bytes``; else what says it was cut, with that much of it."""
    text = json.dumps(value, default=str, ensure_ascii=False)
    size = len(text.encode("utf-8"))
    if size <= max_bytes:
        return value
    preview = text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return {"truncated": True, "bytes": size, "preview": preview}


def stored(value: Any, max_bytes: int) -> Any:
    """What's kept of ``value``: redacted, then capped."""
    return capped(redact(value), max_bytes)
