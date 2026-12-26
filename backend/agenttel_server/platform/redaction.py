"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

Two parts, as a collector's redaction processor or an error tracker's scrubbing has them: key names for
structure, and a fixed set of linear patterns for text. Nothing parses literals inside text.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret,
                                                                       db_pass, password, Authorization, cookie,
                                                                       sessionid, ... at any depth, any case)
    a name/value pair whose name looks like one ──▶ its value redacted, its name kept
                                                     ({"Name": "Authorization", "Value": "…"}, or key/header/field)
    a two-item list that is one ──▶ its value redacted (["Authorization", "Bearer …"])
    a flag in an argument list ──▶ its value redacted ("--password", "x" and "--token=x")
    bytes ──▶ read as text
    text that is all JSON (up to MAX_TEXT_CHARS) ──▶ parsed and redacted as a structure; written out again only
                                                     when something in it was redacted
    other text ──▶ wherever they are in it:
               a PEM key block ──▶ its body redacted (to the end of the text if it has no END)
               a URL's or DSN's login (user:password@, token@) ──▶ redacted, the user kept
               a query parameter that looks like a secret (?api_key=…, &token=…) ──▶ its value redacted
               a quoted header in a command (-H 'X-Api-Key: …') ──▶ its value redacted, to its quote
               a header line ("Authorization: …", "password: …") ──▶ the rest of its line redacted (a secret
                   key ending the line stays, for its value on the next line)
               a secret-named key, quoted or not, then = or :, then its value ──▶ the value redacted
                   (env, DSNs, JSON and dict reprs in text, YAML, INI, --password=x; --password x too)
                   the value: a quoted string, backslash escapes and all, or else the word up to whitespace,
                   the part after a comma or a bracket going last, once the other patterns have read it; a scheme
                   (Bearer, Basic, token) goes with what follows it. A key whose line ends at its separator
                   takes the next line, when that line isn't a section header, a closing bracket, a comment,
                   a list item or a key of its own (_NOT_A_VALUE)
               Bearer and a credential-shaped token, Basic and base64 of user:password ──▶ redacted anywhere
               Bearer or Basic after "Authorization" on its line, or alone ──▶ the credential redacted
               "token" and what looks like a credential ──▶ the credential redacted
               a credential known by its shape (JWTs, GitHub, Slack, AKIA, sk- keys) ──▶ redacted anywhere
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

tests/test_redaction.py holds the corpus (one secret in every format, none of it left), the prose that must stay
as it is, and, marked xfail, the formats these rules don't reach yet. Every pattern is linear, and text is cut
before the patterns run: ``stored`` cuts each string to what can be kept, and no text over ``MAX_TEXT_CHARS``
is read further.

