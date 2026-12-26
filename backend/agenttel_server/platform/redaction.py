"""What's stored of something a caller sent, or a server answered: secrets out, and no more than so much of it.

    a value under a key that looks like a secret ──▶ "[redacted]"   (token, apiKey, X-Auth, client_secret,
                                                                       db_pass, password, Authorization, cookie,
                                                                       sessionid, ... at any depth, any case)
    a name/value pair whose name looks like one ──▶ its value redacted, its name kept
                                                     ({"Name": "Authorization", "Value": "…"}, or key/header/field)
    a two-item list that is one ──▶ its value redacted (["Authorization", "Bearer …"])
    a flag in an argument list ──▶ its value redacted ("--password", "x" and "--token=x")
    bytes ──▶ read as text
    text ──▶ JSON in it parsed, redacted and written back; else, wherever they are in it:
               a private key's PEM block ──▶ its body redacted (to the end of the text if it has no END)
               JSON escaped inside text (\"password\":\"x\") ──▶ read unescaped, redacted where it is
               a JSON or Python literal inside text ({…}, […]) ──▶ redacted by the rules above, written back
               a URL's or DSN's login (user:password@, token@) ──▶ redacted, the user kept
               a query parameter that looks like a secret (?api_key=…, &token=…) ──▶ its value redacted
               a quoted header in a command (-H 'X-Api-Key: …') ──▶ its value redacted, to its quote
               a name/value pair named as a secret (YAML, JSON-ish, XML attributes) ──▶ its value redacted
               a secret-named key, quoted or not, then = : or =>, then its value ──▶ the value redacted
                   (env, DSNs, dict reprs, YAML, INI, Ruby and PHP, --password=x; --password x too)
                   the value (_value_span): a quoted string with its escapes; a bracket through its match;
                   a YAML block under the key; else up to whitespace (inside brackets, up to , ) ] } too).
                   A scheme (Bearer, Basic, token) goes with what follows it.
               a key or header at the start of a line ("password = …", "Authorization: …") ──▶ its line's rest
               an XML element named as a secret (<password>…</password>) ──▶ its text redacted
               Bearer and a credential-shaped token, Basic and base64 of user:password ──▶ redacted anywhere
               "token" and what looks like a credential ──▶ the credential redacted
               a well-known credential (a JWT, GitHub, Slack, AWS and sk- keys) ──▶ redacted anywhere
    the rest ──▶ kept, then cut to ``max_bytes`` of JSON: {"truncated": true, "bytes": n, "preview": "…"}

One reader of values for every key, not a pattern per format: tests/test_redaction.py holds the corpus it must
pass (one secret in every format, none of it left) and the prose it must leave alone. Text is read up to
``MAX_TEXT_CHARS``, and ``stored`` redacts before it cuts, so JSON is still parsed as JSON. Every pattern is
linear on hostile text, held by a timing test, and the bracket and parse work on one text has a budget.

Redaction is best effort, a second line of defence, like an error tracker's scrubbing: it can't know every
shape. For an audit row or an approval request: what a person reads there, never what runs (that's the caller's
own, or a sealed copy: mcp/external_agent.py); a viewer sees no value at all (api/shown_to.py). Words stay
words: "Bearer authentication is required", "basic monitoring", "The token expired." and a key such as
``pass_through`` are kept; a key holding "password" or "passwd" anywhere is not.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import warnings
from bisect import bisect_left
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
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
# A key or header at the start of a line: the rest of the line after a secret-named key's colon or equals sign
_HEADER_LINE = re.compile(r"^([ \t]*)([A-Za-z0-9_.-]+)([ \t]*[:=][ \t]*)(\S[^\r\n]*)", re.MULTILINE)
# A quoted header in a command: its value runs to its own closing quote (an unquoted one is a key and value)
_INLINE_HEADER = re.compile(
    r"""((?:-H|--header)(?:\s+|=))(?:'([A-Za-z0-9_-]+)(\s*:\s*)[^'\n]*'|"([A-Za-z0-9_-]+)(\s*:\s*)(?:[^"\\\n]|\\.)*")""",
)
# The one rule for keys and values: a key, quoted or not ($config['password'] too), not inside a word or a URL's
# query (_QUERY_PARAM's), then = : or => , or, for a flag, spaces. Its value is read by _value_span.
_KEY = re.compile(
    r"""(?<![\w.?&;\\-])(['"]?)(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)\1\]?([ \t]*(?:=>|[=:])[ \t]*|[ \t]+(?=\S))""",
)
# A quoted string, escapes and all. It never starts at an escaped quote, so a run of them is read once.
_QUOTED = re.compile(r"""(?<!\\)(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""", re.DOTALL)
_UNQUOTED = re.compile(r"\S+")
_UNQUOTED_IN = re.compile(r"[^\s,)\]}]+")
_TAIL = re.compile(r"\S*")
_TAIL_IN = re.compile(r"[^\s,)\]}]*")
_REST_OF_LINE = re.compile(r"[^\r\n]+")
# Nothing more on the key's line, or a YAML block indicator: the value is the block under it, if there is one
_BLOCK_INDICATOR = re.compile(r"[|>][-+0-9]{0,2}(?:[ \t]+#[^\r\n]*)?")
_INDENT = re.compile(r"[ \t]*")
_SCHEME = re.compile(r"(?:bearer|basic|token)", re.IGNORECASE)
_NEXT_WORD = re.compile(r"""[ \t]+(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^\s,\]})]+)""")
# A name/value pair in text, either way round: {"name": "DB_PASSWORD", "value": …}, a YAML list item's
# "- name: DB_PASSWORD" then "value: …", <add key="ApiKey" value="…"/>
_PAIR_NAME = r"(?:name|key|header|field|param|parameter)"
_PAIR_VALUE = r"(?:value|val)"
_BETWEEN = r"(?P<between>[ \t]*,[ \t]*(?:\r?\n[ \t]*)?|[ \t]*\r?\n[ \t]*|[ \t]+)"
_NAME_THEN_VALUE = re.compile(
    rf"""(?<![\w-])(['"]?){_PAIR_NAME}\1[ \t]*[:=][ \t]*(['"]?)(?P<name>[A-Za-z0-9_.-]{{1,128}})\2{_BETWEEN}"""
    rf"""(['"]?){_PAIR_VALUE}\5[ \t]*[:=][ \t]*""",
    re.IGNORECASE,
)
_VALUE_THEN_NAME = re.compile(
    rf"""(?<![\w-])(['"]?){_PAIR_VALUE}\1[ \t]*[:=][ \t]*(?P<value>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|[^\s,'"]+)"""
    rf"""{_BETWEEN}(['"]?){_PAIR_NAME}\4[ \t]*[:=][ \t]*(['"]?)(?P<name>[A-Za-z0-9_.-]{{1,128}})\5(?![\w.-])""",
    re.IGNORECASE,
)
# An XML element named as a secret: <password>…</password>, <ns:apiKey a="b">…</ns:apiKey>
_XML_ELEMENT = re.compile(r"<([A-Za-z_][\w:.-]{0,64})(\s[^<>]{0,1024})?>([^<]+)</\1\s*>")
# A private key's PEM block: the body goes; with no END, everything after BEGIN
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
# JSON escaped inside text: one level of \" and \\ read back, and written again
_ESCAPED = re.compile(r'\\(["\\])')
_TO_ESCAPE = re.compile(r'(["\\])')
# Brackets and quotes, for matching a bracket to its close (_brackets)
_SCAN = re.compile(r"""[\[\](){}"'\\\n]""")
_OPENER = re.compile(r"[\[{]")
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_QUOTE_OPENS = frozenset(" \t\r\n([{,:=")
# How far back a closing bracket looks for its opener, and how many characters of parsing one text gets on top
# of twice its length: bounds on hostile text, never reached by real JSON
_MATCH_DEPTH = 8
_PARSE_ALLOWANCE = 64 * 1024
# A line that is a key of its own (YAML "host: db", env "HOST=db"), so not the value of an empty key above it
_SIBLING = re.compile(r"""(?<![^\n])[ \t]*(?:-[ \t]+)?(['"]?)[A-Za-z0-9_.-]+\1[ \t]*(?::(?=[ \t]|\r?\n|\Z)|=[^=\s])""")
# JSON's names, as a Python parse reads them
_JSON_NAMES = {"true": True, "false": False, "null": None, "True": True, "False": False, "None": None}
# Credentials known by their shape, with no key naming them (as gitleaks finds them). Each starts where no
# character of its own run comes before it, so hostile runs are read once.
_KNOWN = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"  # a JWT
    r"|(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}"  # GitHub tokens
    r"|(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}"
    r"|(?<![A-Za-z0-9-])xox[abprs]-[A-Za-z0-9-]{10,}"  # Slack
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"  # AWS access key ids
    r"|(?<![A-Za-z0-9_-])sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,}"  # sk-, sk-ant-, sk-live-, sk-proj- keys
    r"|(?<![A-Za-z0-9_])[rs]k_(?:live|test)_[A-Za-z0-9]{16,}",
)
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


