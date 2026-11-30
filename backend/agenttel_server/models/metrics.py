"""How a service chart's points were read (GET /api/metrics/{service}/timeseries, platform/metrics.py)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Where a chart's points came from: the SLI series counted from spans, or OTLP metric points for a
# service that sent no spans in the range (or a metric spans don't answer). Only spans can be drilled into.
TimeseriesSource = Literal["spans", "metric_points"]


class TimeseriesMeta(BaseModel):
    """The plan one chart request read with, which a drill-down sends back with the selected buckets:
    a span chart's buckets are [from + k × step, + step), each counting the spans whose end, floored to
    the resolution, is in it, as of ``as_of``. Each request plans against its own now."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")  # the envelope adds timestamp, request_id

    as_of: datetime  # the now the read planned against
    from_: datetime = Field(alias="from")  # the first bucket's start: the asked start floored to the step
    to: datetime  # the asked end, never past as_of: an end still to come (a clock ahead) reads up to now
    step_seconds: int  # the step used: the asked one rounded up to the resolution
    resolution_seconds: int  # 60, or 3600 for a range starting over 7 days ago
    # How long a closed bucket can still take late spans (platform/drill.py's SETTLE): one that closed less than
    # this before as_of is settling, and a chart reads one with no requests as not yet known, never as a gap.
    settle_seconds: int
    source: TimeseriesSource
