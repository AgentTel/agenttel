"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret,
                                                                       db_pass, password, Authorization, cookie,
                                                                       ... at any depth, whatever the case)
    a name/value pair whose name looks like one ──▶ its value redacted, its name kept
                                                     ({"Name": "Authorization", "Value": "…"}, or key/header/field)
    a two-item list that is one ──▶ its value redacted (["Authorization", "Bearer …"])
    a flag in an argument list ──▶ its value redacted ("--password", "x" and "--token=x")
    bytes ──▶ read as text
    text ──▶ JSON in it parsed, redacted and written back; else, wherever they are in it:
               a URL's or DSN's login (user:password@, token@) ──▶ redacted, the user kept
               a query parameter that looks like a secret (?api_key=…, &token=…) ──▶ its value redacted
               a quoted header in a command (-H 'X-Api-Key: …') ──▶ its value redacted, to its quote
               a header line ("Authorization: …", "password: …") ──▶ the rest of its line redacted
               a secret-named key, quoted or not, then = or :, then its value ──▶ the value redacted
                   (env, DSNs, JSON and dict reprs in text, YAML, INI, --password=x; --password x too)
                   the value: a quoted string, backslash escapes and all, or else up to whitespace, a
                   comma or a closing bracket; a scheme (Bearer, Basic, token) goes with what follows it
               Bearer and a credential-shaped token, Basic and base64 of user:password ──▶ redacted anywhere
               Bearer or Basic after "Authorization" on its line, or alone ──▶ the credential redacted
               "token" and what looks like a credential ──▶ the credential redacted
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

One rule for keys and values, not one per format: tests/test_redaction.py holds the corpus it must pass (one
secret in every format, none of it left) and the prose it must leave alone. Text is cut before the patterns run:
``stored`` cuts each string to what can be kept, and no text over ``MAX_TEXT_CHARS`` is read further.

For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py). Patterns can't find every shape, so it isn't what keeps a value
from a viewer, who sees no value at all (api/shown_to.py). Words stay words: "Bearer authentication is
required", "basic monitoring", "The token expired." and a key such as ``pass_through`` are kept; a key holding
"password" or "passwd" anywhere is not.
"""

from __future__ import annotations

import base64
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
# A header line: the rest of the line after a secret-named key's colon
_HEADER_LINE = re.compile(r"^([ \t]*)([A-Za-z0-9_-]+)([ \t]*:[ \t]*)(\S[^\r\n]*)", re.MULTILINE)
# A quoted header in a command: its value runs to its own closing quote (an unquoted one is a key and value)
_INLINE_HEADER = re.compile(
    r"""((?:-H|--header)(?:\s+|=))(?:'([A-Za-z0-9_-]+)(\s*:\s*)[^'\n]*'|"([A-Za-z0-9_-]+)(\s*:\s*)(?:[^"\\\n]|\\.)*")""",
)
# The one rule for keys and values: a key, quoted or not, not inside a word or a URL's query (_QUERY_PARAM's),
# then = or : (one line break allowed after it), or, for a flag, spaces. Its value is read by _VALUE.
_KEY = re.compile(
    r"""(?<![\w.?&;\\-])(['"]?)(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)\1([ \t]*[=:][ \t]*(?:\r?\n[ \t]*)?|[ \t]+(?=\S))""",
)
_VALUE = re.compile(r"""\[redacted\]|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^\s,\]})\[{(][^\s,\]})]*""")
_SCHEME = re.compile(r"(?:bearer|basic|token)", re.IGNORECASE)
_NEXT_WORD = re.compile(r"""[ \t]+(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^\s,\]})]+)""")
# Bearer and a token, anywhere, when it's shaped as a credential (_credential_shaped); Basic and base64 of
# user:password, anywhere. A trailing full stop ends the sentence, not the token.
_BEARER = re.compile(r"\b(bearer)(\s+)([A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-])", re.IGNORECASE)
_BASIC = re.compile(r"\b(basic)(\s+)([A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])", re.IGNORECASE)
_URL_LOGIN = re.compile(r"(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,31}://)([^\s/@?#]+)@", re.IGNORECASE)
_QUERY_PARAM = re.compile(r"([?&;])([^=&#\s;?]+)=([^&#\s;]*)")
# Text past this is not read: what's kept is cut far shorter (stored), and no pattern sees more
MAX_TEXT_CHARS = 256 * 1024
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
    if isinstance(value, (bytes, bytearray)):
        return _redact_text(bytes(value).decode("utf-8", errors="replace"), _depth)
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
    text = text[:MAX_TEXT_CHARS]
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
    text = _key_values(text)
    text = "".join(_authorized_logins(line) for line in text.splitlines(keepends=True))
    text = _BEARER.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _credential_shaped(m[3]) else m[0], text)
    text = _BASIC.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _basic_login(m[3]) else m[0], text)
    return _TOKEN_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)


def _key_values(text: str) -> str:
    """Each secret-named key's value redacted (_KEY, _VALUE). A key that isn't one keeps its value, which is read
    on, so a key inside it is found; a value that opens a {, [ or ( is read on too, for the keys inside it."""
    out: list[str] = []
    done = 0
    for key in _KEY.finditer(text):
        if key.start() < done or not is_secret_key(key[2]):
            continue
        separator = key[3]
        if "=" not in separator and ":" not in separator and not key[2].startswith("-"):
            continue  # a word and a space: "password reset", not "--password x"
        value = _VALUE.match(text, key.end())
        if value is None or value[0] == REDACTED:
            continue
        end = value.end()
        if _SCHEME.fullmatch(value[0]):  # "Authorization: Bearer x": the scheme and its credential
            following = _NEXT_WORD.match(text, end)
            end = following.end() if following else end
        out += [text[done:key.end()], REDACTED]
        done = end
    out.append(text[done:])
    return "".join(out)


def _inline_header(match: re.Match[str]) -> str:
    """-H 'X-Api-Key: …': a secret header's value redacted, inside its quotes."""
    single = match[2] is not None
    flag, quote = match[1], "'" if single else '"'
    name, sep = (match[2], match[3]) if single else (match[4], match[5])
    if not is_secret_key(name):
        return match[0]
    return f"{flag}{quote}{name}{sep}{REDACTED}{quote}"


def _credential_shaped(token: str) -> bool:
    """A Bearer token, not a word: with a digit, one of . _ - / + =, or 20 characters or more.
    "authentication" and "instruments" aren't."""
    return len(token) >= 20 or any(c.isdigit() or c in "._-/+=" for c in token)


def _basic_login(value: str) -> bool:
    """A Basic credential: base64 of user:password. "Settings" decodes, but not to that."""
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    return ":" in decoded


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
    """What's kept of ``value``: each string cut to what could be kept, so no pattern reads more than that, then
    redacted, then capped."""
    return capped(redact(_cut(value, max_bytes)), max_bytes)


def _cut(value: Any, limit: int, depth: int = 0) -> Any:
    """``value`` with each string or bytes longer than ``limit`` cut to its first ``limit`` characters."""
    if depth > _MAX_DEPTH:
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value[:limit])
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, dict):
        return {key: _cut(item, limit, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cut(item, limit, depth + 1) for item in value]
    return value