@dataclass
class _Call:
    """One top-level redact() or stored() call, shared by every text in it.

    ``budget``: characters of literal parsing left for the whole call (_structures). ``limit``: stored's cut, each
    text past it cut before it's read, unless it's JSON. ``keep``: stored's size; once texts this long are kept,
    in the order they're written, those after can't reach what's kept and aren't read. ``skipped``: characters
    left unread, counted into the size stored() reports."""

    budget: int = 2 * MAX_TEXT_CHARS + _PARSE_ALLOWANCE
    limit: int | None = None
    keep: int | None = None
    kept: int = 0
    skipped: int = 0
    reading: int = 0  # inside a text: the texts it holds are part of it, not counted again


_call: ContextVar[_Call | None] = ContextVar("redaction_call", default=None)


def redact(value: Any, _depth: int = 0) -> Any:
    """``value`` with every secret-looking value replaced, at any depth. The original is untouched."""
    if _call.get() is not None:
        return _redact(value, _depth)
    token = _call.set(_Call())
    try:
        return _redact(value, _depth)
    finally:
        _call.reset(token)


def _redact(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return TOO_DEEP
    if isinstance(value, dict):
        return _redact_dict(value, depth)
    if isinstance(value, (list, tuple)):
        return _redact_list(list(value), depth)
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        return _read(value, depth)
    return value


def _read(text: str, depth: int) -> str:
    """A text, redacted. Under stored(): one past what can be kept is left as "", and one past its cut is cut,
    unless it parses as JSON, which is redacted as JSON (one linear parse), its texts counted as it's written."""
    call = _call.get()
    assert call is not None
    if call.reading:
        return _redact_text(text, depth)
    if call.keep is not None and call.kept >= call.keep:
        call.skipped += len(text)
        return ""
    if call.limit is not None and len(text) > call.limit:
        parsed = _parse_json(text) if text.lstrip()[:1] in ("{", "[") else None
        if isinstance(parsed, (dict, list)):
            return json.dumps(redact(parsed, depth + 1), ensure_ascii=False)
        call.skipped += len(text) - call.limit
        text = text[:call.limit]
    call.reading += 1
    try:
        out = _redact_text(text, depth)
    finally:
        call.reading -= 1
    call.kept += len(out)
    return out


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
        parsed = _parse_json(stripped)
        if isinstance(parsed, (dict, list)):
            lead = len(text) - len(text.lstrip())
            return _apply(text, _structure_edits(text, lead, lead + len(stripped), parsed, _json_dump, None, depth))
    if _WHOLE_LOGIN.match(text):
        return _WHOLE_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text.strip())
    text = _pem_blocks(text)
    text = _apply(text, _structures(text, depth))
    text = _URL_LOGIN.sub(_url_login, text)
    text = _QUERY_PARAM.sub(lambda m: f"{m[1]}{m[2]}={REDACTED}" if is_secret_key(m[2]) and m[3] else m[0], text)
    text = _INLINE_HEADER.sub(_inline_header, text)
    text = _HEADER_LINE.sub(_header_line, text)
    text = _apply(text, _pairs(text))
    text = _apply(text, _key_values(text))
    text = _escaped_json(text, depth)
    text = _XML_ELEMENT.sub(_xml_element, text)
    text = "".join(_authorized_logins(line) for line in text.splitlines(keepends=True))
    text = _BEARER.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _credential_shaped(m[3]) else m[0], text)
    text = _BASIC.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}" if _basic_login(m[3]) else m[0], text)
    text = _TOKEN_LOGIN.sub(lambda m: f"{m[1]}{m[2]}{REDACTED}", text)
    return _KNOWN.sub(REDACTED, text)


