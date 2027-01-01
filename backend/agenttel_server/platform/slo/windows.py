"""SLO maths over the SLI series: burn rates, budget, alerts, status.

Pure functions over SLI buckets (``TelemetryStore.sli_series``): no storage,
no clock. The definitions are the Google SRE Workbook's (ch. 2 and 5):

    bad ratio over W     = bad requests in W ÷ requests in W  (request-weighted)
    burn rate over W     = bad ratio over W ÷ (1 − objective)
    allowed bad requests = requests in the SLO window × (1 − objective)
    budget consumed      = bad requests in the SLO window ÷ allowed bad requests
    alert                = long AND short window both at or above the burn threshold

The objective is the share of requests an SLO promises (``SloDefinition.objective``): an
availability SLO's target, a latency SLO's own objective. Never a latency SLO's target, which
is its threshold in milliseconds.

``total`` and ``bad`` are floats (sums of span sampling weights), and ``bad`` is whatever
counts against the SLO: an SLI bucket has no ``bad``, so it has to be turned into counts first
(``definition.sli_counts``), and passing one straight in raises. A window
with no requests has no ratio: these functions return None ("No data"),
never 0, so a service that went quiet never looks healthy or burning.

Correction windows are removed by subtracting the buckets wholly inside them
from the window's bucket (``without``), so what they cover counts neither as
requests nor as bad requests, and nothing outside them is removed.

A window needs MIN_REQUESTS requests (``enough_requests``) before its budget, SLI or status says
anything: fewer is "No data", as none is, since a few requests can read as a full budget or a spent one.

A row fires on enough bad requests (MIN_LONG_BAD, MIN_SHORT_BAD), since one bad request
on a quiet service can burn at any rate, and when its long window is fully held. The fastest
row has one exception, for a real outage in a window that's only partly held (``may_fire_early``).

    sli_series(step = W) ─▶ one bucket per window ─┬─▶ burn_rate(bucket, objective)
                                                   ├─▶ budget_remaining(bucket, objective)
                                                   └─▶ burn_alerts({W: bucket}, objective)
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol


class SliCounts(Protocol):
    """The part of an SLI bucket these functions read."""

    total: float
    bad: float


# Bad requests a row's windows need before it can fire, however fast they burn.
MIN_LONG_BAD = 5.0
MIN_SHORT_BAD = 2.0
# Requests a window needs before its budget, SLI or status says anything: the same number, never a second one.
MIN_REQUESTS = MIN_LONG_BAD
# The fastest row can fire before its long window is held, after this much of it at this volume.
EARLY_FIRE_HELD = timedelta(minutes=15)
EARLY_FIRE_REQUESTS = 100.0
# What's left after subtracting counts, below this share of the window's count, is float residue.
# A sum drifts at most 2^-52 of itself per term: about 1e-11 over a month of minute buckets, so 1e-9
# is well clear. Fractional sampling weights can make a real count small, but it would take 1e9
# of them in the window, against a correction covering all but one, to fall below this.
SUBTRACTION_RESIDUE = 1e-9


@dataclass(frozen=True)
class Counts:
    """Requests and bad requests over some span of time (float sampling weights). ``held`` is the share
    of it that counts as time seen: what a correction left of its requests, or of its time if it holds
    none, and of an hour still running the part that has passed. So a span corrections took out doesn't
    read as a quiet one."""

    total: float
    bad: float
    held: float = field(default=1.0, compare=False)


def without(window: SliCounts, excluded: Iterable[SliCounts]) -> Counts:
    """The window's counts minus the counts of correction windows inside it."""
    total, bad = window.total, window.bad
    for part in excluded:
        total -= part.total
        bad -= part.bad
    # Float sums can drift a hair either side of zero: below it is no negative count, above it no count.
    total = total if total > window.total * SUBTRACTION_RESIDUE else 0.0
    bad = bad if bad > window.bad * SUBTRACTION_RESIDUE else 0.0
    return Counts(total=total, bad=min(bad, total))


