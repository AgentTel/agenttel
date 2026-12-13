"""Words a person reads before deciding, kept with no link or image in them.

An approval's Why is shown as Markdown (react-markdown with GitHub's extensions), and what fills it comes from
a model steered by text in the telemetry, a tool's caller, or a telemetry name a template quotes. A link there
is one a person could follow, and an image one the page loads from another server. So such words are stored
through ``without_links``, which reads them as CommonMark and GitHub's autolinks do:

    [text](url), [text][ref] ........ text          ![alt](url), ![alt][ref] ... alt
    [ref]: url (a definition) ....... dropped, and what names it keeps its text
    <scheme:...> .................... its words, unless it's a web or mail address: dropped
    https://..., www.... ............ dropped, read through escapes and character references as
                                      GitHub reads them (https\\://, &#104;ttps://); punctuation after it kept
    `https://...` ................... dropped with its code span when the cut leaves only spaces or
                                      punctuation in it, and a space next to it unless that would join two words
    a "](" left over ................ split ("] ("), so it reads as words and opens no link
    a list item or heading .......... dropped whole when the cut leaves only its marker on its line
    a code block .................... dropped with its fences when the cut leaves only spaces and backticks in it

Link text is read with brackets inside it, escaped ones, code spans, raw HTML, a title and parentheses
nested in the URL (32 deep, as CommonMark's parsers read them), once with code spans and once with backticks
as plain characters, until nothing more changes. Whether a backtick opens a code span depends on what's around
the words (a fence, an HTML block, a table), so a web address inside one goes too. A code span the cut would
leave with only spaces or punctuation in it (there, the punctuation was part of the address) goes whole, once
links are their words and before the rest of the cut, with one space next to it where that joins no two words,
so the words read as they do where a bare address went:

    Calls to `https://x.example/a` dominate.  ->  Calls to dominate.
    See [`https://x.example/a`](https://...)  ->  See                 (the link's words are the span: it goes)
    Calls to `https://x.example/a.` now.      ->  Calls to now.       (only punctuation is left: it goes)
    Run `curl https://x.example/a` now.       ->  Run `curl` now.     (something else is left: it stays)
    Align on ` ` then [x](https://...)        ->  Align on ` ` then x (the cut left it as it came: it stays)

Spans are read as CommonMark reads them: inside one paragraph, heading or table cell, and never in a fenced or
indented code block (a list item's own indent aside), which the cut reads as it reads any words. Since the
words are stripped, their first line is never one. A span whose going would start a line with a fence or a
definition stays, with only its backticks and spaces left. A line or code block goes only where the cut
changed it: one that came with only a marker, or with nothing in it, stays. Words with none of these come back
as they came.
"""

from __future__ import annotations

import html
import re
import unicodedata
from functools import lru_cache
from typing import Annotated

from pydantic import AfterValidator

# Characters a backslash escapes (CommonMark's ASCII punctuation).
_ESCAPABLE = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")

# Anything that can make a link or an image: an inline one ("]("), a definition ("]:"), an autolink or HTML
# ("<"), a web address ("://", "www."), or one written through escapes or character references.
_MAY_LINK = re.compile(r"\]\(|\]:|<|&|\\|://|www\.", re.IGNORECASE)


def _nested(depth: int) -> str:
    """A URL's characters, with its parentheses balanced up to ``depth`` deep."""
    pattern = r"(?:[^\s()\\]|\\.)"
    for _ in range(depth):
        pattern = r"(?:[^\s()\\]|\\.|\(" + pattern + r"*\))"
    return pattern