def _parse_json(text: str) -> Any:
    """``text`` as JSON, or None. Nesting too deep for the parser is text too."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


# An edit to a text: [start, end) replaced
_Edit = tuple[int, int, str]


def _apply(text: str, edits: list[_Edit]) -> str:
    """``text`` with ``edits`` made. Two that overlap become one redaction of both."""
    if not edits:
        return text
    merged: list[list[Any]] = []
    for start, end, replacement in sorted(edits, key=lambda e: (e[0], -e[1])):
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1:] = [end, REDACTED]
            continue
        merged.append([start, end, replacement])
    out: list[str] = []
    done = 0
    for start, end, replacement in merged:
        out += [text[done:start], replacement]
        done = end
    out.append(text[done:])
    return "".join(out)


def _key_values(text: str) -> list[_Edit]:
    """Each secret-named key's value (_KEY, _value_span). A key that isn't one keeps its value, which is read on,
    so a key inside it is found."""
    edits: list[_Edit] = []
    done = 0
    for key in _KEY.finditer(text):
        if key.start() < done or not is_secret_key(key[2]):
            continue
        separator = key[3]
        if "=" not in separator and ":" not in separator and not key[2].startswith("-"):
            continue  # a word and a space: "password reset", not "--password x"
        span = _value_span(text, key.end(), bracketed=_bracketed(text, key.start()), key_at=key.start())
        if span is not None:
            edits.append((*span, REDACTED))
            done = span[1]
    return edits


def _starts_line(text: str, pos: int) -> bool:
    """Whether only spaces (or a YAML list's dash) come before ``pos`` on its line; looks back 512 characters."""
    window = text[max(0, pos - 512):pos]
    newline = window.rfind("\n")
    if newline < 0 and pos > 512:
        return False
    return not window[newline + 1:].strip(" \t-")


def _value_span(
    text: str, pos: int, *, bracketed: bool, line: bool = False, key_at: int | None = None,
) -> tuple[int, int] | None:
    """Where the value that starts at ``pos`` ends: [pos, end), or None for no value (or one already redacted).

    A quoted string runs to its closing quote, escapes and all. A bracket runs to its match (_brackets), and on to
    the end of the word. Nothing on the line, or a YAML block indicator, takes the block under it; with no block,
    the next line's value, unless that line is a key of its own. Else the value runs to whitespace (``line``: the
    rest of the line); ``bracketed``, a key inside a bracket, stops at , ) ] } too. A quote or bracket that never
    closes runs to the end of the line when its key (at ``key_at``) starts the line. Bearer, Basic and token take
    the word after them, after an opening quote or bracket too."""
    if text.startswith(REDACTED, pos) or (text[pos:pos + 1] in ("'", '"') and text.startswith(REDACTED, pos + 1)):
        return None
    head = _block_head(text, pos)
    if head is not None:
        block = _block(text, pos, head)
        if block is not None or _BLOCK_INDICATOR.match(text, pos):
            return block
        return _next_line_value(text, head)
    first = text[pos]
    opened = first in "'\"" or first in _CLOSERS
    if first in "'\"":
        quoted = _QUOTED.match(text, pos)
        if quoted is not None:
            return pos, quoted.end()
    elif first in _CLOSERS:
        close = _brackets(text).get(pos)
        if close is not None:
            tail = (_TAIL_IN if bracketed else _TAIL).match(text, close)
            return pos, tail.end() if tail else close
    if opened and (line or (key_at is not None and _starts_line(text, key_at))):
        return pos, _REST_OF_LINE.match(text, pos).end()  # cut before it closes: the rest of the line
    found = (_REST_OF_LINE if line else _UNQUOTED_IN if bracketed else _UNQUOTED).match(text, pos)
    if found is None:
        return None
    end = found.end()
    word = pos + 1 if opened else pos
    if _SCHEME.fullmatch(text, word, end):  # "Authorization: Bearer x": the scheme and its credential
        following = _NEXT_WORD.match(text, end)
        end = following.end() if following else end
    return pos, end


def _next_line_value(text: str, newline: int) -> tuple[int, int] | None:
    """A key with nothing after it on its line ("Password:", then "hunter2"): the next line that isn't blank is its
    value, the whole line, unless it's a key of its own (_SIBLING)."""
    while newline < len(text):
        start = newline + 1
        stop = text.find("\n", start)
        stop = len(text) if stop < 0 else stop
        content = _INDENT.match(text, start).end()
        end = len(text[content:stop].rstrip()) + content
        if end > content:
            return None if _SIBLING.match(text, start) else (content, end)
        newline = stop
    return None


def _block_head(text: str, pos: int) -> int | None:
    """Where the line ends when nothing but spaces, or a YAML block indicator (| or >, and a comment), follows
    ``pos`` on it; else None."""
    indicator = _BLOCK_INDICATOR.match(text, pos)
    end = _INDENT.match(text, indicator.end() if indicator else pos).end()
    return end if end == len(text) or text[end] in "\r\n" else None


def _block(text: str, pos: int, head_end: int) -> tuple[int, int] | None:
    """The block of lines under the key whose value starts at ``pos``, from its first line's text: lines indented
    more than the key's line, as deep as the first of them (YAML's rule for a block), blank lines included. None
    for none."""
    line_start = text.rfind("\n", 0, pos) + 1
    indent = _INDENT.match(text, line_start).end() - line_start
    need: int | None = None
    first = end = None
    newline = head_end
    while True:
        newline = text.find("\n", newline)
        if newline < 0:
            break
        start = newline + 1
        stop = text.find("\n", start)
        stop = len(text) if stop < 0 else stop
        width = _INDENT.match(text, start).end() - start
        newline = stop
        if not text[start + width:stop].strip():
            continue  # a blank line
        if need is None:
            if width <= indent:
                break
            need, first = width, start + width
        elif width < need:
            break
        end = stop - 1 if text[stop - 1] == "\r" else stop
    return (first, end) if first is not None and end is not None else None


def _bracketed(text: str, pos: int) -> bool:
    """Whether the key at ``pos`` sits in a bracket: right after { [ ( , or after a comma with a bracket still open
    before it ({"a": 1, "password": x}, f(user=u, password=x)). There its value stops at , ) ] } too."""
    window = text[max(0, pos - 512):pos]
    before = window.rstrip()
    if not before:
        return False
    if before[-1] in _CLOSERS:
        return True
    if before[-1] != ",":
        return False
    return sum(window.count(c) for c in "([{") > sum(window.count(c) for c in ")]}")


_matched: tuple[str | None, dict[int, int]] = (None, {})


def _brackets(text: str) -> dict[int, int]:
    """Each bracket of ``text`` that closes: its position, and the position after its close. Quotes count only
    from where a value can start (after a space, a bracket, a comma, : or =), so "don't" opens none, and none
    runs past its line. A close looks back at most _MATCH_DEPTH brackets for its opener; one that finds none is
    passed over. One pass, kept for the text last asked about."""
    global _matched
    cached = _matched
    if cached[0] is text:
        return cached[1]
    table: dict[int, int] = {}
    stack: list[tuple[int, str]] = []
    quote: str | None = None
    skip = -1
    for found in _SCAN.finditer(text):
        i, c = found.start(), found[0]
        if i <= skip:
            continue
        if c == "\\":
            skip = i + 1
        elif c == "\n":
            quote = None
        elif quote is not None:
            if c == quote:
                quote = None
        elif c in "\"'":
            if i == 0 or text[i - 1] in _QUOTE_OPENS:
                quote = c
        elif c in _CLOSERS:
            stack.append((i, _CLOSERS[c]))
        else:
            for k in range(len(stack) - 1, max(-1, len(stack) - 1 - _MATCH_DEPTH), -1):
                if stack[k][1] == c:
                    table[stack[k][0]] = i + 1
                    del stack[k:]
                    break
    _matched = (text, table)
    return table


def _structures(text: str, depth: int) -> list[_Edit]:
    """Each JSON or Python literal inside ``text`` ({…} or […], as _brackets matches them), redacted by the rules
    for structures. One that doesn't parse is passed over, and the brackets inside it tried. Parsing comes out of
    the call's budget (_Call), shared by every text in it."""
    if "{" not in text and "[" not in text:
        return []
    call = _call.get()
    assert call is not None
    table = _brackets(text)
    edits: list[_Edit] = []
    done = 0
    for opener in _OPENER.finditer(text):
        start = opener.start()
        end = table.get(start)
        if start < done or end is None or end - start < 3:
            continue
        if call.budget <= 0:
            break
        call.budget -= end - start
        parsed, dump, tree = _parse_structure(text[start:end])
        if dump is None:
            continue
        done = end
        edits += _structure_edits(text, start, end, parsed, dump, tree, depth)
    return edits


def _structure_edits(
    text: str, start: int, end: int, parsed: Any, dump: Callable[[Any], str], tree: _Node | None, depth: int,
) -> list[_Edit]:
    """The literal at [start, end) of ``text``, redacted: nothing when no secret in it was replaced (a tuple read as
    a list, bytes as text or nesting past _MAX_DEPTH aren't secrets), else each replaced value's own span, so the
    rest stays as written. Where the spans can't be read, the whole literal written back."""
    cleaned = redact(parsed, depth + 1)
    if not _replaced(parsed, cleaned):
        return []
    call = _call.get()
    if tree is None and end - start <= MAX_TEXT_CHARS and call is not None and call.budget > 0:
        call.budget -= end - start
        tree = _literal_tree(text[start:end])
    if tree is None:
        return [(start, end, dump(cleaned))]
    edits: list[_Edit] = []
    _node_edits(tree, cleaned, dump, depth, edits)
    return [(start + at, start + to, new) for at, to, new in edits]


def _replaced(before: Any, after: Any) -> bool:
    """Whether redaction replaced a secret in ``before`` (``after`` is what redact made of it)."""
    if isinstance(after, str) and after == TOO_DEEP and before != TOO_DEEP:
        return _hides_secret(before)
    if isinstance(after, str) and after == REDACTED:
        return before != REDACTED
    if isinstance(before, dict) and isinstance(after, dict):
        return any(_replaced(item, after.get(key)) for key, item in before.items())
    if isinstance(before, (list, tuple)) and isinstance(after, list):
        return len(before) != len(after) or any(map(_replaced, before, after))
    if isinstance(before, (str, bytes)) and isinstance(after, str):
        return after != (before.decode("utf-8", errors="replace") if isinstance(before, bytes) else before)
    return False


def _hides_secret(value: Any) -> bool:
    """Whether something nested past _MAX_DEPTH holds what redaction would replace: a secret-named key or pair, a
    secret flag or header in a list, or a text with a secret in it. Walked without recursion."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if any(is_secret_key(key) for key in item) or any(
                str(key).lower() in _PAIR_NAMES and isinstance(name, str) and is_secret_key(name)
                for key, name in item.items()
            ):
                return True
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            if any(isinstance(i, str) and (flag := _FLAG.match(i)) and is_secret_key(flag.group(1)) for i in item):
                return True
            if (
                len(item) == 2 and isinstance(item, (list, tuple)) and all(isinstance(i, str) for i in item)
                and _NAME.match(item[0]) and not item[0].startswith("-") and is_secret_key(item[0])
            ):
                return True
            stack.extend(item)
        elif isinstance(item, (str, bytes)):
            text = item.decode("utf-8", errors="replace") if isinstance(item, bytes) else item
            if _redact_text(text, 0) != text:
                return True
    return False


# A literal's node: its span in the literal's text, its value, and its children: (key, node) pairs for a dict,
# nodes for a list or tuple, None otherwise
_Node = tuple[int, int, Any, Any]


def _node_edits(node: _Node, after: Any, dump: Callable[[Any], str], depth: int, edits: list[_Edit]) -> None:
    """The edits that make ``node`` what redaction made of it (``after``), value by value."""
    start, end, before, kids = node
    if isinstance(after, str) and after == TOO_DEEP and before != TOO_DEEP:
        if _hides_secret(before):
            edits.append((start, end, dump(TOO_DEEP)))
    elif isinstance(after, str) and after == REDACTED and before != REDACTED:
        edits.append((start, end, dump(REDACTED)))
    elif isinstance(before, dict) and isinstance(after, dict):
        for key, child in kids:
            redacted = after.get(key)
            if child[2] is not before[key]:  # a key given twice: this one isn't the value the dict kept
                redacted = REDACTED if redacted == REDACTED else redact(child[2], depth + 1)
            _node_edits(child, redacted, dump, depth + 1, edits)
    elif isinstance(before, (list, tuple)) and isinstance(after, list) and len(before) == len(after):
        for child, redacted in zip(kids, after):
            _node_edits(child, redacted, dump, depth + 1, edits)
    elif isinstance(before, (str, bytes)) and isinstance(after, str) and _replaced(before, after):
        edits.append((start, end, dump(after)))


def _literal_tree(chunk: str) -> _Node | None:
    """``chunk`` read as a literal (JSON or Python), each value with its span in ``chunk``; None if it isn't one."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            body = ast.parse(chunk, mode="eval").body
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return None
    starts = [0]
    for at, char in enumerate(chunk):
        if char == "\n":
            starts.append(at + 1)
    ascii_only = chunk.isascii()

    def offset(line: int, column: int) -> int:  # the parser's column counts UTF-8 bytes
        if ascii_only:
            return starts[line - 1] + column
        line_start = starts[line - 1]
        stop = starts[line] if line < len(starts) else len(chunk)
        return line_start + len(chunk[line_start:stop].encode("utf-8")[:column].decode("utf-8", errors="ignore"))

    def build(node: ast.expr) -> _Node:
        span = offset(node.lineno, node.col_offset), offset(node.end_lineno or node.lineno, node.end_col_offset or 0)
        if isinstance(node, ast.Constant):
            return (*span, node.value, None)
        if isinstance(node, ast.Name) and node.id in _JSON_NAMES:
            return (*span, _JSON_NAMES[node.id], None)
        if (
            isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, (int, float, complex))
        ):
            value = node.operand.value
            return (*span, -value if isinstance(node.op, ast.USub) else value, None)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            kids = [build(element) for element in node.elts]
            kind = {ast.List: list, ast.Tuple: tuple, ast.Set: set}[type(node)]
            return (*span, kind(kid[2] for kid in kids), None if kind is set else kids)
        if isinstance(node, ast.Dict) and all(key is not None for key in node.keys):
            pairs = [(build(key), build(value)) for key, value in zip(node.keys, node.values)]  # type: ignore[arg-type]
            return (*span, {key[2]: value[2] for key, value in pairs}, [(key[2], value) for key, value in pairs])
        raise ValueError("not a literal")

    try:
        tree = build(body)
    except (ValueError, TypeError, RecursionError):
        return None
    return tree if isinstance(tree[2], (dict, list)) else None


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _parse_structure(chunk: str) -> tuple[Any, Callable[[Any], str] | None, _Node | None]:
    """``chunk`` as a JSON or Python list or dict, how to write a value back, and, for a Python literal, its nodes
    (JSON's are read only when a secret was replaced); (None, None, None) when it's neither."""
    parsed = _parse_json(chunk)
    if isinstance(parsed, (dict, list)):
        return parsed, _json_dump, None
    if "'" not in chunk:
        return None, None, None
    tree = _literal_tree(chunk)
    return (tree[2], repr, tree) if tree is not None else (None, None, None)


