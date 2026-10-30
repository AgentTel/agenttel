"""SLO maths over the SLI series: burn rates, budget, alerts, status.

Pure functions over SLI buckets (``TelemetryStore.sli_series``): no storage,
no clock. The definitions are the Google SRE Workbook's (ch. 2 and 5):

    error ratio over W   = errors in W ÷ requests in W        (request-weighted)
    burn rate over W     = error ratio over W ÷ (1 − target)
    budget consumed      = errors in the SLO window ÷ (requests in it × (1 − target))
    alert                = long AND short window both at or above the burn threshold

``total`` and ``errors`` are floats (sums of span sampling weights). A window
with no requests has no ratio: these functions return None ("No data"),
never 0, so a service that went quiet never looks healthy or burning.

Correction windows are removed by subtracting the buckets that cover them
from the window's bucket (``without``), so they count neither as requests
nor as errors.

    sli_series(step = W) ─▶ one bucket per window ─┬─▶ burn_rate(bucket, target)
                                                   ├─▶ budget_remaining(bucket, target)
                                                   └─▶ burn_alerts({W: bucket}, target)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol


class SliCounts(Protocol):
    """The part of an SLI bucket these functions read."""

    total: float
    errors: float


@dataclass(frozen=True)
class Counts:
    """Requests and errors over some span of time (float sampling weights)."""

    total: float
    errors: float


def without(window: SliCounts, excluded: Iterable[SliCounts]) -> Counts:
    """The window's counts minus the counts of correction windows inside it."""
    total, errors = window.total, window.errors
    for part in excluded:
        total -= part.total
        errors -= part.errors
    # Float sums can drift a hair below zero; never report negative counts.
    return Counts(total=max(total, 0.0), errors=min(max(errors, 0.0), max(total, 0.0)))


def error_ratio(counts: SliCounts) -> float | None:
    """Errors ÷ requests, or None when there were no requests."""
    if counts.total <= 0:
        return None
    return min(counts.errors / counts.total, 1.0)


def burn_rate(counts: SliCounts, target: float) -> float | None:
    """How fast the budget burns: 1.0 spends exactly the budget over the SLO window."""
    ratio = error_ratio(counts)
    if ratio is None or not 0.0 < target < 1.0:  # a target out of range allows no ratio
        return None
    return ratio / (1.0 - target)


def burn_or_none(value: object) -> float | None:
    """A burn rate read from a dict or action params: None stays None, no rate is not zero."""
    return None if value is None else float(value)  # type: ignore[arg-type]


def burn_words(rate: float | None, digits: int = 1) -> str:
    """A burn rate for a sentence: a quiet hour is said in words, never "0.0x" or "Nonex"."""
    return "no requests in the last hour" if rate is None else f"{rate:.{digits}f}x"


def budget_remaining(slo_window: SliCounts, target: float) -> float | None:
    """Fraction of the error budget left over the SLO window, 0 to 1."""
    rate = burn_rate(slo_window, target)
    if rate is None:
        return None
    return max(0.0, 1.0 - rate)


def latency_budget_remaining(burn: float) -> float:
    """Budget left for a latency SLO at burn ``p99 ÷ target``: all of it while the
    p99 is within the target, then less by the overshoot (empty at twice the target)."""
    return 1.0 if burn <= 1.0 else max(0.0, 1.0 - (burn - 1.0))


def budget_minutes_remaining(remaining: float | None, target: float, window_days: int) -> float | None:
    """The remaining budget expressed as minutes of full outage."""
    if remaining is None:
        return None
    return remaining * (1.0 - target) * window_days * 24 * 60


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
    """One row of the table as measured. A burn rate is None when its window had no requests."""

    window: BurnAlertWindow
    long_burn: float | None
    short_burn: float | None
    firing: bool


def burn_rows(
    counts_by_window: Mapping[timedelta, SliCounts],
    target: float,
    windows: Iterable[BurnAlertWindow],
) -> list[BurnRow]:
    """Every row of the table with its burn rates and whether it fires: its long and
    short windows both burn at or above the threshold.

    A window with no requests (or missing counts) has no burn rate and can't fire: no
    data is not an outage. Rows keep the table's order (most severe first).
    """
    rows: list[BurnRow] = []
    for row in windows:
        long_counts = counts_by_window.get(row.long)
        short_counts = counts_by_window.get(row.short)
        long_burn = burn_rate(long_counts, target) if long_counts is not None else None
        short_burn = burn_rate(short_counts, target) if short_counts is not None else None
        firing = (
            long_burn is not None and short_burn is not None
            and long_burn >= row.threshold and short_burn >= row.threshold
        )
        rows.append(BurnRow(window=row, long_burn=long_burn, short_burn=short_burn, firing=firing))
    return rows


def burn_alerts(
    counts_by_window: Mapping[timedelta, SliCounts],
    target: float,
    windows: Iterable[BurnAlertWindow],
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
        }
        for row in burn_rows(counts_by_window, target, windows)
        if row.firing
    ]


def hours_until_exhausted(remaining: float | None, burn: float | None, window_days: int) -> float | None:
    """Hours until the budget is gone at the current burn rate; None if it isn't burning down."""
    if remaining is None or burn is None or burn <= 0:
        return None
    # At burn rate b the whole budget lasts window/b; the remaining part lasts remaining × window/b.
    return remaining * window_days * 24 / burn