def enough_requests(counts: SliCounts | None) -> bool:
    """Whether a window holds enough requests (MIN_REQUESTS) to measure: fewer is "No data"."""
    return counts is not None and counts.total >= MIN_REQUESTS


def bad_ratio(counts: SliCounts) -> float | None:
    """Bad requests ÷ requests, or None when there were no requests."""
    if counts.total <= 0:
        return None
    return min(counts.bad / counts.total, 1.0)


def burn_rate(counts: SliCounts, objective: float) -> float | None:
    """How fast the budget burns: 1.0 spends exactly the budget over the SLO window."""
    ratio = bad_ratio(counts)
    if ratio is None or not 0.0 < objective < 1.0:  # an objective out of range allows no ratio
        return None
    return ratio / (1.0 - objective)


def burn_or_none(value: object) -> float | None:
    """A burn rate read from a dict or action params: None stays None, no rate is not zero."""
    return None if value is None else float(value)  # type: ignore[arg-type]


def format_burn(rate: float) -> str:
    """A burn rate for a sentence, as the screens show it (formatBurn): fewer decimals as it grows, with
    the digits that matter near 1, and no trailing zeros: "0.17×", "1.03×", "1.5×", "6.2×", "5×", "14×".
    "0×" for none, "<0.01×" under 0.005, and a half rounds up, as there; a dash for no figure."""
    if not math.isfinite(rate) or rate < 0:
        return "—"
    if rate == 0:
        return "0×"
    if rate < 0.005:
        return "<0.01×"
    digits = 2 if rate < 2 else 1 if rate < 9.95 else 0
    shown = str(Decimal(rate).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))
    return f"{shown.rstrip('0').rstrip('.') if '.' in shown else shown}×"


def format_budget_left(fraction: float) -> str:
    """The budget left, from a 0 to 1 fraction, as the screens show it (formatBudgetLeft): "74.9%",
    and "0%" once it's spent, as an overspent budget is still 0% left. A half rounds up, as there."""
    if fraction <= 0:
        return "0%"
    return f"{Decimal(min(fraction, 1.0) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def _round_half_up(value: float) -> int:
    """A non-negative figure to a whole number, a half rounding up, as Math.round does on the screens."""
    return int(Decimal(value).to_integral_value(rounding=ROUND_HALF_UP))