_TITLE = r"""(?:"(?:[^"\\]|\\[\s\S])*"|'(?:[^'\\]|\\[\s\S])*'|\((?:[^()\\]|\\[\s\S])*\))"""
_URL = r"(?:<(?:[^<>\n\\]|\\.)*>|" + _nested(32) + r"+)"
# What follows "]" in an inline link or image: (url "title").
_INLINE = re.compile(r"\(\s*" + _URL + r"?(?:\s+" + _TITLE + r")?\s*\)")
# What follows "]" in a full or collapsed reference: [label] or [].
_LABEL = re.compile(r"\[((?:[^\[\]\\]|\\[\s\S]){0,999})\]")
# A definition, "[label]: url 'title'", at the start of a line or inside a quote or list item.
_DEFINITION = re.compile(
    r"^[ \t>*+\-0-9.)]*\[(?P<label>(?:[^\[\]\\]|\\[\s\S]){1,999})\]:[ \t]*\n?[ \t]*"
    r"(?:<(?:[^<>\n\\]|\\.)*>|[^\s<]\S*)(?:[ \t]*\n?[ \t]*" + _TITLE + r")?[ \t]*(?:\n|\Z)",
    re.MULTILINE,
)
_SCHEME_URI = r"[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^\x00-\x20<>]*"
_EMAIL = (r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?"
          r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*")
_AUTOLINK = re.compile(r"( ?)<(" + _SCHEME_URI + "|" + _EMAIL + r")>")
# Schemes a page follows or opens: an autolink to one goes, as a web address does.
_FOLLOWED = frozenset({"http", "https", "ftp", "mailto", "xmpp", "irc", "ircs", "tel", "sms", "file", "javascript",
                       "data", "vbscript"})
_ATTRIBUTE = r"""(?:\s+[A-Za-z_:][A-Za-z0-9_.:\-]*(?:\s*=\s*(?:[^\s"'=<>`]+|'[^']*'|"[^"]*"))?)"""
# What CommonMark reads before brackets: an autolink, or raw HTML (a tag, comment, declaration ...).
_BEFORE_BRACKETS = re.compile(
    "<" + _SCHEME_URI + ">|<" + _EMAIL + ">"
    r"|<[A-Za-z][A-Za-z0-9\-]*" + _ATTRIBUTE + r"*\s*/?>|</[A-Za-z][A-Za-z0-9\-]*\s*>"
    r"|<!-->|<!--->|<!--[\s\S]*?-->|<\?[\s\S]*?\?>|<![A-Za-z][^>]*>|<!\[CDATA\[[\s\S]*?\]\]>"
)
_BACKTICKS = re.compile(r"`+")
_REFERENCE = re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
# A web address as GitHub's autolinks find one (read after escapes and references), and the space before it.
_WEB_ADDRESS = re.compile(r" ?(?:https?://|(?<![A-Za-z0-9])www\.)[^\s<>`]*", re.IGNORECASE)
_TRAILING = ".,:;!?'\")]*_~"  # punctuation after a web address is the sentence's, not the address's
_MAX_PASSES = 64  # far more than words a model writes need; past it, what's left is split all the same
# A line that opens a fenced code block: ``` (with no backtick after it on the line) or ~~~, after the markers
# of a quote or list item; and one that starts a definition.
_FENCE = re.compile(r"[ \t>*+\-0-9.)]*(`{3,}(?![^\n]*`)|~{3,})")
_DEFINITION_START = re.compile(r"[ \t>*+\-0-9.)]*\[(?:[^\[\]\\]|\\[\s\S])+\]:")
# A list item's marker, and lines that start a block a code span can't run into from the line before (a blank
# line, heading, list item, quote, fence, thematic break or setext underline, table row); a heading or a table
# row is a block of one line, and a table's "|" ends a cell.
_LIST_ITEM = re.compile(r"(?:[-+*]|[0-9]{1,9}[.)])(?=[ \t]|$)")
_BLOCK_START = re.compile(r"[ \t]*(?:$|#{1,6}(?:[ \t]|$)|(?:[-+*]|[0-9]{1,9}[.)])(?:[ \t]|$)|>|`{3,}|~{3,}"
                          r"|[=-]+[ \t]*$|(?:[-*_][ \t]*){3,}$|\|)")
_ONE_LINE = re.compile(r"[ \t]*(?:#{1,6}(?:[ \t]|$)|\|)")
_CELL_END = re.compile(r"(?<!\\)\|")
_MAY_ADDRESS = re.compile(r"://|www\.|[&\\]", re.IGNORECASE)  # an address, or one written through escapes
_BLANK_CODE = re.compile(r"[ \t`]*")  # a code line the cut left with nothing to read
# A fence that opens a block as CommonMark reads it, after only the markers of quotes and list items
_OPENING_FENCE = re.compile(r"[ \t]*(?:(?:>|(?:[-+*]|[0-9]{1,9}[.)])(?=[ \t]))[ \t]*)*(?:`{3,}(?![^\n]*`)|~{3,})")
# A line holding only list or heading markers, after any quote markers ("-", "1.", "#", "> -"): an item or heading
# with no words in it.
_MARKERS_ONLY = re.compile(r"[ \t>]*(?:(?:[-+*]|[0-9]{1,9}[.)])(?=[ \t]|$)[ \t>]*)*(?:#{1,6}(?=[ \t]|$)[ \t#]*)?")
# Where the cut took line breaks, which lines it changed is worked out over each line and each shift it may have
# moved by; past this many pairs of those, the time would show
_ALIGNED = 200_000


@lru_cache(maxsize=64)
def _closing(run: int) -> re.Pattern[str]:
    """The run of backticks that closes a code span opened by ``run`` of them."""
    return re.compile(rf"(?<!`)`{{{run}}}(?!`)")


@lru_cache(maxsize=64)
def _closing_fence(fence: str) -> re.Pattern[str]:
    """The line that closes a fenced code block opened by ``fence``."""
    return re.compile(r"^[ \t>*+\-0-9.)]*" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*$", re.MULTILINE)


def _key(label: str) -> str:
    """A reference label as CommonMark matches it: case and runs of whitespace aside."""
    return " ".join(label.split()).casefold()


def _without_definitions(text: str) -> tuple[str, set[str]]:
    """``text`` with no definition in it, and the labels the definitions had."""
    labels: set[str] = set()

    def drop(match: re.Match[str]) -> str:
        if not match.group("label").strip():
            return match.group(0)
        labels.add(_key(match.group("label")))
        return ""

    return _DEFINITION.sub(drop, text), labels


def _link_end(text: str, at: int, label: str, labels: set[str]) -> int | None:
    """Where the link or image whose text ends just before ``at`` ends, or None when it isn't one."""
    if text.startswith("(", at) and (inline := _INLINE.match(text, at)):
        return inline.end()
    reference = _LABEL.match(text, at) if text.startswith("[", at) else None
    if reference and _key(reference.group(1) or label) in labels:
        return reference.end()
    return at if _key(label) in labels else None


def _as_words(text: str, labels: set[str], *, code_spans: bool) -> str:
    """Every link in ``text`` as its text and every image as its alt text, found as CommonMark finds them: a
    stack of open brackets, closed by "]" and what follows it. With ``code_spans``, a code span, an autolink or
    raw HTML is read whole first, as CommonMark reads them; without, a backtick or "<" is a plain character."""
    out: list[str] = []
    opened: list[tuple[int, int]] = []  # (where its "[" is in out, where its text starts in text)
    i, n = 0, len(text)
    while i < n:
        char = text[i]
        if char == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            out.append(text[i:i + 2])
            i += 2
            continue
        if code_spans and char == "`":
            run = _BACKTICKS.match(text, i).end() - i  # type: ignore[union-attr]
            close = _closing(run).search(text, i + run)
            end = close.end() if close else i + run
            out.append(text[i:end])
            i = end
            continue
        if code_spans and char == "<" and (whole := _BEFORE_BRACKETS.match(text, i)):
            out.append(whole.group(0))
            i = whole.end()
            continue
        if char == "[" or (char == "!" and text.startswith("[", i + 1)):
            width = 1 if char == "[" else 2
            opened.append((len(out), i + width))
            out.append(text[i:i + width])
            i += width
            continue
        if char == "]" and opened:
            at, start = opened.pop()
            end = _link_end(text, i + 1, text[start:i], labels)
            if end is not None:
                words = "".join(out[at + 1:])
                del out[at:]
                out.append(words)
                i = end
                continue
        out.append(char)
        i += 1
    return "".join(out)


def _autolink_words(match: re.Match[str]) -> str:
    """An autolink's words, or nothing for a web or mail address."""
    space, uri = match.group(1), match.group(2)
    scheme, colon, rest = uri.partition(":")
    if not colon or rest.startswith("//") or scheme.lower() in _FOLLOWED:
        return ""
    return space + uri


def _without_web_addresses(text: str) -> str:
    """``text`` with no web address GitHub's autolinks would find in it, read as they read it: after backslash
    escapes and character references (https\\://, &#104;ttps://)."""
    read: list[str] = []
    source: list[tuple[int, int]] = []  # where in text each character read came from
    i, n = 0, len(text)
    while i < n:
        if text[i] == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            read.append(text[i + 1])
            source.append((i, i + 2))
            i += 2
            continue
        if text[i] == "&" and (reference := _REFERENCE.match(text, i)):
            value = html.unescape(reference.group(0))
            if value != reference.group(0):
                read.extend(value)
                source.extend([(i, reference.end())] * len(value))
                i = reference.end()
                continue
        read.append(text[i])
        source.append((i, i + 1))
        i += 1
    cuts = []
    for address in _WEB_ADDRESS.finditer("".join(read)):
        url = address.group(0)
        last = address.end() - (len(url) - len(url.rstrip(_TRAILING)))
        if last > address.start():
            cuts.append((source[address.start()][0], source[last - 1][1]))
    if not cuts:
        return text
    kept, at = [], 0
    for start, end in cuts:
        kept.append(text[at:max(start, at)])
        at = max(end, at)
    kept.append(text[at:])
    return "".join(kept)


def _cut(text: str, labels: set[str]) -> str:
    """``text`` with every link as its words, no code span the cut leaves with only spaces or punctuation, and
    no autolink or web address to follow."""
    text = _without_emptied_spans(_as_words(text, labels, code_spans=True), labels)
    text = _as_words(text, labels, code_spans=False)
    return _without_web_addresses(_AUTOLINK.sub(_autolink_words, text))


def _punctuation(char: str) -> bool:
    """Whether ``char`` is punctuation as CommonMark counts it: ASCII punctuation, or Unicode's (P or S)."""
    return char in _ESCAPABLE or unicodedata.category(char)[0] in "PS"


def _emptied(inside: str, labels: set[str]) -> bool:
    """Whether the cut changes a code span's ``inside`` and leaves only spaces and punctuation in it: inside a
    span, punctuation the cut leaves was part of the address."""
    words = _as_words(_as_words(inside, labels, code_spans=True), labels, code_spans=False)
    left = _without_web_addresses(_AUTOLINK.sub(_autolink_words, words))
    return left != inside and all(char.isspace() or _punctuation(char) for char in left)


def _rows(text: str, *, stripped: bool = True) -> list[tuple[int, int, int, int, bool]]:
    """Each line of ``text`` as (start, end, kind, block, fence): kind 0 goes on a paragraph, 1 starts a block
    and 2 is a block of one line; block numbers the fenced or indented code block the line is in (0: none), and
    fence says the line is that block's opening or closing fence. ``stripped``: the first line's indent goes, as
    it does once the words are stripped. A list item's words keep its indent:

        - Payments are slow.            a list item: its words start 2 in
                                        a blank line
            Calls to `...` dominate.    4 in: the item's words go on (code would be 2 + 4 in)
    """
    rows: list[tuple[int, int, int, int, bool]] = []
    fence: str | None = None
    code_at: int | None = None  # how far in the lines of an open indented code block are
    items: list[int] = []  # how far in the words of each open list item start
    blank, first, at, block = True, stripped, 0, 0
    for line in text.split("\n"):
        start, end, at = at, at + len(line), at + len(line) + 1
        if fence:
            closing = bool(_closing_fence(fence).match(line))
            rows.append((start, end, 1, block, closing))
            fence = None if closing else fence
            continue
        if not line.strip():
            rows.append((start, end, 1, 0, False))
            blank = True
            continue
        width = len(line) - len(line.lstrip(" \t"))
        indent = 0 if first else len(line[:width].expandtabs(4))  # the words are stripped: the first line's goes
        first, was_blank, blank = False, blank, False
        if code_at is not None and indent >= code_at:
            rows.append((start, end, 1, block, False))
            continue
        code_at = None
        marker = _LIST_ITEM.match(line, width)
        if was_blank or marker:
            while items and indent < items[-1]:
                items.pop()
        inner = items[-1] if items else 0
        if was_blank and indent >= inner + 4:
            code_at, block = inner + 4, block + 1
            rows.append((start, end, 1, block, False))
            continue
        if marker:
            rest = line[marker.end():]
            gap = len(rest) - len(rest.lstrip(" \t"))
            items.append(indent + marker.end() - width + (gap if 0 < gap <= 4 else 1))
        if opening := _FENCE.match(line):
            fence, block = opening.group(1), block + 1
            rows.append((start, end, 1, block, True))
            continue
        rows.append((start, end, 2 if _ONE_LINE.match(line) else 1 if _BLOCK_START.match(line) else 0, 0, False))
    return rows


def _lines(text: str) -> list[tuple[int, int, bool, int, bool]]:
    """Each line of ``text`` as (start, end, code, last, cells): whether it's in a fenced or indented code
    block, where a code span opened on it closes by at the latest (where its paragraph, heading or table row
    ends), and whether it's a table row, whose "|" ends a cell."""
    rows = _rows(text)
    lines: list[tuple[int, int, bool, int, bool]] = []
    last = len(text)
    for k in range(len(rows) - 1, -1, -1):
        start, end, kind, block, _ = rows[k]
        if block or kind == 2 or k == len(rows) - 1 or rows[k + 1][3] or rows[k + 1][2]:
            last = end
        lines.append((start, end, bool(block), last, kind == 2 and text[start:end].lstrip(" \t").startswith("|")))
    return lines[::-1]


def _code_spans(text: str) -> list[tuple[int, int, int]]:
    """Each code span in ``text`` as (start, end, backticks), read as CommonMark reads them: past escapes, with
    an autolink or raw HTML read whole, closed by a run of as many backticks in the same paragraph, heading or
    table cell, and none in a code block: what's in one is code, not spans."""
    spans, i = [], 0
    for start, end, code, last, cells in _lines(text):
        if code or i > end:
            continue
        i = max(i, start)
        while i < end:
            char = text[i]
            if char == "\\" and i + 1 < end and text[i + 1] in _ESCAPABLE:
                i += 2
                continue
            if char == "`":
                run = _BACKTICKS.match(text, i).end() - i  # type: ignore[union-attr]
                limit = last
                if cells:
                    limit = cell.start() if (cell := _CELL_END.search(text, i + run, end)) else end
                close = _closing(run).search(text, i + run, limit)
                if close:
                    spans.append((i, close.end(), run))
                i = close.end() if close else i + run
                continue
            whole = _BEFORE_BRACKETS.match(text, i, last) if char == "<" else None
            i = whole.end() if whole else i + 1
    return spans


def _may_address(kept: str, before: bool) -> bool:
    """Whether the words at the end of ``kept``, back to a space, may hold a web address (``before``: whether
    those kept before it did), which would run on into words joined to it."""
    space = max(kept.rfind(" "), kept.rfind("\n"), kept.rfind("\t"))
    return bool(_MAY_ADDRESS.search(kept, space + 1)) or (space < 0 and before)


def _without_emptied_spans(text: str, labels: set[str]) -> str:
    """``text`` with no code span the cut would leave with only spaces or punctuation in it, each gone with one
    space next to it, so no two spaces are left where one was and no two words are joined:

        Calls to `https://x.example/a` dominate.   the space before goes with it
        `https://x.example/a` is down              first on its line: the space after
        to `https://x.example/a`v2 now             stuck to the word after it: no space goes
        endpoint`https://x.example/a`dominates     stuck to words on both sides: a space in its place

    A span whose going would start its line with a fence or a definition stays, so the lines after it read
    as they did.
    """
    kept: list[str] = []
    at, n = 0, len(text)
    tail = ""  # the last character kept
    address = False  # whether the words kept last, back to a space, may hold a web address
    head: str | None = ""  # what's kept of the current line, while it's short enough to start a fence or definition
    for start, end, run in _code_spans(text):
        if not _emptied(text[start + run:end - run], labels):
            continue
        piece, put = text[at:start], ""
        before, after = piece[-1:] or tail, text[end:end + 1]
        stuck = bool(after) and not after.isspace()  # what follows would join what's before
        if before == " " and piece:
            if not (after.isalnum() or stuck and _may_address(piece[:-1], address)):
                piece = piece[:-1]
        elif not before or before.isspace():
            end += after == " "
        elif stuck and ((before.isalnum() and after.isalnum()) or (before == "]" and after in "([")
                        or _may_address(piece, address)):
            put = " "
        newline = piece.rfind("\n")
        line = piece[newline + 1:] + put if newline >= 0 else None if head is None else head + piece + put
        line = line if line is not None and len(line) <= 2048 else None
        if line is not None:
            line_end = text.find("\n", end)
            rest = text[end:line_end if line_end >= 0 else n]
            if _FENCE.match(line + rest) or _DEFINITION_START.match(line + rest):
                continue
        kept += [piece, put]
        tail, head, at = put or piece[-1:] or tail, line, end
        address = not put and _may_address(piece, address)
    if not kept:
        return text
    kept.append(text[at:])
    return "".join(kept)


def _origins(before: str, after: str) -> list[int] | None:
    """For each line of ``after``, what the cut made of ``before``, the line of ``before`` it was; or None where
    that isn't known.

    A definition goes with its whole lines; one at the end of the words leaves an empty line in place of its
    first. Apart from those, the cut puts in no line break and takes one only where a link or code span ran over
    two lines. So where ``after`` has as many lines as the definitions leave, each is the line it was.
    """
    count = before.count("\n") + 1
    taken = bytearray(count)  # the lines of ``before`` the definitions take
    line, at = 0, 0
    for definition in _DEFINITION.finditer(before):
        if not definition.group("label").strip():
            continue
        line, at = line + before.count("\n", at, definition.start()), definition.start()
        breaks = definition.group(0).count("\n")
        first = line + (not definition.group(0).endswith("\n"))  # at the end of the words, its first line stays
        taken[first:first + breaks] = b"\x01" * breaks
    origins = [k for k in range(count) if not taken[k]]
    return origins if len(origins) == after.count("\n") + 1 else None


def _changed_lines(before: str, after: str, origins: list[int] | None) -> set[int]:
    """Which lines of ``after``, what the cut made of ``before``, aren't lines of ``before`` kept as they were.

    Each line is compared with the line it was (``origins``). Where that isn't known, the cut took line breaks,
    so each line of ``after`` is the line of ``before`` as many lines on as were taken above it: a shift from 0
    up to the lines taken in all, never falling from one line to the next. Of those shifts, the ones that keep
    the most lines as they were are taken. Past ``_ALIGNED`` pairs of a line and a shift to weigh, only a line
    found nowhere in ``before`` counts as changed, so a line that may have come that way stays.
    """
    old, new = before.split("\n"), after.split("\n")
    if origins is not None:
        return {k for k, line in enumerate(new) if line != old[origins[k]]}
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old, new = old[head:len(old) - tail], new[head:len(new) - tail]
    taken = len(old) - len(new)
    if taken < 0 or len(new) * (taken + 1) > _ALIGNED:
        came = set(old)
        return {head + k for k, line in enumerate(new) if line not in came}
    kept = [0] * (taken + 1)  # by the shift of the last line so far: the most lines kept as they were
    back: list[list[int]] = []  # by line, then by its shift: the shift of the line before it
    for k, line in enumerate(new):
        most, shifted, before_it, now = -1, 0, [], []
        for shift in range(taken + 1):
            if kept[shift] > most:
                most, shifted = kept[shift], shift
            before_it.append(shifted)
            now.append(most + (line == old[k + shift]))
        kept = now
        back.append(before_it)
    shift = kept.index(max(kept))
    changed = set()
    for k in range(len(new) - 1, -1, -1):
        if new[k] != old[k + shift]:
            changed.add(head + k)
        shift = back[k][shift]
    return changed


@lru_cache(maxsize=16)
def _quote_markers(depth: int) -> re.Pattern[str]:
    """Up to ``depth`` quote markers, where a line starts."""
    return re.compile(rf"^(?:[ \t]*>){{0,{depth}}}")


def _prefix(line: str) -> str:
    """The spaces and quote markers ``line`` starts with."""
    return line[:len(line) - len(line.lstrip(" \t>"))]


def _without_emptied_lines(before: str, after: str) -> str:
    """``after``, what the cut made of ``before``, with no line the cut left holding only a list or heading
    marker (the whole line goes), and no code block the cut left holding nothing but spaces and backticks (it
    goes with its fences; where it stood between two lines of words a blank line keeps them apart, and of two
    blank lines around it one goes; so does one the cut left with no line inside). A line or block that came that
    way stays, even where the same line or block comes again, and a marker in a code block is code:

        Hot endpoints:               Hot endpoints:
        - `https://x.example/a`  ->  (both lines go)
        - https://y.example/b

        Fenced:                      Fenced:
        ```                      ->
        https://x.example/a          after
        ```
        after
    """
    if after == before:
        return after
    lines = after.split("\n")
    # Where the cut leaves the first lines blank, the line first now was read after them: its indent still counts
    lead = len(lines) - len(after.lstrip(" \t\n").split("\n"))
    rows = _rows(after, stripped=lead <= len(before.split("\n")) - len(before.lstrip(" \t\n").split("\n")))
    markers = {k for k, line in enumerate(lines)
               if not rows[k][3] and line.strip(" \t>") and _MARKERS_ONLY.fullmatch(line)}
    blocks: dict[int, list[int]] = {}
    for k, row in enumerate(rows):
        if row[3]:
            blocks.setdefault(row[3], []).append(k)
    emptied = {}  # each block left with nothing but spaces and backticks: (its lines, the lines inside it)
    for numbered in blocks.values():
        # Inside a quote, a fenced block's lines start with the quote's markers
        fenced = rows[numbered[0]][4]
        if fenced and not _OPENING_FENCE.match(lines[numbered[0]]):
            continue
        quotes = _prefix(lines[numbered[0]]).count(">") if fenced else 0
        inside = [k for k in numbered if not rows[k][4]]
        if all(_BLANK_CODE.fullmatch(_quote_markers(quotes).sub("", lines[k], count=1)) for k in inside):
            emptied[numbered[0]] = (range(numbered[0], numbered[-1] + 1), inside)
    if not markers and not emptied:
        return after
    origins = _origins(before, after)
    changed = _changed_lines(before, after, origins)
    gone = markers & changed
    blanked: set[int] = set()  # where a gone block leaves a blank line
    for first, (span, inside) in emptied.items():
        # the cut changed a line inside it, or took one (a definition) from it
        took = origins is not None and origins[span[-1]] - origins[first] > len(span) - 1
        if took or not changed.isdisjoint(inside):
            gone.update(span)
            above, below = span.start - 1, span.stop
            if above >= 0 and below < len(lines):
                if lines[above].strip() and lines[below].strip():
                    blanked.add(first)
                elif not lines[above].strip() and not lines[below].strip():
                    gone.add(below)
    if not gone:
        return after
    kept = [_prefix(lines[k]).rstrip() if k in blanked else lines[k]
            for k in range(len(lines)) if k not in gone or k in blanked]
    return "\n".join(kept)


def _split_link_openings(text: str) -> str:
    """Every "](" whose "]" isn't escaped, split as "] (": nothing left can open a link."""
    out, at = [], 0
    for opening in re.finditer(r"\]\(", text):
        before = opening.start()
        while before > 0 and text[before - 1] == "\\":
            before -= 1
        if (opening.start() - before) % 2 == 0:  # an even run of backslashes escapes only itself
            out.append(text[at:opening.start() + 1] + " ")
            at = opening.start() + 1
    out.append(text[at:])
    return "".join(out)


def without_links(text: str) -> str:
    """``text`` with no link a person could follow or image a page could load (see the module's notes): a
    link keeps its text, an image its alt text. Words without any come back as they came."""
    if not _MAY_LINK.search(text):
        return text
    start = work = text.replace("\r\n", "\n").replace("\r", "\n")
    labels: set[str] = set()
    for _ in range(_MAX_PASSES):
        before = work
        work, found = _without_definitions(work)
        labels |= found
        work = _without_emptied_lines(before, _cut(work, labels))
        if work == before:
            break
    else:  # not settled: what can still open a link is a definition, an autolink or a web address, or a "]("
        work = _without_web_addresses(_AUTOLINK.sub(_autolink_words, _without_definitions(work)[0]))
        work = re.sub(r"\]:", "] :", work)
    work = _split_link_openings(work)
    return text if work == start else work.strip()


# A str field holding words a person reads before deciding: stored and read with no link or image in them.
NoLinks = Annotated[str, AfterValidator(without_links)]
