"""The Reliability Report.

    GET /api/report?from&to ─▶ every SLO's result over the range, built from the telemetry
                               store (platform/report.py); 7 days by default
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from agenttel_server.api.schemas import ReportEnvelope
from agenttel_server.api.telemetry_errors import STORE_NOT_ANSWERING
from agenttel_server.api.time_range import requested_range_7d
from agenttel_server.platform.report import build_report
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.time_range import TimeRange

router = APIRouter()


@router.get(
    "",
    summary="Reliability report over a range",
    description="Every SLO's result over the range (from/to or window; the last 7 days by default, "
    "`to` alone gives the 7 days before it; [from, to) in UTC, at most 90 days), with each "
    "service's summary over the same range. An SLO is met when its SLI (correction windows "
    "removed) is at least its objective: availability for an availability SLO, the share of requests "
    "under the threshold for a latency SLO. `sli` is over the range; `sli_now` is over the SLO's own "
    "window as of the last measurement, the figure on its page. "
    "An SLO with no requests in the range is no_data, and one whose own history (from its first "
    "request) starts less than 24 h before `to` is warming_up: both are listed in "
    "summary.not_counted, never as met or missed. SLOs created at or after `to` are left out. `covered_from` is the telemetry "
    "store's history start when it falls inside the range. Each SLO carries one UTC day per "
    "entry of `days`, its status now from its saved budget, and a structured `note`. "
    "Order: `slos` as the page shows them, missed first, then not counted (warming_up, then "
    "no_data), then met, each group by service, then operation; `services` by status, worst "
    "first, then name. A read writes nothing. 503 when the telemetry store can't answer.",
    response_model=ReportEnvelope,
    responses={503: {"description": "Telemetry store unavailable"}},
)
async def get_report(time_range: TimeRange = Depends(requested_range_7d)) -> dict:
    try:
        report = await build_report(time_range)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None
    return {"data": report.model_dump(by_alias=True), "error": None}
