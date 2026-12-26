"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret,
                                                                       db_pass, password, Authorization, cookie,
                                                                       ... at any depth, whatever the case)
    a name/value pair whose name looks like one ──▶ its value redacted, its name kept
                                                     ({"Name": "Authorization", "Value": "…"}, or key/header/field)
    a two-item list that is one ──▶ its value redacted (["Authorization", "Bearer …"])
    a flag in an argument list ──▶ its value redacted ("--password", "x" and "--token=x")
    text ──▶ JSON in it parsed, redacted and written back; else, wherever they are in it:
               a header line ("Authorization: …", "Cookie: …") ──▶ its value redacted
               a header in a command (-H 'X-Api-Key: …') ──▶ its value redacted
               NAME=value (env entries, libpq DSNs, --password=x) ──▶ the value redacted, to the end
                                                     of its quotes, or else to the next whitespace
               Bearer and a token-shaped value, Basic and a base64-shaped one ──▶ redacted anywhere
               Bearer or Basic and a credential ──▶ the credential redacted, in an Authorization
                                                     context, or when that's all the text is
               "token" and what looks like a credential ──▶ the credential redacted
               a URL's or DSN's login (user:password@, token@) ──▶ redacted, the user kept
               a query parameter that looks like a secret (?api_key=…, &token=…) ──▶ its value redacted
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py). Patterns can't find every shape, so it isn't what keeps a value
from a viewer, who sees no value at all (api/shown_to.py). Words stay words: "basic monitoring", "The token
expired." and a key such as ``pass_through`` are kept; a key holding "password" or "passwd" anywhere is not.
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
# "pass" names one only as a key's last word (``pass``, ``db_pass``), not as a verb (``pass_through``)
_PASS = "pass"
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")

# A name/value pair: the field naming it, and the one holding its value (whatever their case)
_PAIR_NAMES = ("name", "key", "header", "field", "param", "parameter")
_PAIR_VALUES = ("value", "val")
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")

