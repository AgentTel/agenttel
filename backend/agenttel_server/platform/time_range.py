"""The time range a page asks about: ``from`` and ``to``, ISO 8601 or relative to now.

    ?from=now-1h&to=now        the default (an endpoint may pick another window: the Report's is 7d)
    ?window=1h                 shorthand for the same (15m, 1h, 6h, 24h, 7d)
    ?from=2026-10-20T00:00:00Z&to=now-1d

    relative ──▶ now, now-<n>m, now-<n>h, now-<n>d
    rules ─────▶ from < to, at most 90 days, to no later than now (a client clock up to
                 a minute off is allowed either way: a to ahead of now is read as now, and
                 a from exactly 90 days before the client's now still fits)
    a value too large or too old for a date is a bad range, like any other; so is a from
    before 1970, older than any telemetry and than some stores can read

The server, not the caller, picks the store's resolution for the range.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

WINDOWS: dict[str, timedelta] = {
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}
DEFAULT_WINDOW = "1h"
MAX_RANGE = timedelta(days=90)
CLOCK_SKEW = timedelta(minutes=1)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

_RELATIVE = re.compile(r"^now(?:-(\d+)([mhd]))?$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


class TimeRangeError(ValueError):
    """A range the API answers with 422."""


_OUT_OF_RANGE = "is too far from now to be a time"


@dataclass(frozen=True)
class TimeRange:
    """[start, end) in UTC; ``window`` is the shorthand it was asked with, if any."""

    start: datetime
    end: datetime
    window: str | None = None

    @property
    def seconds(self) -> float:
        return (self.end - self.start).total_seconds()


def parse_time(value: str, now: datetime) -> datetime:
    """``now``, ``now-<n><m|h|d>`` or an ISO 8601 time (naive means UTC)."""
    text = value.strip()
    relative = _RELATIVE.match(text)
    if relative:
        amount, unit = relative.groups()
        if amount is None:
            return now
        try:
            return now - timedelta(**{_UNITS[unit]: int(amount)})
        except (OverflowError, ValueError):  # int() refuses a number of thousands of digits
            raise TimeRangeError(f"{value[:40]!r} {_OUT_OF_RANGE}") from None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise TimeRangeError(
            f"{value!r} is not a time: use ISO 8601 or now, now-15m, now-1h, now-7d",
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:  # 0001-01-01 at +14:00 is before the first date there is
        raise TimeRangeError(f"{value[:40]!r} {_OUT_OF_RANGE}") from None


def parse_time_range(
    from_: str | None = None,
    to: str | None = None,
    window: str | None = None,
    *,
    now: datetime | None = None,
    default_window: str = DEFAULT_WINDOW,
) -> TimeRange:
    """The range a request names. Raises TimeRangeError for one the API refuses.

    ``default_window`` (one of WINDOWS) is the range with no parameters, ending now, and
    the range before ``to`` when only ``to`` is given.
    """
    now = now or datetime.now(timezone.utc)
    if window is not None:
        if from_ is not None or to is not None:
            raise TimeRangeError("give either window or from and to, not both")
        if window not in WINDOWS:
            raise TimeRangeError(f"window must be one of {', '.join(WINDOWS)}")
        return TimeRange(start=now - WINDOWS[window], end=now, window=window)
    if from_ is None and to is None:
        return TimeRange(start=now - WINDOWS[default_window], end=now, window=default_window)

    end = parse_time(to, now) if to is not None else now
    try:
        start = parse_time(from_, now) if from_ is not None else end - WINDOWS[default_window]
    except OverflowError:  # the default window before a very old to
        raise TimeRangeError(f"{to!r} {_OUT_OF_RANGE}") from None
    if start < _EPOCH:
        raise TimeRangeError("from can't be before 1970")
    if end > now + CLOCK_SKEW:
        raise TimeRangeError("to is in the future")
    end = min(end, now)
    if start >= end:
        raise TimeRangeError("from must be before to")
    if end - start > MAX_RANGE + CLOCK_SKEW:
        raise TimeRangeError("a range covers at most 90 days")
    return TimeRange(start=start, end=end)