def coverage_span(covered_from: datetime | None, window_days: int, at: datetime) -> str | None:
    """How much of its window a budget measured from ``covered_from`` to ``at`` covers, as the SLO page
    writes it (format.ts historyAmount and formatCoverage's rule): "1.1 of 30 days", "18 hours of 30
    days", "15 minutes of 7 days", "1 of 30 days" from 23.7 hours. A day or more to one decimal, 10 days
    or more whole, a half rounding up, as there. None with no start, and when the span, as rounded for
    reading, is the whole window: nothing worth saying. Both suites read the same cases
    (frontend/src/lib/__tests__/coverage-span-cases.json)."""
    if covered_from is None:
        return None
    # Whole milliseconds, as a Date holds them on the screens; a time saved without a zone is UTC
    start, end = (t if t.tzinfo else t.replace(tzinfo=timezone.utc) for t in (covered_from, at))
    ms = max(0, (end - start) // timedelta(milliseconds=1))
    hours = ms / 3_600_000
    days = 0.0
    if hours < 1:
        minutes = max(1, _round_half_up(ms / 60_000))
        amount = f"{minutes} {'minute' if minutes == 1 else 'minutes'}"
    elif _round_half_up(hours) < 24:
        whole = _round_half_up(hours)
        amount = f"{whole} {'hour' if whole == 1 else 'hours'}"
    else:
        exact = hours / 24
        rounded = Decimal(exact).quantize(Decimal(1) if exact >= 9.95 else Decimal("0.1"), rounding=ROUND_HALF_UP)
        days = float(rounded)
        # "4.5", "1" for 1.0, as a number reads there; days share the window's unit
        amount = str(int(rounded)) if rounded == rounded.to_integral_value() else str(rounded)
    if days >= window_days:
        return None
    return f"{amount} of {window_days} {'day' if window_days == 1 else 'days'}"


# What follows "{left} left" in a message whose budget covers less than its SLO's window (coverage_span).
MEASURED_OVER = " (measured over {span})"


def measured_over(span: str | None) -> str:
    """The words a budget left is followed by when it covers less than its SLO's window: " (measured over
    1.1 of 30 days)" for "Its budget is down to 17.7% left (measured over 1.1 of 30 days)"; "" over the
    whole window, or with no span."""
    return MEASURED_OVER.format(span=span) if span else ""


# The same span when the budget figure already sits in brackets: it goes inside them, after a comma.
MEASURED_OVER_INSIDE = ", measured over {span}"


def measured_over_inside(span: str | None) -> str:
    """The words a budget left already in brackets is followed by inside them: ", measured over 1.1 of 30 days"
    for "(4.2% remaining, measured over 1.1 of 30 days)"; "" over the whole window, or with no span."""
    return MEASURED_OVER_INSIDE.format(span=span) if span else ""


def measured_over_field(span: str | None) -> dict[str, object]:
    """That span in data a tool or the model reads rather than words: ``{"measured_over": "1.1 of 30 days"}``,
    beside the budget left it's of; nothing over the whole window, so the field is left out."""
    return {"measured_over": span} if span else {}


def format_window(hours: float) -> str:
    """A burn window's length for "over the last …": "hour" for one hour, else "6 hours", "72 hours", as the
    SLO page's burn rows name them by their long window ("72 h / 6 h alert")."""
    return "hour" if hours == 1 else f"{hours:g} hours"


def format_clock(at: datetime, now: datetime) -> str:
    """A time for a sentence read elsewhere, with its zone: "14:52 UTC", or "1 Jan 02:30 UTC" on another day than
    ``now``'s."""
    at, now = at.astimezone(timezone.utc), now.astimezone(timezone.utc)
    clock = f"{at:%H:%M} UTC"
    return clock if at.date() == now.date() else f"{at.day} {at:%b} {clock}"


def burn_words(rate: float | None, digits: int | None = None, *, served_none: bool = False) -> str:
    """A burn rate for a sentence: a quiet hour is said in words, never "0.0x" or "Nonex".
    ``served_none``: an SLO's hour that served nothing while spans its rule leaves out went on
    (SloBudget.served_none_last_hour), said as served none."""
    if rate is None:
        return "no requests served in the last hour" if served_none else "no requests in the last hour"
    return format_burn(rate) if digits is None else f"{rate:.{digits}f}×"


def budget_remaining(slo_window: SliCounts, objective: float) -> float | None:
    """Fraction of the error budget left over the SLO window, 0 to 1."""
    rate = burn_rate(slo_window, objective)
    if rate is None:
        return None
    return max(0.0, 1.0 - rate)


def allowed_bad(total: float, objective: float) -> float:
    """How many of ``total`` requests the objective lets be bad: the budget, as a count."""
    return total * (1.0 - objective)


def requests_to_recover(slo_window: SliCounts, objective: float) -> int | None:
    """How many more good requests bring a spent budget back above 0%, while nothing leaves its window (as on
    its first day): 0 when some is left, None with no requests or no budget to go by. ``bad`` requests are
    allowed by ``bad ÷ (1 − objective)`` of them, where the budget reads exactly 0%, so it takes one over that."""
    if burn_rate(slo_window, objective) is None:
        return None
    # Rounded first: 5 ÷ (1 − 0.99) is a hair under 500 as a float
    return max(0, math.floor(round(slo_window.bad / (1.0 - objective) - slo_window.total, 6)) + 1)


def hours_to_serve(requests: float, slo_window: SliCounts, held: timedelta) -> float | None:
    """How long ``requests`` more take at the average rate of what the window holds, served over ``held``;
    None with no rate to go by."""
    hours = held / timedelta(hours=1)
    if slo_window.total <= 0 or hours <= 0:
        return None
    return requests * hours / slo_window.total


def can_fire(threshold: float, objective: float) -> bool:
    """Whether any traffic can reach a burn threshold at this objective: a full outage burns at
    1 ÷ (1 − objective), so at 90% a 14.4x row can't fire, however bad things get."""
    return threshold * (1.0 - objective) <= 1.0


def budget_minutes_remaining(remaining: float | None, objective: float, window_days: int) -> float | None:
    """The remaining budget expressed as minutes of full outage."""
    if remaining is None:
        return None
    return remaining * (1.0 - objective) * window_days * 24 * 60


@dataclass(frozen=True)
class BurnAlertWindow:
    """One row of the multiwindow, multi-burn-rate table."""

    severity: str
    long: timedelta
    short: timedelta
    threshold: float


def alert_windows(table: Iterable[Mapping[str, object]]) -> list[BurnAlertWindow]:
    """Rows of ``BURN_RATE_ALERT_WINDOWS`` (benchmarks) as typed windows."""
    return [
        BurnAlertWindow(
            severity=str(row["severity"]),
            long=timedelta(hours=float(row["long_window_hours"])),  # type: ignore[arg-type]
            short=timedelta(minutes=float(row["short_window_minutes"])),  # type: ignore[arg-type]
            threshold=float(row["burn_rate"]),  # type: ignore[arg-type]
        )
        for row in table
    ]


def shown_burn(rate: float | None, threshold: float) -> float | None:
    """A row's rate as displayed, to 4 places. One just under the threshold stays under it:
    a rate that reads as at the threshold always fires, and one that fires always reads so."""
    if rate is None:
        return None
    shown = round(rate, 4)
    return round(threshold - 0.0001, 4) if rate < threshold <= shown else shown


def needed_windows(windows: Iterable[BurnAlertWindow]) -> set[timedelta]:
    """Every long and short window the alert table needs counts for."""
    return {w for row in windows for w in (row.long, row.short)}


@dataclass(frozen=True)
class BurnRow:
    """One row of the table as measured. A burn rate is None when its window had no requests.
    ``covered``: the row's long window is fully held. ``enough_traffic``: its windows hold
    enough bad requests to act on. It fires with both, or early (``may_fire_early``)."""

    window: BurnAlertWindow
    long_burn: float | None
    short_burn: float | None
    firing: bool
    covered: bool = True
    enough_traffic: bool = True


def enough_bad(long_counts: SliCounts | None, short_counts: SliCounts | None) -> bool:
    """Whether a row's windows hold enough bad requests to fire on."""
    return (
        long_counts is not None and short_counts is not None
        and long_counts.bad >= MIN_LONG_BAD and short_counts.bad >= MIN_SHORT_BAD
    )


def may_fire_early(row: BurnAlertWindow, counts: SliCounts | None, objective: float, held: timedelta) -> bool:
    """A row whose long window is only partly held can still fire on a real outage: at least
    EARLY_FIRE_HELD held at EARLY_FIRE_REQUESTS or more, burning fast enough that the row's
    whole share of the budget (threshold × long window) is already spent in what's held."""
    if counts is None or not EARLY_FIRE_HELD <= held < row.long or counts.total < EARLY_FIRE_REQUESTS:
        return False
    burn = burn_rate(counts, objective)
    return burn is not None and burn * (held / row.long) >= row.threshold


def burn_rows(
    counts_by_window: Mapping[timedelta, SliCounts],
    objective: float,
    windows: Iterable[BurnAlertWindow],
    covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
) -> list[BurnRow]:
    """Every row of the table with its burn rates and whether it fires: its long window is
    fully held (in ``covered``; None means all are, ``early`` lists any let through before
    that), its long and short windows both burn at or above the threshold, and they hold
    enough bad requests.

    A window with no requests (or missing counts) has no burn rate and can't fire: no
    data is not an outage. Nor can a row whose long window isn't held: minutes of data
    aren't an hour's burn. Rows keep the table's order (most severe first).
    """
    rows: list[BurnRow] = []
    for row in windows:
        long_counts = counts_by_window.get(row.long)
        short_counts = counts_by_window.get(row.short)
        long_burn = burn_rate(long_counts, objective) if long_counts is not None else None
        short_burn = burn_rate(short_counts, objective) if short_counts is not None else None
        held = covered is None or row.long in covered
        enough = enough_bad(long_counts, short_counts)
        firing = (
            (held or row.long in early) and enough
            and long_burn is not None and short_burn is not None
            and long_burn >= row.threshold and short_burn >= row.threshold
        )
        rows.append(BurnRow(
            window=row, long_burn=long_burn, short_burn=short_burn, firing=firing, covered=held, enough_traffic=enough,
        ))
    return rows


def burn_alerts(
    counts_by_window: Mapping[timedelta, SliCounts],
    objective: float,
    windows: Iterable[BurnAlertWindow],
    covered: Collection[timedelta] | None = None,
    early: Collection[timedelta] = (),
) -> list[dict[str, object]]:
    """The rows of ``burn_rows`` that fire, as alerts."""
    return [
        {
            "severity": row.window.severity,
            "threshold": row.window.threshold,
            "long_window_hours": row.window.long.total_seconds() / 3600,
            "short_window_minutes": row.window.short.total_seconds() / 60,
            "long_burn_rate": row.long_burn,
            "short_burn_rate": row.short_burn,
            "covered": row.covered,
        }
        for row in burn_rows(counts_by_window, objective, windows, covered, early)
        if row.firing
    ]


@dataclass(frozen=True)
class WindowWalk:
    """What an SLO's window holds now, an hour at a time oldest first, to run forward. Hours before
    the operation had traffic hold nothing, so nothing leaves with them."""

    window: Counts
    leaving: Sequence[Counts]
    objective: float

    def hours_left(self, burn: float | None, volume: float) -> float | None:
        """Hours until the budget is gone if ``volume`` requests an hour keep arriving at this burn:
        each hour takes off the hour leaving and adds one at that rate, until bad / total reaches
        1 − objective. None if it doesn't get there. The window rolls, so what happens next depends
        on what's in it: after a fresh burst nothing old is leaving, and an old burst is about to
        give back what it took."""
        allowed = 1.0 - self.objective
        if burn is None or burn <= 0 or volume <= 0 or allowed <= 0:
            return None
        total, bad = self.window.total, self.window.bad
        if total > 0 and bad / total >= allowed:
            return 0.0
        arriving_bad = min(1.0, burn * allowed) * volume
        for elapsed, hour in enumerate(self.leaving):
            gain_total, gain_bad = volume - hour.total, arriving_bad - hour.bad
            next_total, next_bad = total + gain_total, bad + gain_bad
            # The margin: a steady burn of exactly 1 only ever reads as equal, in floats either way.
            if next_total > 0 and next_bad / next_total > allowed * (1.0 + 1e-9):
                return elapsed + (allowed * total - bad) / (gain_bad - allowed * gain_total)  # inside the hour
            total, bad = next_total, next_bad
        return None


def even_window(remaining: float, window_days: int) -> WindowWalk:
    """A window with this much budget left and no hours to read, for a rate only being supposed, or a
    read that failed: its bad requests spread evenly, which is all that says about it."""
    # Burn and budget left are ratios of the allowed share, so its size doesn't matter unless every
    # request fails: at 1% a burn over 100 would be capped. This leaves room for any burn.
    objective = 1.0 - 1e-6
    hours = window_days * 24
    bad = (1.0 - remaining) * (1.0 - objective)
    return WindowWalk(Counts(float(hours), bad * hours), [Counts(1.0, bad)] * hours, objective)
