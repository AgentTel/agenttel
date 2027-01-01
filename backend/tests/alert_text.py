"""The alert-text checklist as a test helper: what every alert a person reads must say.

    an alert's title and body ──▶ alert_text_gaps(...) ──▶ the checklist items it misses, in Gap order
                                  assert_alert_text(...) ──▶ fails naming them

The page beside this file (tests/alert_text.md) says what each item asks and why. The caller states what the
message is about (``target``), whether it fires or resolves (``state``), the span its budget figure covers when
that's less than its SLO's window (``span``, as ``coverage_span`` words it), the budget left it reports
(``budget_left``) and the cause the agent found, if any (``cause``); the helper reads only the words.

    assert_alert_text(
        ("POST /pay on checkout is burning its availability budget (99.9%)", body),
        target=("POST /pay", "checkout", "99.9%"), state="firing", span="1.1 of 30 days", budget_left=0.62,
    )

It checks words, so it can be fooled by words placed to fool it. It is a floor for the text a person reads first,
not a proof the text is true: the tests of each message's figures do that.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import Enum
from typing import Literal

from agenttel_server.platform.slo.windows import MEASURED_OVER

State = Literal["firing", "resolved"]


class Gap(str, Enum):
    """One checklist item a message misses. The first five are the checklist; the last two are misreadings
    that have reached people before and must never again."""

    TARGET = "names its target"
    SPAN = "states the measured span"
    CLEAR_TIME = "gives the clear time with a zone"
    NEXT = "says what happens next"
    CAUSE = "gives its cause, or no cause line without one"
    STATE = "reads as its state"
    RUN_OUT = "never gives a spent budget a run-out time"


# A burn figure as format_burn writes it ("15×", "3.1×", "<0.01×"), or with an x beside burn words ("14.4x burn
# rate", "burning at 14.4x", "Burn rate: 14.4x"); not "2x the baseline" or "/v2x/".
_FIGURE = re.compile(r"(?<![\w/.])\d(?:[\d.,]*\d)?\s?(?:×|x(?![A-Za-z0-9]))")
_BURN_BEFORE = re.compile(r"\bburn(?:ing)?(?: rate)?(?: at| of| is| was|:)?\s*$", re.I)
# What a burn figure is measured over, after it and before the next one: "over the last hour", "over the past 6
# hours", "over 5 minutes", "over 1 h".
_OVER = re.compile(r"\bover (?:the (?:last|past) \w+|\d+(?:\.\d+)? ?(?:min|minutes?|h|hours?|d|days?)\b)", re.I)
_OVER_REACH = 40  # characters after a burn figure its span may sit in

# A clock time with its zone: "14:05 UTC", "2:05 p.m. GMT", "14:05 +05:30", "14:05:00Z", "14:05 (Europe/London)",
# "14:05 ET". A bare "14:05" has no zone and doesn't count, nor do "in about 2 hours", "19 minutes ago", the
# "-14:30" of "14:05-14:30", or a word in capitals that is no zone ("14:05 POST /pay").
_ZONES = (
    r"(?i:UTC|GMT)|(?:ET|PT|CT|MT|EST|EDT|CST|CDT|MST|MDT|PST|PDT|AKST|AKDT|HST|WET|WEST|CET|CEST|EET|EEST|BST|IST"
    r"|MSK|SGT|HKT|JST|KST|AEST|AEDT|ACST|AWST|NZST|NZDT)(?![A-Za-z])"
)
_OFFSET = r"[+-](?:[01]\d|2[0-3]):?[0-5]\d(?![\d:])"
_IANA = r"[A-Z][a-z]+/[A-Za-z_]+(?:/[A-Za-z_]+)?"
_ZONED_TIME = (
    rf"(?<![\d:])(?:1[0-2]|0?[1-9])\s?[AaPp]\.?[Mm]\.?\s\(?(?:{_ZONES}|{_OFFSET}|{_IANA})\)?"  # "3 PM ET"
    r"|(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d"
    r"(?:(?::[0-5]\d(?:\.\d+)?)?Z(?![A-Za-z])"  # ISO, "14:05:00Z"
    rf"|:[0-5]\d(?:\.\d+)?{_OFFSET}"  # ISO, "14:05:00+05:30": an offset with no space comes after seconds
    rf"|(?::[0-5]\d)?(?:\s?[AaPp]\.?[Mm]\.?)?\s\(?(?:{_ZONES}|{_OFFSET}|{_IANA})\)?)"
)
# The clear time: a zoned time right after what clears, lifts or ends, with at most two words between ("clears by
# 15:30 UTC", "lifts at around 14:05 UTC", "Freeze ends: 14:05 UTC", "until 2026-12-27T14:05:00Z"), so a time the
# alert started or was recorded at is not taken for it.
_CLEAR_TIME = re.compile(
    r"\b(?i:clear(?:s|ed)?|lift(?:s|ed)?|until|end(?:s|ed)?|resolved|recovered)\b:?"
    r"(?:\s+(?i:by|at|around|about|approximately|after|before|on|from)\b:?){0,2}"
    r"\s+(?:\d{4}-\d\d-\d\d[T ]|\d{1,2} [A-Z][a-z]{2,8} )?"
    rf"(?:{_ZONED_TIME})"
)
# What happens next: what the agent does, what holds until when, or what the reader is advised to do.
_NEXT = re.compile(
    r"\b(?:until|next|once|when it clears|can go ahead|safe to deploy|deploy with care|deploy fixes only"
    r"|hold deploys|no deploys|consider|approve|review"
    r"|will (?:be|send|check|page|clear|lift|hold|ask|try|retry|stop|resume|freeze|recheck|re-check))\b",
    re.I,
)
# The line that gives the likely cause: "Likely cause: a deploy of v1.2.3", "Cause: a deploy of v1.2.3". "because" is
# not one.
_CAUSE = re.compile(r"\bcause: *", re.I)
# Words that say a budget is still burning, which a message about something resolved never says: "was burning at
# 15×", a recap, is past.
_STILL_BURNING = re.compile(
    r"\b(?:is|are|still) burning\b|(?<!was )(?<!were )(?<!been )(?<!no longer )(?<!stopped )"
    r"\bburning (?:at|budget|its|their)\b|\bruns? out\b",
    re.I,
)
# A firing message never says it's resolved; "not resolved", "isn't resolved" and "unresolved" say it isn't.
_RESOLVED = re.compile(r"(?<!not )(?<!n't )(?<!never )\bresolved\b", re.I)
# A run-out time: "runs out in 1 min", "runs out at 14:06 UTC", "exhausts in 2 hours", "time to exhaustion: 1 min".
_RUN_OUT = re.compile(
    r"\b(?:runs?|running) out (?:in|at|by|around)\b|\bexhaust(?:s|ed)? (?:in|at|by)\b|\bexhaustion (?:in|at|by)\b"
    r"|\btime to exhaustion\b|\bout of budget (?:in|at|by)\b",
    re.I,
)
# A budget the words themselves say is spent, when the caller gives no budget left: "0% left", "0.0% of its budget
# left", "0% budget left", "no budget left", "its budget is spent".
_SPENT = re.compile(
    r"(?<![\d.])0(?:\.0+)?% (?:of (?:its|the) )?(?:budget )?left\b|\bno budget left\b|\bbudget is (?:spent|exhausted)\b",
    re.I,
)


def _text(message: str | tuple[str, str]) -> str:
    """A message as one text: a (title, body) pair is the title, then the body on the next line."""
    return message if isinstance(message, str) else "\n".join(message)


def measured_span_words(span: str) -> str:
    """The words a figure over ``span`` carries, from MEASURED_OVER (platform/slo/windows.py), with or without its
    brackets: "measured over 1.1 of 30 days"."""
    return MEASURED_OVER.format(span=span).strip(" ()")


def _names(text: str, name: str) -> bool:
    """``name`` in ``text`` as a whole name: "99%" isn't in "(99.99%)", nor "checkout" in "checkout-v2"; a name at
    the end of a sentence is."""
    return bool(name) and re.search(rf"(?<![\w.%/-]){re.escape(name)}(?![\w%/-]|\.\w)", text) is not None


def _burn_figures(text: str) -> list[re.Match[str]]:
    """Each burn figure: one with ×, or one with an x beside burn words."""
    return [
        m for m in _FIGURE.finditer(text)
        if m.group().endswith("×") or text.startswith(" burn", m.end()) or _BURN_BEFORE.search(text, 0, m.start())
    ]


def _states_span(text: str, span: str | None) -> bool:
    if span is not None and measured_span_words(span) not in text:
        return False
    figures = _burn_figures(text)
    for figure, after in zip(figures, [*figures[1:], None]):
        reach = figure.end() + _OVER_REACH if after is None else min(after.start(), figure.end() + _OVER_REACH)
        if not _OVER.search(text, figure.end(), reach):
            return False
    return True


def _reads_as(text: str, state: State) -> bool:
    if state == "resolved":
        return not _STILL_BURNING.search(text)
    return not _RESOLVED.search(text)


def _said(pattern: re.Pattern[str], text: str, names: Sequence[str]) -> bool:
    """Whether ``pattern`` is in ``text`` outside the target's own names: "POST /approve on review-api" says nothing
    of what's next, while "safe to deploy" still does on a service named "deploy"."""
    inside = [
        (at.start(), at.end()) for name in names if name for at in re.finditer(re.escape(name), text)
    ]
    return any(
        not any(start <= m.start() and m.end() <= end for start, end in inside) for m in pattern.finditer(text)
    )


