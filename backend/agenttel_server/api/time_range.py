"""The ``from``/``to``/``window`` query parameters, shared by the pages that show a time range.

Rules in ``platform/time_range.py``; a range it refuses is a 422.
"""

from __future__ import annotations

from fastapi import HTTPException, Query

from agenttel_server.platform.time_range import WINDOWS, TimeRange, TimeRangeError, parse_time_range


async def requested_range(
    from_: str | None = Query(
        None, alias="from", description="Start: ISO 8601, or now-15m, now-1h, now-4h, now-24h, now-7d, ... "
        "(units m, h, d). Default now-1h.",
    ),
    to: str | None = Query(None, description="End: ISO 8601, now or now-<n><m|h|d>. Default now."),
    window: str | None = Query(
        None, description=f"Shorthand for from=now-<window>&to=now: one of {', '.join(WINDOWS)}.",
    ),
) -> TimeRange:
    try:
        return parse_time_range(from_, to, window)
    except TimeRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