For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py). Redaction is best effort: patterns can't find every shape, so it
isn't what keeps a value from a viewer, who sees no value at all (api/shown_to.py). Words stay words: "Bearer
authentication is required", "basic monitoring", "The token expired." and a key such as ``pass_through`` are
kept; a key holding "password" or "passwd" anywhere is not.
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
    "apikey", "privatekey", "accesskey", "signature", "bearer", "sessionid", "sessid",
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
# then = or : (one line break allowed after it, when nothing follows on the key's line), or, for a flag, spaces.
# Its value is read by _VALUE: a quoted string with its escapes, or else up to whitespace, a comma or a closing
# bracket, then the rest of the word goes too, once every other pattern has read it (_RUN_ON). A value that opens
# a bracket is read on instead, for the keys inside it.
_KEY = re.compile(
    r"""(?<![\w.?&;\\-])(['"]?)(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)\1([ \t]*[=:][ \t]*(?:\r?\n[ \t]*)?|[ \t]+(?=\S))""",
)
_VALUE = re.compile(r"""\[redacted\]|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^\s,\]})\[{(][^\s,\]})]*""")
# Left after an unquoted value that ended before whitespace: the last pass takes the rest of its word
# (s3cr3t,pw goes whole), after every other pattern has read what follows as text of its own
_RUN_ON = "\ue000"
_RUN_ON_REST = re.compile(_RUN_ON + r"\S*")
# A next line that isn't the value of an empty key above it: an INI section header, a closing bracket, a
# comment, a list item, or a key of its own ("host: db", "HOST=db")
_NOT_A_VALUE = re.compile(
    r"""\[[^\[\]\r\n]{0,128}\][ \t]{0,8}(?:\r?\n|\Z)"""
    r"""|[\]})]"""
    r"""|(?:\#|;|//|/\*)"""
    r"""|[-*+](?:[ \t]|\r?\n|\Z)"""
    r"""|[0-9]{1,3}[.)][ \t]"""
    r"""|(?<![\w.'"-])['"]?[A-Za-z_][\w.-]{0,63}['"]?[ \t]{0,8}(?::(?=[ \t]|\r?\n|\Z)|=[ \t]{0,8}[^=\s])""",
)
# A key with nothing after its separator, ending a header line's value
_TRAILING_KEY = re.compile(r"""(?<![\w.?&;\\'"-])(['"]?)(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)\1[ \t]*[=:][ \t]*$""")
# A switch label ("case TOKEN:") is no key whose value is on the next line: the words before a key
_LABEL = re.compile(r"(?:^|[ \t;{\n])(?:case|default)[ \t]+$", re.IGNORECASE)
_SCHEME = re.compile(r"(?:bearer|basic|token)", re.IGNORECASE)
# A scheme's credential: quoted, or what a credential is made of (the rest of its word runs on, _RUN_ON), or else
# the word up to a comma or a closing bracket
_NEXT_WORD = re.compile(
    r"""(?<![ \t])[ \t]+(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[A-Za-z0-9._~+/=-]+|[^\s,\]})]+)""",
)
# Bearer and a token, anywhere, when it's shaped as a credential (_credential_shaped); Basic and base64 of
# user:password, anywhere. A trailing full stop ends the sentence, not the token.
_BEARER = re.compile(r"\b(bearer)(\s+)([A-Za-z0-9._~+/=-]*[A-Za-z0-9_~+/=-])", re.IGNORECASE)
_BASIC = re.compile(r"\b(basic)(\s+)([A-Za-z0-9+/]{8,}={0,2})(?![A-Za-z0-9+/=])", re.IGNORECASE)
_URL_LOGIN = re.compile(r"(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,31}://)([^\s/@?#]+)@", re.IGNORECASE)
_QUERY_PARAM = re.compile(r"([?&;])([^=&#\s;?]+)=([^&#\s;]*)")
# A PEM key block: its body goes, to END or, with no END, to the end of the text
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
# Credentials known by their shape, with no key naming them. Each starts only where no character of its own
# run comes before it, so a long run is tried once, not at every character of it.
_KNOWN = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"  # a JWT
    r"|(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub tokens
    r"|(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"
    r"|(?<![A-Za-z0-9-])xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"  # access key ids
    r"|(?<![A-Za-z0-9_-])sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,}"  # sk-, sk-ant-, sk-live-, sk-proj- keys
    r"|(?<![A-Za-z0-9_])[rs]k_(?:live|test)_[A-Za-z0-9]{16,}",
)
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
    parsed = _whole_json(text)
    if parsed is not None:
        # The comparison is of the parsed tree: JSON with nothing redacted comes back exactly as it was sent
        cleaned = redact(parsed, depth + 1)
        if cleaned == parsed:
            return text
        if not _only_too_deep(parsed, cleaned):
            return json.dumps(cleaned, ensure_ascii=False)
        # Nothing was redacted, only nesting past _MAX_DEPTH cut: it's read as text, so it's kept as it was sent
        # and the patterns still find a key and its value in the deep part
    text = text[:MAX_TEXT_CHARS]
    if _WHOLE_LOGIN.match(text):
        return _WHOLE_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text.strip())
    text = _pem_blocks(text)
    text = _URL_LOGIN.sub(_url_login, text)
    text = _QUERY_PARAM.sub(_query_param, text)
    text = _INLINE_HEADER.sub(_inline_header, text)
    text = _HEADER_LINE.sub(_header_line, text)
    run_on = _RUN_ON not in text  # text holding the marker itself is read as it was, with no run-on
    text = _key_values(text, run_on)
    text = "".join(_authorized_logins(line) for line in text.splitlines(keepends=True))
    text = _BEARER.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _credential_shaped(m[3]) else m[0], text)
    text = _BASIC.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _basic_login(m[3]) else m[0], text)
    text = _TOKEN_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)
    text = _KNOWN.sub(REDACTED, text)
    return _RUN_ON_REST.sub("", text) if run_on else text