def _gives_cause(text: str, cause: str | None, names: Sequence[str]) -> bool:
    """With a cause, a cause line that gives it; without one, no cause line: an empty one tells the reader nothing."""
    if cause is None:
        return not _said(_CAUSE, text, names)
    return any(text.startswith(cause, line.end()) for line in _CAUSE.finditer(text))


def alert_text_gaps(
    message: str | tuple[str, str],
    *,
    target: Sequence[str],
    state: State,
    span: str | None,
    budget_left: float | None = None,
    cause: str | None = None,
) -> list[Gap]:
    """The checklist items ``message`` misses, in Gap order; [] when it passes.

    ``target``: every name the message must carry (its service, its operation if any, and its SLO's target,
    "99.9%" or "99% under 250 ms", when it gives one SLO's figures). ``state``: "firing" for an alert, freeze or
    warning that starts or holds, "resolved" for one that clears or lifts. ``span``: what its budget figure covers
    when that's less than the SLO's window ("1.1 of 30 days"), None over the whole window or with no budget figure.
    ``budget_left``: the budget left it reports, 0 to 1; None if it reports none, when a budget is spent only if
    the words say so ("0% left"). ``cause``: the likely cause the agent found, as the message words it ("a deploy of
    v1.2.3"), None when it has none."""
    text = _text(message)
    spent = _SPENT.search(text) is not None if budget_left is None else budget_left <= 0
    checks = {
        Gap.TARGET: bool(target) and all(_names(text, name) for name in target),
        Gap.SPAN: _states_span(text, span),
        Gap.CLEAR_TIME: _CLEAR_TIME.search(text) is not None,
        Gap.NEXT: _said(_NEXT, text, target),
        Gap.CAUSE: _gives_cause(text, cause, target),
        Gap.STATE: _reads_as(text, state),
        Gap.RUN_OUT: not (spent and _RUN_OUT.search(text)),
    }
    return [gap for gap, passed in checks.items() if not passed]


