"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret, pass,
                                                                       password, Authorization, cookie, ... at
                                                                       any depth, whatever the case)
    a name/value pair whose name looks like one ──▶ its value redacted, its name kept
                                                     ({"name": "Authorization", "value": "…"}, or key/header/field)
    a flag in an argument list ──▶ its value redacted ("--password", "x" and "--token=x")
    text ──▶ JSON in it parsed, redacted and written back; else, wherever they are in it:
               a header line ("Authorization: …", "Cookie: …") ──▶ its value redacted
               a login ("Bearer …", "Basic …", "Token …") ──▶ the credential redacted
               a URL's or DSN's login (user:password@, token@) ──▶ redacted, the user kept
               a query parameter that looks like a secret (?api_key=…, &token=…) ──▶ its value redacted
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py). It errs on the side of hiding: a key that only looks like
a secret is hidden too.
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
# A key with one of these as a whole word of it (``auth_header``, ``X-Auth``, ``signing_key``, ``db_pass``)
_SECRET_PARTS = frozenset({"key", "keys", "pwd", "pass", "pin", "auth", "sid", "session", "otp", "jwt", "sig"})
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")

# A name/value pair: the field naming it, and the one holding its value
_PAIR_NAMES = ("name", "key", "header", "field", "param", "parameter")
_PAIR_VALUES = ("value", "val")

# Logins in text, wherever they are. A "Token …" needs a digit or a mark in it, so plain prose stays.
_LOGIN = re.compile(r"\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_TOKEN_LOGIN = re.compile(r"\b(token)(\s+)(?=[A-Za-z0-9._~+/=-]*[0-9._~+/=-])[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_HEADER_LINE = re.compile(r"^([ \t]*)([A-Za-z0-9_-]+)([ \t]*:[ \t]*)(\S.*?)[ \t]*$", re.MULTILINE)
_URL_LOGIN = re.compile(r"\b([a-z][a-z0-9+.-]*://)([^\s/@?#]+)@", re.IGNORECASE)
_QUERY_PARAM = re.compile(r"([?&;])([^=&#\s;?]+)=([^&#\s;]*)")
_FLAG = re.compile(r"^-{1,2}([A-Za-z0-9][A-Za-z0-9_.-]*)(?:=(.*))?$", re.DOTALL)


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
        return _redact_dict(value, _depth)
    if isinstance(value, (list, tuple)):
        return _redact_list(list(value), _depth)
    if isinstance(value, str):
        return _redact_text(value, _depth)
    return value


def _redact_dict(value: dict, depth: int) -> dict:
    pair_name = next((value[k] for k in _PAIR_NAMES if isinstance(value.get(k), str)), None)
    pair_value = next((k for k in _PAIR_VALUES if k in value), None)
    if pair_name is not None and pair_value is not None:
        # {"name": "Authorization", "value": "…"}: the name is a name, and the secret is its value
        secret = is_secret_key(pair_name)
        return {
            key: (REDACTED if item is not None else None) if key == pair_value and secret
            else item if key in _PAIR_NAMES and item == pair_name
            else _redact_item(key, item, depth)
            for key, item in value.items()
        }
    return {key: _redact_item(key, item, depth) for key, item in value.items()}


def _redact_item(key: object, item: Any, depth: int) -> Any:
    if is_secret_key(key) and item is not None:
        return REDACTED
    return redact(item, depth + 1)


def _redact_list(items: list, depth: int) -> list:
    """Each item redacted; in an argument list, a flag that looks like a secret has its value redacted too."""
    out: list = []
    hide_next = False
    for item in items:
        if hide_next and isinstance(item, str):
            out.append(REDACTED)
            hide_next = False
            continue
        hide_next = False
        flag = _FLAG.match(item) if isinstance(item, str) else None
        if flag and is_secret_key(flag.group(1)):
            if flag.group(2) is None:
                out.append(item)
                hide_next = True  # "--password", "x"
            else:
                out.append(item[: flag.start(2)] + REDACTED)  # "--token=x"
            continue
        out.append(redact(item, depth + 1))
    return out


def _redact_text(text: str, depth: int) -> str:
    stripped = text.strip()
    if stripped[:1] in ("{", "[") and stripped[-1:] in ("}", "]"):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            cleaned = redact(parsed, depth + 1)
            return text if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
    text = _URL_LOGIN.sub(_url_login, text)
    text = _QUERY_PARAM.sub(lambda m: f"{m[1]}{m[2]}={REDACTED}" if is_secret_key(m[2]) and m[3] else m[0], text)
    text = _HEADER_LINE.sub(lambda m: f"{m[1]}{m[2]}{m[3]}{REDACTED}" if is_secret_key(m[2]) else m[0], text)
    text = _LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)
    return _TOKEN_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)


def _url_login(match: re.Match[str]) -> str:
    """``scheme://user:password@`` keeps its user; ``scheme://token@`` keeps nothing of it."""
    scheme, login = match[1], match[2]
    user, has_password, _ = login.partition(":")
    return f"{scheme}{user}:{REDACTED}@" if has_password else f"{scheme}{REDACTED}@"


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
