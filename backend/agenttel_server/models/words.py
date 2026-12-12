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
    `https://...` ................... dropped with its code span, and one space next to it, when the cut
                                      leaves only spaces in the span
    a "](" left over ................ split ("] ("), so it reads as words and opens no link

Link text is read with brackets inside it, escaped ones, code spans, raw HTML, a title and parentheses
nested in the URL (32 deep, as CommonMark's parsers read them), once with code spans and once with backticks
as plain characters, until nothing more changes. Whether a backtick opens a code span depends on what's around
the words (a fence, an HTML block, a table), so a web address inside one goes too. A code span the cut would
leave with only spaces in it goes whole, before the cut, with the space before it (else the one after), so the
words read as they do where a bare address went:

    Calls to `https://x.example/a` dominate.  ->  Calls to dominate.
    Run `curl https://x.example/a` now.       ->  Run `curl` now.     (something else is left: it stays)
    Align on ` ` then [x](https://...)        ->  Align on ` ` then x (only spaces before the cut: it stays)

A fenced or indented code block holds no code spans, so the cut leaves it as it leaves any code. Words with
none of these come back as they came.
"""

from __future__ import annotations

import html
import re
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
# of a quote or list item. An indented one starts 4 spaces or a tab in, after a blank line.
_FENCE = re.compile(r"[ \t>*+\-0-9.)]*(`{3,}(?![^\n]*`)|~{3,})")
_INDENTED = re.compile(r"(?: {4}|\t)[^\n]*(?:\n(?:(?: {4}|\t)[^\n]*|[ \t]*)(?=\n|\Z))*")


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
    """``text`` with every link as its words, and no autolink or web address to follow."""
    text = _as_words(text, labels, code_spans=True)
    text = _as_words(text, labels, code_spans=False)
    return _without_web_addresses(_AUTOLINK.sub(_autolink_words, text))


def _code_block_end(text: str, at: int) -> int | None:
    """Where the fenced or indented code block starting the line at ``at`` ends, or None when none does."""
    line_end = text.find("\n", at)
    line_end = len(text) if line_end < 0 else line_end
    if fence := _FENCE.match(text, at, line_end):
        close = _closing_fence(fence.group(1)).search(text, line_end)
        return close.end() if close else len(text)
    after_blank = at == 0 or not text[text.rfind("\n", 0, at - 1) + 1:at - 1].strip()
    indented = _INDENTED.match(text, at) if after_blank else None
    return indented.end() if indented else None


def _code_spans(text: str) -> list[tuple[int, int, int]]:
    """Each code span in ``text`` as (start, end, backticks), read as ``_as_words`` reads them, with a fenced
    or indented code block passed over whole: what's in one is code, not spans."""
    spans, i, n = [], 0, len(text)
    while i < n:
        if (i == 0 or text[i - 1] == "\n") and (block := _code_block_end(text, i)) is not None:
            i = max(block, i + 1)
            continue
        char = text[i]
        if char == "\\" and i + 1 < n and text[i + 1] in _ESCAPABLE:
            i += 2
            continue
        if char == "`":
            run = _BACKTICKS.match(text, i).end() - i  # type: ignore[union-attr]
            close = _closing(run).search(text, i + run)
            if close:
                spans.append((i, close.end(), run))
            i = close.end() if close else i + run
            continue
        whole = _BEFORE_BRACKETS.match(text, i) if char == "<" else None
        i = whole.end() if whole else i + 1
    return spans


def _without_emptied_spans(text: str, labels: set[str]) -> str:
    """``text`` with no code span the cut would leave with only spaces in it, each gone with one space next
    to it: the one before, else the one after, unless the span before took it.

        Calls to `https://x.example/a` dominate.      `https://x.example/a` is down.
                ^------------------------^                ^---------------------^
               the space before goes with it            no space before: the one after
    """
    kept, at = [], 0
    for start, end, run in _code_spans(text):
        inside = text[start + run:end - run]
        if not inside.strip() or _cut(inside, labels).strip():
            continue  # only spaces before the cut, or something left after it: the span stays
        if start > at and text[start - 1] == " ":
            start -= 1
        elif text.startswith(" ", end):
            end += 1
        kept.append(text[at:start])
        at = end
    if not kept:
        return text
    kept.append(text[at:])
    return "".join(kept)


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
        work = _cut(_without_emptied_spans(work, labels), labels)
        if work == before:
            break
    else:  # not settled: what can still open a link is a definition, an autolink or a web address, or a "]("
        work = _without_web_addresses(_AUTOLINK.sub(_autolink_words, _without_definitions(work)[0]))
        work = re.sub(r"\]:", "] :", work)
    work = _split_link_openings(work)
    return text if work == start else work.strip()


# A str field holding words a person reads before deciding: stored and read with no link or image in them.
NoLinks = Annotated[str, AfterValidator(without_links)]