def _whole_json(text: str) -> dict | list | None:
    """``text`` as a JSON object or array when it is nothing else and no longer than MAX_TEXT_CHARS; else None,
    and it's read as text. Nesting too deep for the parser is text too."""
    if len(text) > MAX_TEXT_CHARS:
        return None
    stripped = text.strip()
    if stripped[:1] not in ("{", "[") or stripped[-1:] not in ("}", "]"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


def _only_too_deep(before: Any, after: Any) -> bool:
    """Whether ``after`` (what redact made of ``before``) differs from it only where nesting was cut ("[too deep]").
    ``after`` is at most _MAX_DEPTH deep, so this is too."""
    if after == TOO_DEEP and before != TOO_DEEP:
        return True
    if isinstance(before, dict) and isinstance(after, dict):
        return before.keys() == after.keys() and all(_only_too_deep(before[key], after[key]) for key in before)
    if isinstance(before, list) and isinstance(after, list):
        return len(before) == len(after) and all(map(_only_too_deep, before, after))
    return before == after


def _pem_blocks(text: str) -> str:
    """A PEM key block, anywhere: the lines between BEGIN and END go. With no END, the rest of the text goes."""
    out: list[str] = []
    done = 0
    for begin in _PEM_BEGIN.finditer(text):
        if begin.start() < done:
            continue
        end = _PEM_END.search(text, begin.end())
        out += [text[done:begin.end()], REDACTED]
        if end is None:
            return "".join(out)
        done = end.start()
    out.append(text[done:])
    return "".join(out)


def _key_values(text: str, run_on: bool) -> str:
    """Each secret-named key's value redacted (_KEY, _VALUE). A key that isn't one keeps its value, which is read
    on, so a key inside it is found; a value that opens a {, [ or ( is read on too, for the keys inside it.
    ``run_on``: an unquoted value that ended before whitespace is marked, and the last pass takes the rest of its
    word, so every other pattern reads that rest first, as text after the value (_RUN_ON)."""
    out: list[str] = []
    done = 0
    for key in _KEY.finditer(text):
        separator = key[3]
        if "=" not in separator and ":" not in separator and not key[2].startswith("-"):
            continue  # a word and a space: "password reset", not "--password x"
        if key.start() < done or not is_secret_key(key[2]):
            continue
        value = _next_line_value(text, key) if "\n" in separator else _VALUE.match(text, key.end())
        if value is None or value[0] == REDACTED:
            continue
        end = value.end()
        word = value[0]
        if _SCHEME.fullmatch(word.lstrip("'\">")):  # "Authorization: Bearer x": the scheme and its credential
            following = _NEXT_WORD.match(text, end)
            if following:
                end, word = following.end(), following[0].lstrip(" \t")
        out += [text[done:key.end()], REDACTED]
        if run_on and word[:1] not in ("'", '"') and text[end:end + 1].strip():
            out.append(_RUN_ON)  # ended by a comma, a bracket or a character no credential holds
        done = end
    out.append(text[done:])
    return "".join(out)


def _next_line_value(text: str, key: re.Match[str]) -> re.Match[str] | None:
    """The value of a key whose line ends at its separator ("Password:", then "hunter2"), read as on its own line
    (_VALUE), from the line right after it, at any indent, unless that line is a section header, a closing bracket,
    a comment, a list item or a key of its own. A switch label ("case TOKEN:") takes no line."""
    start = key.end()
    if _LABEL.search(text, max(0, key.start() - 16), key.start()):
        return None
    if _NOT_A_VALUE.match(text, start):
        return None
    return _VALUE.match(text, start)


def _header_line(match: re.Match[str]) -> str:
    """A secret header or key at the start of a line: the rest of the line goes. A secret key that ends the line
    ("… {password:") stays, so the key rule still reads its value on the next line."""
    if not is_secret_key(match[2]):
        return match[0]
    trailing = _TRAILING_KEY.search(match[4])
    keep = match[4][trailing.start():] if trailing is not None and is_secret_key(trailing[2]) else ""
    return f"{match[1]}{match[2]}{match[3]}{REDACTED}{' ' if keep else ''}{keep}"


def _query_param(match: re.Match[str]) -> str:
    """?api_key=x: a secret parameter's value redacted. A scheme ("Bearer") is left for _BEARER, with its token."""
    if not is_secret_key(match[2]) or not match[3] or _SCHEME.fullmatch(match[3].lstrip(">")):
        return match[0]
    return f"{match[1]}{match[2]}={REDACTED}"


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
    encoded = json.dumps(value, default=str, ensure_ascii=False).encode("utf-8", errors="surrogatepass")
    size = len(encoded)
    if size <= max_bytes:
        return value
    preview = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return {"truncated": True, "bytes": size, "preview": preview}


def stored(value: Any, max_bytes: int) -> Any:
    """What's kept of ``value``: each string cut to ``max_bytes`` characters before any pattern reads it, then
    redacted, then capped at ``max_bytes`` of JSON. A string that is all JSON (up to MAX_TEXT_CHARS) isn't cut
    first: it's redacted as a structure, then capped with the rest. So a string costs at most ``max_bytes`` of
    pattern work, or one parse of MAX_TEXT_CHARS. ``bytes`` is the UTF-8 size of the value's JSON, the parts
    cut off before reading included."""
    left_out = [0]
    cleaned = redact(_cut(value, max_bytes, left_out))
    encoded = json.dumps(cleaned, default=str, ensure_ascii=False).encode("utf-8", errors="surrogatepass")
    size = len(encoded) + left_out[0]
    if size <= max_bytes and not left_out[0]:
        return cleaned
    return {"truncated": True, "bytes": size, "preview": encoded[:max_bytes].decode("utf-8", errors="ignore")}


def _cut(value: Any, limit: int, left_out: list[int], depth: int = 0) -> Any:
    """``value`` with each string or bytes longer than ``limit`` cut to its first ``limit`` characters, unless
    it's all JSON (_whole_json); the UTF-8 size of each cut-off part's JSON is added to ``left_out``."""
    if depth > _MAX_DEPTH:
        return value
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        if len(value) <= limit or _whole_json(value) is not None:
            return value
        rest = json.dumps(value[limit:], ensure_ascii=False).encode("utf-8", errors="surrogatepass")
        left_out[0] += len(rest) - 2  # its quotes are already counted
        return value[:limit]
    if isinstance(value, dict):
        return {key: _cut(item, limit, left_out, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_cut(item, limit, left_out, depth + 1) for item in value]
    return value
