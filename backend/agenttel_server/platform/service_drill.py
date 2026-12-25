"""A selection of a service chart's bars, broken down (GET /api/services/{name}/breakdown), and the
stored requests behind them (GET /api/services/{name}/requests).

The service charts (Requests, Errors, Latency: GET /api/metrics/{name}/timeseries, platform/metrics.py)
count what their key served, the whole service or one operation, as an SLO on it counts (series.py): its
entry spans when it has a deciding span, else every span of it. A drill-down reads them the same way,
with the clicked chart's plan (the pin's as_of and resolution), so it counts what that chart's bars
counted, and lists by the read's rule (its sli_set: entry spans only, for a served key). A chart drawn
from metric points has no spans to read, and the API refuses it before this.

    pin (platform/drill.parse_pin), from the clicked chart's meta
      │
      ▼  read 1: sli_breakdown of the key, as the chart counts, with the chart's plan, at By time's cell
      ├─▶ figures        every cell added up, read as the charts read a bucket (metrics.sli_value):
      │                  requests a minute over the selection's whole buckets, the percentiles of the
      │                  merged histogram, and over_p99, the requests above the p99's histogram bucket
      ├─▶ By time        the cells as bars; inside an hourly chart's selection, minutes from a second
      │                  read, kept only when they add up (slo/drill.by_time_cells)
      ├─▶ By operation   the store's top 50 by errors or by requests, ties by name, and the others
      └─▶ traces, activity_from: what the request list and the audit log still hold, on the request's clock

    pin, match, operation or row, order, limit
      │
      ▼  the key's cells with the chart's plan, at read 1's cell, or a By operation row's from read 1
      │  again, counted by the service's rule as the row is: matched is what the bars (or the row) count
      │  of the match, the errors, the requests above the selection's p99 bucket, or every request
      ├─▶ the stored spans by the same rule (the read's sli_set, nothing that weighs 0) over drill.raw_window
      ├─▶ one turn at the gate (drill.raw_slot): count_spans, then find_spans where the cells say the
      │   newest or slowest are (slo/drill.guide, list_stored)
      └─▶ limited_by: why the stored spans can't cover matched, as on an SLO's list; in a bucket still
          filling, matched is the rollups' as read, past as_of, which is never not_kept

Every section of the breakdown comes from read 1's cells, so each adds up to the figures by
construction, within float order (``drill.same_count``). The service page has no By status.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from agenttel_server.models.drill import (
    RequestMatch,
    RequestPage,
    ServiceBreakdown,
    ServiceByTime,
    ServiceDrillBar,
    ServiceFigures,
    ServiceOperationRow,
    ServiceOperations,
    ServiceOtherOperations,
    ServiceRank,
    TracesLink,
)
from agenttel_server.models.telemetry_store import (
    OperationKey,
    SliBreakdown,
    SliBucket,
    SliRank,
    SliSet,
    SpanCount,
    SpanOrder,
    SpanQuery,
    SpanRecord,
)
from agenttel_server.platform.drill import (
    REQUEST_PAGE,
    Bar,
    BarPlan,
    DrillRequestError,
    Pin,
    bars_for,
    check_page,
    limited_by,
    merge_buckets,
    raw_slot,
    raw_window,
    regroup,
    request_row,
)
from agenttel_server.platform.metrics import sli_value
from agenttel_server.platform.retention import retention_policy
from agenttel_server.platform.slo.drill import (
    by_time_cells,
    count_stored,
    guide,
    link_from,
    link_to,
    list_stored,
    stored_spans,
    traces_held,
)
from agenttel_server.platform.telemetry_store import histogram, telemetry_store

# The service charts' values, each read from a bucket by metrics.sli_value.
_CHARTED = ("error_rate", "throughput_rpm", "latency_p50_ms", "latency_p99_ms")


def _as_charted(bucket: SliBucket, length: timedelta) -> dict[str, float | None]:
    """A bucket's requests and errors, and each chart's value for it as ``length`` long: its requests a
    minute over the whole of it, as a chart's over its whole step, the bucket still filling too."""
    return {
        "total": bucket.total,
        "errors": bucket.errors,
        **{metric: sli_value(bucket, metric, length) for metric in _CHARTED},
    }


def _p99_bucket(bucket: SliBucket) -> int | None:
    """The histogram bucket of a bucket's p99, None without requests: compared by index, never by value."""
    return histogram.quantile_index(bucket.latency or {}, 0.99)


def _above(bucket: SliBucket, index: int | None) -> float:
    """A bucket's requests in histogram buckets above ``index``; none without one."""
    return 0.0 if index is None else histogram.weight_above_bucket(bucket.latency or {}, index)


def _over_p99(bucket: SliBucket) -> float:
    """The requests above the bucket's own p99 bucket: the Latency list's "of N"."""
    return _above(bucket, _p99_bucket(bucket))