# What a credential looks like: with a digit in it, or long. "expired." and "monitoring" aren't.
_CREDENTIAL = r"(?:(?=[A-Za-z0-9._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{8,}|[A-Za-z0-9._~+/=-]{24,})"
# After "Authorization" any credential goes, as it's one for certain
_LOGIN = re.compile(r"\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_WHOLE_LOGIN = re.compile(rf"^\s*(bearer|basic|token)(\s+){_CREDENTIAL}\s*$", re.IGNORECASE)
_AUTHORIZATION = re.compile(r"authori[sz]ation", re.IGNORECASE)
_TOKEN_LOGIN = re.compile(rf"\b(token)(\s+){_CREDENTIAL}", re.IGNORECASE)
_HEADER_LINE = re.compile(r"^([ \t]*)([A-Za-z0-9_-]+)([ \t]*:[ \t]*)(\S.*?)[ \t]*$", re.MULTILINE)
# A header in a command: quoted, its value runs to the quote; unquoted, to the next whitespace
_INLINE_HEADER = re.compile(
    r"""((?:-H|--header)(?:\s+|=))(?:(['"])([A-Za-z0-9_-]+)(\s*:\s*)([^'"\n]*)|()([A-Za-z0-9_-]+)(:\s*)(\S*))""",
)
# NAME=value: quoted, the value runs to the end of its quotes; else to the next whitespace, whatever it holds
# (; & ' "). Not a URL's query parameter, which _QUERY_PARAM reads.
_ASSIGNMENT = re.compile(
    r"""(?<![\w.?&;-])(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)=((?i:bearer|basic|token)\s+\S+|'[^']*'|"[^"]*"|\S+)""",
)
# Bearer and a token-shaped value, anywhere; Basic and a base64-shaped one (_base64_login), anywhere
_BEARER = re.compile(r"\b(bearer)(\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_BASIC = re.compile(r"\b(basic)(\s+)([A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])", re.IGNORECASE)
_URL_LOGIN = re.compile(r"\b([a-z][a-z0-9+.-]*://)([^\s/@?#]+)@", re.IGNORECASE)
_QUERY_PARAM = re.compile(r"([?&;])([^=&#\s;?]+)=([^&#\s;]*)")
_FLAG = re.compile(r"^-{1,2}([A-Za-z0-9][A-Za-z0-9_.-]*)(?:=(.*))?$", re.DOTALL)


def is_secret_key(name: object) -> bool:
    """Whether a value under this key is taken for a secret."""
    text = str(name).lstrip("-")
    compact = re.sub(r"[^a-z0-9]", "", text.lower())
    if any(word in compact for word in _SECRET_WORDS):
        return True
    parts = [part for part in re.split(r"[^a-z0-9]+", _CAMEL.sub(r"\1_\2", text).lower()) if part]
    if any(part in _SECRET_PARTS for part in parts):
        return True
    return bool(parts) and parts[-1] == _PASS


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
    by_case = {str(key).lower(): key for key in value}
    name_key = next((by_case[k] for k in _PAIR_NAMES if k in by_case and isinstance(value[by_case[k]], str)), None)
    value_key = next((by_case[k] for k in _PAIR_VALUES if k in by_case), None)
    if name_key is not None and value_key is not None:
        # {"Name": "Authorization", "Value": "…"}: the name is a name, and the secret is its value
        secret = is_secret_key(value[name_key])
        return {
            key: (REDACTED if item is not None else None) if key == value_key and secret
            else item if key == name_key
            else _redact_item(key, item, depth)
            for key, item in value.items()
        }
    return {key: _redact_item(key, item, depth) for key, item in value.items()}


def _redact_item(key: object, item: Any, depth: int) -> Any:
    if is_secret_key(key) and item is not None:
        return REDACTED
    return redact(item, depth + 1)


def _redact_list(items: list, depth: int) -> list:
    """Each item redacted; a two-item header (["Authorization", "…"]) and, in an argument list, a flag that looks
    like a secret have their value redacted too."""
    if (
        len(items) == 2 and all(isinstance(item, str) for item in items)
        and _NAME.match(items[0]) and not items[0].startswith("-") and is_secret_key(items[0])
    ):
        return [items[0], REDACTED]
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
    if _WHOLE_LOGIN.match(text):
        return _WHOLE_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text.strip())
    text = _URL_LOGIN.sub(_url_login, text)
    text = _QUERY_PARAM.sub(lambda m: f"{m[1]}{m[2]}={REDACTED}" if is_secret_key(m[2]) and m[3] else m[0], text)
    text = _INLINE_HEADER.sub(_inline_header, text)
    text = _HEADER_LINE.sub(lambda m: f"{m[1]}{m[2]}{m[3]}{REDACTED}" if is_secret_key(m[2]) else m[0], text)
    text = _ASSIGNMENT.sub(lambda m: f"{m[1]}={REDACTED}" if is_secret_key(m[1]) else m[0], text)
    text = "".join(_authorized_logins(line) for line in text.splitlines(keepends=True))
    text = _BEARER.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)
    text = _BASIC.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _base64_shaped(m[3]) else m[0], text)
    return _TOKEN_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)


def _inline_header(match: re.Match[str]) -> str:
    """-H 'X-Api-Key: …' or -H X-Api-Key:…: a secret header's value redacted, what's after it kept."""
    quoted = match[2] is not None
    flag, quote = match[1], match[2] if quoted else ""
    name, sep = (match[3], match[4]) if quoted else (match[7], match[8])
    if not is_secret_key(name):
        return match[0]
    return f"{flag}{quote}{name}{sep}{REDACTED}"


def _base64_shaped(value: str) -> bool:
    """What a Basic login looks like (base64 of user:password): whole groups of four, and not a word, as it holds a
    digit, + / or =, or a capital after its first letter. "monitoring" and "Settings" aren't."""
    if len(value) % 4:
        return False
    body = value.rstrip("=")
    return value != body or any(c.isdigit() or c in "+/" for c in body) or any(c.isupper() for c in body[1:])


def _authorized_logins(line: str) -> str:
    """A Bearer or Basic login after "Authorization" on its line: its credential redacted. Elsewhere they're words."""
    found = _AUTHORIZATION.search(line)
    if found is None:
        return line
    start = found.end()
    return line[:start] + _LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", line[start:])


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
