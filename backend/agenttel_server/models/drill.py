"""What a chart drill-down answers (platform/drill.py, platform/slo/drill.py, platform/service_drill.py).

Times are UTC. A selection is whole buckets of a chart, [from, to); its rollup figures always
equal the bars, and the raw-span shapes say how much of them the stored spans can show.

    GET /api/slos/{id}/breakdown ──▶ SloBreakdown: figures, By time, By operation or By duration,
                                     each adding up to figures.bad
    GET /api/slos/{id}/bad-requests ─▶ RequestPage: the stored requests behind the bars, By status from
                                       the same scan, and why the stored spans can't cover them all
    GET /api/services/{name}/breakdown ─▶ ServiceBreakdown: a service chart's figures, By time and By
                                          operation, adding up to its requests and errors
    GET /api/services/{name}/requests ──▶ RequestPage, without By status
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

from agenttel_server.models.slo import SloSeriesBucket
from agenttel_server.models.telemetry_store import SliSet, SpanGroup, SpanOrder

# Where By time's bars start: on the epoch's grid (each a cell of the read), or at the selection's
# start (a drag over more than 60 buckets, regrouped, the last one shorter; or a step their width
# doesn't divide, a status bar's slices).
Anchored = Literal["epoch", "from"]

# What an SLO's bad requests are grouped by: status code on an operation's availability SLO (from the
# stored spans, in the request list), operation on a whole service's, duration band on a latency SLO.
DrillGroup = Literal["operation", "status", "duration"]

# Why a request list can't cover every request its bars count, in the order a panel words them.
LimitedBy = Literal[
    "expired",  # the whole selection is older than the spans still held
    "expired_before",  # part of it is
    "uncounted",  # the count ran out of time
    "capped",  # the count stopped at its cap
    "sampled",  # some stored span stands for more than one request
    "not_kept",  # none of the above, and fewer requests are stored than the bars count
]
LIMITED_BY: tuple[LimitedBy, ...] = get_args(LimitedBy)

# How a service breakdown ranks its operations: by errors for the Errors chart, by requests for the
# Requests and Latency charts.
ServiceRank = Literal["errors", "total"]

# Which stored requests a service chart's list shows: the failed ones (Errors), those slower than the
# selection's p99 bucket (Latency), or every one (Requests).
RequestMatch = Literal["errors", "slow", "all"]


# Which of a request list's two limits starts it after where the bars began counting: the install's
# raw retention ("kept"), or the most days one list reads back from the selection's end ("reach").
CutBy = Literal["kept", "reach"]


class DrillTraces(BaseModel):
    """The raw spans a selection's request list reads, as of the request's own clock.

    ``held_from`` is the first minute the list reads: where raw retention leaves spans, plus a
    margin so a listed trace still opens, never before the first bucket the bars counted, and
    never more than ``reach_days`` before the selection's end. ``cut_by`` says which limit made it
    later than where the bars began counting, for the panel's reason: "kept" ("Traces are kept for
    ``kept_days`` days") when retention's horizon and margin are at or after the reach's start, a tie
    included; "reach" when only the reach is; None when neither did. On Postgres or ClickHouse keeping
    7 days it's always "kept", and a selection that expired with anything counted is only ever "kept":
    the reach always leaves 7 days before its end.
    """

    kept_days: int | None  # the install's raw retention in days; None while the store deletes no spans
    reach_days: int  # the most days one list reads back from the selection's end: 7
    held_from: datetime
    expired: bool  # nothing of the selection is held
    partly_expired: bool  # held_from falls inside what the bars counted of it
    cut_by: CutBy | None  # which limit made held_from later than where the bars began; None: neither


class StoredSpans(BaseModel):
    """The stored spans a request list chooses from: rows (a retried batch's duplicate included)
    and their sampling weight. Both None when the count ran out of time."""

    spans: int | None
    weight: float | None
    capped: bool = False


# -- the request list -------------------------------------------------------------------


class DrillSpan(BaseModel):
    """One stored request behind the bars, as a list row shows it: no attribute maps. A row opens its trace."""

    trace_id: str
    span_id: str
    operation: str
    span_kind: str
    start_time: datetime
    end_time: datetime  # the time the bars count it at
    duration_ms: float
    status: Literal["ok", "error", "unset"]  # error: the SLI counted it as failed
    # The status code By status counts it under, as its rows name one: rpc.grpc.status_code over an HTTP code
    # the span also has, else http.response.status_code or http.status_code; both None: no status code
    scheme: Literal["http", "grpc"] | None
    code: int | None
    error: str | None  # under 140 characters: the status message, else the first exception's message or type
    version: str | None  # the resource's service.version
    weight: float  # the requests it stands for


class Unattributed(BaseModel):
    """What By status can't put under a status: the bars' count less its rows, and the first reason why."""

    weight: float
    reason: LimitedBy


class DrillStatusGroups(BaseModel):
    """By status, from the same scan as the count: its rows, heaviest first, and ``unattributed`` add up to
    what the bars count, up to where the list stops. While the last bucket fills, the bars' count of the
    cell holding as_of is the stored spans that had ended by then, as the list reads them, so nothing that
    ended after as_of is in it. A span landing after the count's read can still make the rows count more."""

    by: Literal["status"]
    rows: list[SpanGroup]  # scheme and code None: no status code
    unattributed: Unattributed | None  # None when the list covers every request the bars count


class TracesLink(BaseModel):
    """The Traces page's URL parameters for the list's own population: Open in Traces. It never promises
    the count, since the Traces tabs list at most 100. A latency SLO's slow tab asks from the SLO's own
    threshold, so it can also hold the requests just over it that the threshold's histogram bucket counts
    as under."""

    model_config = ConfigDict(populate_by_name=True)

    service: str
    operation: str | None  # None: the whole service, as the all tab always is (it keeps no operation)
    entry: Literal["served"] | None  # served: only the requests the service served (its entry spans)
    tab: Literal["all", "errors", "slow"]  # all: a service chart's list of every request (match=all)
    # The slow tab's threshold: a latency SLO's own, as its user set it (300 for 300 ms), though its list counts
    # above the top of that histogram bucket (304.437); a service chart's, the top of its p99's bucket at full
    # precision, as its list counts
    min_duration: float | None
    from_: datetime = Field(alias="from")  # where the list reads: the selection's start, or traces.held_from
    to: datetime  # where it stops: the end of to's minute or hour, never past the chart's as_of


class RequestPage(BaseModel):
    """The stored requests behind a selection of a chart's bars, newest or slowest first (GET
    /api/slos/{id}/bad-requests, GET /api/services/{name}/requests). The panel's "of N" is the
    breakdown's figures; ``matched`` is the same count, read here for ``limited_by`` and never printed.
    The panel compares the two (``drill.same_count``): a closed bucket's differ when a span landed between
    the reads, and it then refetches the chart once, as for late spans."""

    model_config = ConfigDict(populate_by_name=True)

    from_: datetime = Field(alias="from")
    to: datetime
    as_of: datetime  # the chart's
    order: SpanOrder
    matched: float  # the bars' count of the list's population, as the breakdown's figures count it
    spans: list[DrillSpan]
    stored: StoredSpans  # how many stored spans the list chooses from
    groups: DrillStatusGroups | None  # with group=status (an SLO's list only)
    traces: DrillTraces
    limited_by: list[LimitedBy]  # empty: every request the bars count is in the list's population
    traces_link: TracesLink


# -- the SLO breakdown ------------------------------------------------------------------


class SloFigures(BaseModel):
    """A selection's counts for an SLO, as its chart counts a bucket: for one bucket, every field of
    that bucket; for more, the bars added up, with the p99 of their merged histogram."""

    total: float  # sum of span sampling weights
    errors: float  # failed requests, whatever the SLO counts as bad
    bad: float  # what counts against the SLO: failed requests, or those over the threshold
    sli: float | None  # the share of good requests; None without requests
    burn_rate: float | None  # bad ratio ÷ allowed ratio; None without requests
    p99_ms: float | None  # from the merged histogram; None without requests


class SloDrillBar(SloSeriesBucket):
    """One of By time's bars: [start, end), counted as the chart counts a bucket."""

    end: datetime  # the next bar's start, or the selection's to for the last


class DrillByTime(BaseModel):
    """The selection a step finer: at most 60 bars, adding up to the figures."""

    bar_seconds: int  # 60, 300, 900, 3600, 21600, 86400 or whole days: "By minute" … "By day", "By 2 days"
    anchored: Anchored
    bars: list[SloDrillBar]


class DrillRule(BaseModel):
    """What the figures counted, beside what the SLO page already shows of the SLO."""

    slow_over_ms: float | None  # a latency SLO's slow: over the top of its threshold's histogram bucket
    sli_set: SliSet  # which of the key's spans its SLI counts
    entry_lookback_days: int | None  # how far back the store looked to decide it


class OperationRow(BaseModel):
    """One operation of a whole service's SLO, counted by the SLO's rule: one that only calls out is 0."""

    operation: str
    total: float
    bad: float
    sli: float | None  # None without requests


class OtherOperations(BaseModel):
    """Every operation past the named rows, added up."""

    operations: int  # how many
    total: float
    bad: float


class DrillOperations(BaseModel):
    """By operation: the top 50 by bad, the rest in ``others``; rows and others add up to the figures."""

    rows: list[OperationRow]
    others: OtherOperations | None


class DurationBand(BaseModel):
    """By duration: a latency SLO's slow requests in one band. The labels are round values; the counts
    are cut at the histogram edges just above them, as the bar counts slow. The bands add up to bad."""

    label_from_ms: float
    label_to_ms: float | None  # None: the last band, "over"
    from_ms: float
    to_ms: float | None
    bad: float


class SloBreakdown(BaseModel):
    """A selection of an SLO chart's bars (GET /api/slos/{id}/breakdown), from one read of the chart's
    rollups with the chart's plan: figures, By time, and By operation or By duration, every section
    adding up to ``figures.bad``. In a bucket still filling, the cell holding as_of is counted to as_of
    from the stored spans, in the figures and By time; By operation and By duration stay the rollups' as
    read, which can count past it. By status comes with the request list, from the stored spans."""

    model_config = ConfigDict(populate_by_name=True)

    slo_id: str
    from_: datetime = Field(alias="from")
    to: datetime
    as_of: datetime  # the chart's: what the figures were planned against
    in_progress: bool  # the last bucket was still filling at as_of: the figures are so far
    settling: bool  # it closed so lately that late spans can still land in it
    figures: SloFigures
    rule: DrillRule
    by_time: DrillByTime
    group_by: DrillGroup
    operations: DrillOperations | None  # with group_by "operation"
    durations: list[DurationBand] | None  # with group_by "duration"
    traces: DrillTraces
    # The oldest audit time the tenant keeps, when after from: an empty "What the agents did" there
    # isn't "did nothing". None when the audit log reaches back to from.
    activity_from: datetime | None
    slo_updated_at: datetime | None  # when the SLO was last saved, as this read saw it


# -- the service page ---------------------------------------------------------------------


class ServiceFigures(BaseModel):
    """A selection of a service chart's bars, read as the charts read a bucket (metrics.sli_value): for one
    bucket, each chart's value there; for more, the bars added up, with the percentiles of their merged
    histogram and the mean rate over them."""

    total: float  # sum of span sampling weights: what the key served, as the charts count (series.py's rule)
    errors: float
    error_rate: float | None  # None without requests
    throughput_rpm: float  # total ÷ (buckets × step minutes): the Requests bar for one bucket, the last one too
    latency_p50_ms: float | None  # None without requests
    latency_p99_ms: float | None
    over_p99: float  # requests above the p99's histogram bucket: the Latency list's "of N"


class ServiceDrillBar(BaseModel):
    """One of By time's bars: [start, end), read as the charts read a bucket, its rate over the whole bar."""

    start: datetime
    end: datetime  # the next bar's start, or the selection's to for the last
    total: float
    errors: float
    error_rate: float | None
    throughput_rpm: float
    latency_p50_ms: float | None
    latency_p99_ms: float | None


class ServiceByTime(BaseModel):
    """The selection a step finer: at most 60 bars, adding up to the figures' requests and errors."""

    bar_seconds: int  # as on an SLO's By time
    anchored: Anchored
    bars: list[ServiceDrillBar]


class ServiceOperationRow(BaseModel):
    """One operation of the chart's key, counted by the key's rule as the charts count: for a whole service
    that serves requests, only its entry spans, so an operation that only calls out, or a middleware step
    inside a request, counts 0."""

    operation: str
    total: float
    errors: float
    error_rate: float | None  # None without requests
    latency_p99_ms: float | None  # from its merged histogram; the Latency panel orders the rows by it


class ServiceOtherOperations(BaseModel):
    """Every operation past the named rows, added up."""

    operations: int  # how many
    total: float
    errors: float


class ServiceOperations(BaseModel):
    """By operation: the top 50 by ``rank``, ties by name, the rest in ``others``; rows and others add up
    to the figures' requests and errors."""

    rank: ServiceRank
    rows: list[ServiceOperationRow]
    others: ServiceOtherOperations | None


class ServiceBreakdown(BaseModel):
    """A selection of a service chart's bars (GET /api/services/{name}/breakdown), from one read of the
    chart's rollups with the chart's plan, counting what the key served as the charts do (its entry spans
    when it has a deciding span, else every span): figures, By time and By operation. The service page has
    no By status."""

    model_config = ConfigDict(populate_by_name=True)

    service: str
    from_: datetime = Field(alias="from")
    to: datetime
    as_of: datetime  # the chart's: what the figures were planned against
    in_progress: bool  # the last bucket was still filling at as_of: the figures are so far
    settling: bool  # it closed so lately that late spans can still land in it
    figures: ServiceFigures
    by_time: ServiceByTime
    operations: ServiceOperations
    traces: DrillTraces
    # The oldest audit time the tenant keeps, when after from; None when the audit log reaches back to from.
    activity_from: datetime | None