# -- the breakdown ----------------------------------------------------------------------


async def service_breakdown(
    tenant_id: str, service: str, pin: Pin, *, rank: ServiceRank, now: datetime, operation: str | None = None,
) -> ServiceBreakdown:
    """The selected bars of a service chart (the whole service, or ``operation``) and how they split, from
    one read of the chart's rollups planned and counted as the chart's was, and a second, in
    minutes, only for By time inside an hourly chart. By operation ranks by ``rank``: errors for the Errors
    chart, requests for the Requests and Latency charts.

    ``now`` is the request's own clock (the held clock): which raw spans a request list can still read,
    and how far back the audit log reaches. What the figures count is the pin's (its as_of).

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer, and
    ``TelemetryQueryLimitError`` when it refuses the read as too costly.
    """
    key = OperationKey(service, operation)
    bars = bars_for(pin, pin.resolution)
    read = await telemetry_store.sli_breakdown(
        tenant_id, key, pin.start, pin.end, bars.cell, resolution=pin.resolution, rank=SliRank(by=rank),
        now=pin.as_of,
    )
    whole = merge_buckets(read.series.buckets, pin.start)
    # Minutes are kept for By time when their requests, errors and histograms (what lies above the p99)
    # add up to the chart's hours.
    cells, bars = await by_time_cells(
        tenant_id, key, pin, read.series.buckets, bars, whole, bad=_over_p99,
        what=f"Service {service}",
    )
    kept_from = await retention_policy.audit_kept_from(tenant_id, now)
    return ServiceBreakdown(
        service=service,
        from_=pin.start,
        to=pin.end,
        as_of=pin.as_of,
        in_progress=pin.in_progress,
        settling=pin.settling,
        figures=ServiceFigures(**_as_charted(whole, pin.buckets * pin.step), over_p99=_over_p99(whole)),
        by_time=ServiceByTime(
            bar_seconds=int(bars.width.total_seconds()),
            anchored=bars.anchored,
            bars=[_bar(bar, pin, bars) for bar in regroup(cells, pin, bars)],
        ),
        operations=_operations(read, pin, rank),
        traces=await traces_held(pin, now),
        activity_from=kept_from if kept_from is not None and kept_from > pin.start else None,
    )


def _bar(bar: Bar, pin: Pin, bars: BarPlan) -> ServiceDrillBar:
    """One of By time's bars, its requests a minute over the whole bar: the last of a drag regrouped from
    its start holds only the buckets left, and a bar still filling counts its whole width, as the chart's
    last bucket does."""
    length = min(bar.start + bars.width, pin.closes) - bar.start
    return ServiceDrillBar(start=bar.start, end=bar.end, **_as_charted(bar.bucket, length))


def _operations(read: SliBreakdown, pin: Pin, rank: ServiceRank) -> ServiceOperations:
    """By operation, in the store's order (by ``rank``, ties by name): each named operation's cells added up
    as the chart adds a bucket's, and the others' together."""
    length = pin.buckets * pin.step
    rows = []
    for operation in read.operations:
        added = merge_buckets(operation.buckets, pin.start)
        rows.append(ServiceOperationRow(
            operation=operation.operation,
            total=added.total,
            errors=added.errors,
            error_rate=sli_value(added, "error_rate", length),
            latency_p99_ms=sli_value(added, "latency_p99_ms", length),
        ))
    others = None
    if read.others is not None:
        rest = merge_buckets(read.others.buckets, pin.start)
        others = ServiceOtherOperations(operations=read.other_operations, total=rest.total, errors=rest.errors)
    return ServiceOperations(rank=rank, rows=rows, others=others)


# -- the request list -------------------------------------------------------------------


def _weigh(match: RequestMatch, over: int | None) -> Callable[[SliBucket], float]:
    """What a cell (or the selection's cells added up) counts of a list's population: its errors, its
    requests above the selection's p99 bucket ``over``, or all its requests."""
    if match == "errors":
        return lambda bucket: bucket.errors
    if match == "all":
        return lambda bucket: bucket.total
    return lambda bucket: _above(bucket, over)


