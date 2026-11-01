"""The ``from``/``to``/``window`` query parameters, shared by the pages that show a time range.

    requested_range ─────▶ the last hour by default (Services, a service's page, Topology)
    requested_range_7d ──▶ the last 7 days by default (the Report and its activity counts)
    optional_range ──────▶ None when the request names no range (the trace lists, whose
                           default is to widen until they have enough)

All come from one parser (``platform/time_range.py``); a range it refuses is a 422.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Query

from agenttel_server.platform.time_range import WINDOWS, TimeRange, TimeRangeError, parse_time_range


def _range_dependency(default_window: str) -> Callable[..., Awaitable[TimeRange]]:
    """A dependency reading the range, ``default_window`` before ``to`` when ``from`` isn't given."""
    if default_window not in WINDOWS:
        raise ValueError(f"default_window must be one of {', '.join(WINDOWS)}")

    async def requested(
        from_: str | None = Query(
            None, alias="from", description="Start: ISO 8601, or now-15m, now-1h, now-4h, now-24h, now-7d, ... "
            f"(units m, h, d). Default now-{default_window}, or {default_window} before `to` when only `to` is given.",
        ),
        to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>. Default now."),
        window: str | None = Query(
            None, description=f"Shorthand for from=now-<window>&to=now: one of {', '.join(WINDOWS)}.",
        ),
    ) -> TimeRange:
        try:
            return parse_time_range(from_, to, window, default_window=default_window)
        except TimeRangeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    return requested


requested_range = _range_dependency("1h")
requested_range_7d = _range_dependency("7d")


async def optional_range(
    from_: str | None = Query(
        None, alias="from", description="Start: ISO 8601, or now-15m, now-1h, now-7d, ... (units m, h, d). "
        "One hour before `to` when only `to` is given.",
    ),
    to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>. Default now."),
) -> TimeRange | None:
    """The range the request names, or None when it names none."""
    if from_ is None and to is None:
        return None
    try:
        return parse_time_range(from_, to)
    except TimeRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