def assert_alert_text(
    message: str | tuple[str, str],
    *,
    target: Sequence[str],
    state: State,
    span: str | None,
    budget_left: float | None = None,
    cause: str | None = None,
) -> None:
    """Fails naming each checklist item ``message`` misses (alert_text_gaps)."""
    gaps = alert_text_gaps(message, target=target, state=state, span=span, budget_left=budget_left, cause=cause)
    assert not gaps, f"{_text(message)!r} misses: " + "; ".join(gap.value for gap in gaps)


# How every burn alert and resolve message ends, with the time it gives left out.
_ENDINGS = re.compile(
    r" (?:If the burn stops now, it will clear by about (?:\d{1,2} [A-Z][a-z]{2} )?\d\d:\d\d UTC\."
    r"|Another alert will be sent if (?:it burns|one of them burns) again\.|No more alerts will be sent for (?:it|them)\.)$"
)
_CLEARED = re.compile(r"(?<= cleared) at (?:\d{1,2} [A-Z][a-z]{2} )?\d\d:\d\d UTC\b")


def figures_of(body: str) -> str:
    """A burn alert's or resolve message's body without what the clock decides: its ending (what happens next) and
    the time it cleared. Fails on one that doesn't end so. The times have their own tests
    (tests/test_alert_text.py)."""
    figures, ended = _ENDINGS.subn("", body)
    assert ended == 1, f"{body!r} doesn't say what happens next"
    return _CLEARED.sub("", figures)