def _pairs(text: str) -> list[_Edit]:
    """A name/value pair named as a secret, in text: the value goes. On the next line (YAML), the value is the rest
    of its line or the block under it; after a comma or a space, as a value inside a bracket."""
    edits: list[_Edit] = []
    done = 0
    for pair in _NAME_THEN_VALUE.finditer(text):
        if pair.start() < done or not is_secret_key(pair["name"]):
            continue
        yaml = "\n" in pair["between"] and "," not in pair["between"]
        span = _value_span(text, pair.end(), bracketed=not yaml, line=yaml)
        if span is not None:
            edits.append((*span, REDACTED))
            done = span[1]
    for pair in _VALUE_THEN_NAME.finditer(text):
        if is_secret_key(pair["name"]) and pair["value"] != REDACTED:
            edits.append((pair.start("value"), pair.end("value"), REDACTED))
    return edits


def _escaped_json(text: str, depth: int) -> str:
    """JSON escaped inside text (\"password\":\"x\"): a copy with one level of escapes read back is redacted by the
    rules for text, and each edit made where it is in the original, escaped again."""
    if '\\"' not in text:
        return text
    pieces: list[str] = []
    points: list[int] = []  # where in the copy each escape read back sits
    done = 0
    for escape in _ESCAPED.finditer(text):
        pieces += [text[done:escape.start()], escape[1]]
        points.append(escape.start() - len(points))
        done = escape.end()
    pieces.append(text[done:])
    copy = "".join(pieces)
    edits = _structures(copy, depth) + _pairs(copy) + _key_values(copy)

    def back(at: int) -> int:
        return at + bisect_left(points, at)

    return _apply(text, [(back(start), back(end), _TO_ESCAPE.sub(r"\\\1", new)) for start, end, new in edits])