async def _list_cells(
    tenant_id: str, service: str, pin: Pin, *, match: RequestMatch, operation: str | None, row: str | None,
    histograms: bool,
) -> tuple[OperationKey, list[SliBucket]]:
    """The cells a request list counts and is guided by, at the chart's cell, with the chart's plan: the
    chart's key's (the whole service, or ``operation``), or one named ``row`` of the whole service's By
    operation, counted as that row is: by the service's rule (its entry spans, for a served one), not by
    the operation's own, so the list holds what the row counts. Which operations are named rows only the
    breakdown's read can say, so a row's list reads it again, ranked as the breakdown is for the list's
    chart (errors for the Errors chart, else requests).

    Raises DrillRequestError for a row with an operation, or one the breakdown doesn't name."""
    cell = bars_for(pin, pin.resolution).cell
    if row is None:
        key = OperationKey(service, operation)
        found = (await telemetry_store.sli_series(
            tenant_id, [key], pin.start, pin.end, cell, with_latency=histograms, with_p99=False,
            resolution=pin.resolution, lookup=True, now=pin.as_of,
        )).get(key)
        return key, found.buckets if found is not None else []
    if operation is not None:
        raise DrillRequestError("row is a row of the whole service's By operation: give no operation with it")
    read = await telemetry_store.sli_breakdown(
        tenant_id, OperationKey(service, None), pin.start, pin.end, cell, resolution=pin.resolution,
        rank=SliRank(by="errors" if match == "errors" else "total"), now=pin.as_of,
    )
    named = next((series for series in read.operations if series.operation == row), None)
    if named is None:
        raise DrillRequestError("row must be one of the operations this selection's By operation names")
    return OperationKey(service, row), named.buckets


async def service_requests(
    tenant_id: str, service: str, pin: Pin, *, match: RequestMatch, now: datetime, operation: str | None = None,
    row: str | None = None, order: SpanOrder | None = None, limit: int = REQUEST_PAGE,
) -> RequestPage:
    """The stored requests behind the selected bars of a service chart (the whole service, or
    ``operation``), or of one ``row`` of the whole service's By operation: the failed ones
    (``match="errors"``), those slower than the selection's p99 bucket (``"slow"``), or every one
    (``"all"``); slowest first for ``slow``, newest first otherwise, unless ``order`` says; at most ``limit``.

    ``matched`` is what the bars count of them, from the chart's rollups planned as the chart's were: the
    breakdown's ``figures.errors``, ``over_p99`` or ``total`` for the same pin and operation, or the row's
    ``errors`` or ``total``. The stored spans are those the bars (or that row) count (entry spans only, for
    a served key), by the same rule (the p99 by its histogram bucket), from where the bars began counting,
    on the request's own ``now``: when they can't cover ``matched``, ``limited_by`` says why. With nothing
    to list, or nothing of the selection held, no raw span is read.

    Raises DrillRequestError for a length no page has or a row it can't list (``_list_cells``),
    DrillBusyError when the tenant's raw reads are all taken, TelemetryStoreUnavailableError, and
    TelemetryQueryLimitError when the store refuses a read as too costly. A count over its time isn't one:
    the list shows what it finds, ``uncounted``.
    """
    check_page(limit)
    order = order or (SpanOrder.SLOWEST if match == "slow" else SpanOrder.NEWEST)
    key, cells = await _list_cells(
        tenant_id, service, pin, match=match, operation=operation, row=row,
        histograms=match == "slow" or order == SpanOrder.SLOWEST,
    )
    whole = merge_buckets(cells, pin.start)
    over = _p99_bucket(whole) if match == "slow" else None
    weigh = _weigh(match, over)
    matched = weigh(whole)
    traces = await traces_held(pin, now)
    window = raw_window(pin, traces)

    listed: list[SpanRecord] = []
    count: SpanCount | None = SpanCount(spans=0, weight=0.0, heaviest=0.0, capped=False)
    if window is not None and matched > 0:
        query = SpanQuery(
            service_name=service, operation_name=key.operation_name, entry_only=whole.sli_set == SliSet.SERVED,
            start=window[0], end=window[1],
            errors_only=match == "errors", over_bucket=over, weighted_only=True, order=order, limit=limit,
        )
        guided = await guide(
            tenant_id, key, query, window, cells, pin, weigh=weigh, with_latency=match == "slow",
        )
        async with raw_slot(tenant_id):
            count = await count_stored(tenant_id, query, now=now)
            listed = await list_stored(tenant_id, query, guided, now=now)
    stored = stored_spans(count)
    # Nothing to list: there's nothing for the list to cover, however long ago it was.
    reasons = limited_by(traces, stored, matched, past_as_of=pin.in_progress) if matched > 0 else []
    return RequestPage(
        from_=pin.start,
        to=pin.end,
        as_of=pin.as_of,
        order=order,
        matched=matched,
        spans=[request_row(span) for span in listed],
        stored=stored,
        groups=None,
        traces=traces,
        limited_by=reasons,
        traces_link=TracesLink(
            service=service,
            # The Traces page's all tab lists a whole service's traces, with no operation to keep (GET
            # /api/traces): its link says so, rather than name an operation the tab would leave out.
            operation=key.operation_name if match != "all" else None,
            entry="served" if whole.sli_set == SliSet.SERVED else None,
            tab=match,
            # The top of the p99's histogram bucket at full precision: the slow tab's >= differs from the
            # list's > only at exact equality.
            min_duration=histogram.bucket_upper(over) if over is not None else None,
            from_=link_from(pin, window),
            to=link_to(pin),
        ),
    )