def _pem_blocks(text: str) -> str:
    """A private key's PEM block, anywhere: the lines between BEGIN and END go. With no END, the rest goes."""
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


def _header_line(match: re.Match[str]) -> str:
    """A secret-named key or header at the start of a line: the rest of the line goes, so "password = my secret"
    keeps none of it, nor does "Authorization: \"Bearer x" cut before its quote closes. A YAML block is left to
    the key rule (_value_span), and so is a quoted value or a bracket after = (an env file's NAME="x" next)."""
    value = match[4]
    if not is_secret_key(match[2]) or _block_head(value, 0) is not None:
        return match[0]
    if "=" in match[3] and value[0] in "'\"([{":
        return match[0]
    return f"{match[1]}{match[2]}{match[3]}{REDACTED}"


def _xml_element(match: re.Match[str]) -> str:
    """<password>x</password>: a secret element's text redacted."""
    if not is_secret_key(match[1]) or match[3] == REDACTED:
        return match[0]
    offset = match.start()
    return match[0][:match.start(3) - offset] + REDACTED + match[0][match.end(3) - offset:]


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
    """What's kept of ``value``, redacted, then capped at ``max_bytes`` of JSON. A text that parses as JSON is
    redacted as JSON; any other is cut to twice ``max_bytes`` before it's read. Once ``max_bytes`` of text are
    kept, the texts written after it can't be in what's kept, so they aren't read: an answer of any size costs
    about what's kept, and one parse budget (_Call) covers it all. The size reported counts what wasn't read."""
    call = _Call(limit=2 * max_bytes, keep=max_bytes)
    token = _call.set(call)
    try:
        cleaned = redact(value)
    finally:
        _call.reset(token)
    if not call.skipped:
        return capped(cleaned, max_bytes)
    text = json.dumps(cleaned, default=str, ensure_ascii=False).encode("utf-8")
    preview = text[:max_bytes].decode("utf-8", errors="ignore")
    return {"truncated": True, "bytes": len(text) + call.skipped, "preview": preview}
