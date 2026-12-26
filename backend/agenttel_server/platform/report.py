"""The Report: every SLO's result over a range, read from the telemetry store (GET /api/report).

    storage (9 calls, whatever the number of SLOs and services):
        list_services · list_operations · list_slos · get_all_slo_budgets ·
        read_decisions: list_slo_proposals (all) · expire_external_calls · count_approvals(pending)
            (platform/approval.py count_requests, so the Report agrees with Decisions) ·
        correction windows ending after min(from, to − longest window) ·
        SLO edits since `from` (pages of 1,000)
    telemetry store (batched, ≤ 1,000 keys a call):
        R1 sli_window(SLO keys, from, to) ──▶ requests, bad requests, the range p99
           (+ one read per correction window inside the range)
        R2 sli_last_bucket(from, to, 1 h) ─▶ the last hour with requests its SLI counts
        R3 slo_series(day of from, to, 1 d) ▶ days[]
        R4 read_slos(SLOs, now=to) ─────────▶ the window budget's counts at `to`
                                               (budget_used_in_range), planned against now
        R5 summaries_over(services, strict) ▶ services[] and covered_from
        R6 sli_last_bucket(lookback, now, 1 h) ▶ for SLOs counting what their operation serves (R4)
                                               and not shown serving in the last day by R2: the
                                               last hour served, whose end is last_served
        R7 sli_first_request(SLO keys) ──────▶ each SLO's own start, which its warm-up counts from
                                               (measure.warm_up_starts), as its budget's does
    At most REPORTS_AT_ONCE build at a time, as a long Report's reads are a real share of a small
    process's memory, and clients repeating them shouldn't stop the API. The rest wait their turn, up
    to REPORT_SLOT_WAIT, and then read as the store being unavailable: with a hung store each turn
    takes as long as a read's timeout, and waits would stack on it.
    Every read is planned against one clock, the one the range was parsed with: a range ending now
    ends at the same now its 7-day windows are read back from, so they read whole minutes.
    A past range keeps an SLO that existed in it. One removed inside the range reads corrections,
    edits, R1 to R4 and R7 again for each hour holding a removal, at most REMOVAL_READS_AT_ONCE at a
    time, up to the last whole hour before the removal: R4 always reads whole hours, so every read
    stops at the same place, and nothing after the removal counts. Its telemetry is read; nothing
    is measured or saved.

    result ─▶ no_data: no requests in the measured span [max(from, covered_from), to)
              warming_up: requests, and the SLO's own start (its first request) is later than to − 24 h
              met when sli ≥ objective (proposals.ratio_met), else missed

A read writes nothing. Nothing here imports an agent.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from weakref import WeakKeyDictionary

from agenttel_server.models.audit import AuditEntry, AuditQuery
from agenttel_server.models.report import (
    NotCounted,
    ProposalCohort,
    ProposalSubject,
    Report,
    ReportDay,
    ReportNote,
    ReportService,
    ReportSlo,
    ReportSummary,
    SloResult,
    SloResults,
)
from agenttel_server.models.service import SERVICE_STATUSES, Operation, Service, ServiceSummary
from agenttel_server.models.slo import (
    CorrectionWindow,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloProposal,
)
from agenttel_server.models.telemetry_store import SliBucket, SliSeries, SliSet
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.service_summary import (
    slo_slice_status,
    summaries_over,
)
from agenttel_server.platform.slo.definition import needs_latency
from agenttel_server.platform.slo.measure import WARMUP, warm_up_starts
from agenttel_server.platform.slo.proposals import ratio_met
from agenttel_server.platform.slo.reads import (
    SloReading,
    last_buckets,
    read_slos,
    sli_window,
    slo_key,
    slo_series,
    slo_window,
    without_corrections,
)
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.slo.windows import allowed_bad, bad_ratio
from agenttel_server.platform.storage import storage
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from agenttel_server.platform.telemetry_store.series import floor_to, to_utc
from agenttel_server.platform.time_range import TimeRange

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# No requests for this long: the SLO or service is quiet (quiet_since), and a range whose
# last request is this long before `to` gets the no_requests_after note.
QUIET = timedelta(hours=24)
# An operation's last_seen can be wall-clock time from ingest, a few seconds after the span it saw
# ended: one this late is still in the last hour its SLI counted, so it's that hour's last request.
LAST_SEEN_SLACK = timedelta(seconds=10)
# The audit rows that change an SLO's target or window: a person's edit and the SLO agent's.
EDIT_ACTIONS = ("slo_target_edited", "adjust_slo_target")
EDIT_PAGE = 1000
# How many rounds of store reads a Report runs at once, when SLOs removed in its range add rounds.
REMOVAL_READS_AT_ONCE = 4
REPORTS_AT_ONCE = 2
REPORT_SLOT_WAIT = timedelta(seconds=45)
_report_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _report_slot() -> asyncio.Semaphore:
    """A semaphore belongs to one event loop: a process has one, and tests have one each."""
    return _report_slots.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(REPORTS_AT_ONCE))

# slos[]: the order the page shows them. Missed first, then not counted, then met, and removed SLOs after all of those.
RESULT_ORDER: tuple[SloResult, ...] = ("missed", "warming_up", "no_data", "met")


async def build_report(time_range: TimeRange, *, now: datetime | None = None) -> Report:
    """The Report over ``time_range``.

    Raises TelemetryStoreUnavailableError (or TelemetryQueryLimitError) when the store
    can't answer one of its reads; a tenant with no services and no SLOs reads nothing
    from the store.
    """
    slot = _report_slot()
    try:
        await asyncio.wait_for(slot.acquire(), timeout=REPORT_SLOT_WAIT.total_seconds())
    except asyncio.TimeoutError:
        raise TelemetryStoreUnavailableError(
            f"No turn to build a Report within {REPORT_SLOT_WAIT.total_seconds():.0f} s",
        ) from None
    try:
        return await _build_report(time_range, now=now)
    finally:
        slot.release()


async def _build_report(time_range: TimeRange, *, now: datetime | None) -> Report:
    # The clock the range came from: its `to` is this now when it ends now, and every read plans against it.
    now = now or time_range.now or datetime.now(timezone.utc)
    start, end = time_range.start, time_range.end
    tenant_id = get_tenant_id()

    services = await storage.list_services()
    operations = await storage.list_operations()
    # With the SLOs removed after `from`: they existed during the range.
    all_slos = await storage.list_slos(removed_after=start)
    budgets = await storage.get_all_slo_budgets()
    proposals, pending_approvals = await read_decisions()

    # services[] is about now: built from every SLO there is, including those created after `to`.
    summaries = await summaries_over(
        services, time_range, now=now, slos=[slo for slo in all_slos if not isinstance(slo, RemovedSlo)],
        budgets=budgets, proposals=proposals,
        with_health=False, strict=True,
    )
    covered_from = summaries.window_start if summaries.window_start and summaries.window_start > start else None

    day_starts = _day_starts(start, end)
    slos = [slo for slo in all_slos if to_utc(slo.created_at) < end]
    by_name = {s.name: s for s in services}
    by_operation = {(op.service_name, op.name): op for op in operations}
    at_once = asyncio.Semaphore(REMOVAL_READS_AT_ONCE)

    async def rows_until(until: datetime, counted: list[SloDefinition]) -> list[ReportSlo]:
        if until <= start:  # removed within the range's first hour: no whole hour to read
            return [await _slo_row(
                tenant_id, slo, replace(time_range, end=start), now, day_starts,
                service=by_name.get(slo.service_name),
                last_seen=_last_seen(slo, by_name.get(slo.service_name), by_operation),
                saved=None, bucket=None, last_hour=None, daily=None, reading=None, corrections=(), edits=(),
                warm_start=None,
            ) for slo in counted]
        async with at_once:
            return await _slo_rows(
                tenant_id, counted, replace(time_range, end=until), now, day_starts,
                services=by_name, operations=by_operation, budgets=budgets,
            )

    groups = _by_counted_end(slos, end).items()
    rows = [row for found in await asyncio.gather(*(rows_until(*group) for group in groups)) for row in found]
    rows.sort(key=_slo_order)

    results: dict[str, SloResults] = {}
    for row in rows:
        counts = results.setdefault(row.service, SloResults())
        setattr(counts, row.result, getattr(counts, row.result) + 1)
    service_rows = [
        _service_row(svc, summaries.by_name[svc.name], results.get(svc.name, SloResults()), now)
        for svc in services
        if svc.first_seen is None or to_utc(svc.first_seen) < end
    ]
    service_rows.sort(key=lambda r: (SERVICE_STATUSES.index(r.status) if r.status in SERVICE_STATUSES
                                     else len(SERVICE_STATUSES), r.name))

    return Report(
        from_=start,
        to=end,
        covered_from=covered_from,
        days=[day.date().isoformat() for day in day_starts],
        summary=_summary(rows, service_rows, proposals, pending_approvals, time_range),
        slos=rows,
        services=service_rows,
    )


async def read_decisions() -> tuple[list[SloProposal], int]:
    """Every SLO proposal, and how many agent requests wait for an answer: what the Report counts as waiting
    (summary.pending_proposals, pending_proposal_subjects, pending_approvals), all of it, never a page of it."""
    from agenttel_server.platform.approval import (
        count_requests,  # approval.py reads through the Report's storage
    )

    return await storage.list_slo_proposals(), await count_requests("pending")


def pending_subjects(proposals: Sequence[SloProposal]) -> list[ProposalSubject]:
    """The pending proposals by what they'd measure (service, operation, type), with how many of each, in
    the Report's order: by service, then operation, then type."""
    subjects = Counter((p.service_name, p.operation_name, p.slo_type) for p in proposals if p.status == "pending")
    return [
        ProposalSubject(service=service, operation=operation, type=slo_type, count=count)
        for (service, operation, slo_type), count in sorted(
            subjects.items(), key=lambda item: (item[0][0], item[0][1], item[0][2].value),
        )
    ]


def _by_counted_end(slos: Sequence[SloDefinition], end: datetime) -> dict[datetime, list[SloDefinition]]:
    """The SLOs by where their counts stop: ``end``, or for one removed before ``end`` the last
    whole hour before its removal. The store's reads only cut at their own resolution, a minute or
    an hour, and R4 reads whole hours; stopping there drops the part of an hour before the removal,
    so that requests after it can't count, in the row or its days."""
    groups: dict[datetime, list[SloDefinition]] = {}
    for slo in slos:
        removed = to_utc(slo.removed_at) if isinstance(slo, RemovedSlo) else None
        until = floor_to(removed, HOUR) if removed is not None and removed < end else end
        groups.setdefault(until, []).append(slo)
    return groups


def _day_starts(start: datetime, end: datetime) -> list[datetime]:
    """The UTC midnights of the calendar days [start, end) touches."""
    days, day = [], floor_to(start, DAY)
    while day < end:
        days.append(day)
        day += DAY
    return days


def _slo_order(row: ReportSlo) -> tuple:
    return (row.removed_at is not None, RESULT_ORDER.index(row.result), row.service, row.operation or "", row.type.value, row.slo_id)


# --- slos[] -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Edit:
    """One change to an SLO's target or window, from the audit log."""

    at: datetime
    target_changed: bool
    previous_target: float | None
    previous_objective: float | None
    window_changed: bool
    previous_window_days: int | None


async def _slo_rows(
    tenant_id: str,
    slos: Sequence[SloDefinition],
    time_range: TimeRange,
    now: datetime,
    day_starts: Sequence[datetime],
    *,
    services: Mapping[str, Service],
    operations: Mapping[tuple[str, str], Operation],
    budgets: Mapping[str, SloBudget],
) -> list[ReportSlo]:
    start, end = time_range.start, time_range.end
    # A saved row with an unreadable window reads as no data (slo_window), and adds no reach.
    longest = max((w for slo in slos if (w := slo_window(slo))), default=timedelta(0))
    corrections = await storage.list_correction_windows_ending_after(min(start, end - longest))
    corrections_of: dict[str, list[CorrectionWindow]] = {}
    for correction in corrections:
        corrections_of.setdefault(correction.slo_id, []).append(correction)
    edits = await _edits_since(start)

    keys = [slo_key(slo) for slo in slos]
    measured = await sli_window(tenant_id, keys, start, end, now=now, with_latency=needs_latency(slos))  # R1
    last_hours = await last_buckets(tenant_id, slos, start, end, HOUR, now=now)  # R2
    daily = await slo_series(tenant_id, slos, day_starts[0], end, DAY, now=now, with_p99=False)  # R3
    readings = await read_slos(tenant_id, slos, end, (), corrections=corrections, present=now)  # R4
    served = await _last_served(tenant_id, slos, readings, last_hours, now)  # R6
    warm_starts = await warm_up_starts(tenant_id, list(slos), now)  # R7

    rows = []
    for slo in slos:
        service = services.get(slo.service_name)
        last_seen = _last_seen(slo, service, operations)
        rows.append(await _slo_row(
            tenant_id, slo, time_range, now, day_starts,
            service=service,
            last_seen=last_seen,
            saved=budgets.get(slo.id),
            bucket=measured.get(slo_key(slo)),
            last_hour=last_hours.get(slo.id),
            daily=daily.get(slo.id),
            reading=readings.get(slo.id),
            corrections=corrections_of.get(slo.id, []),
            edits=edits.get(slo.id, []),
            warm_start=warm_starts.get(slo.id),
            served_hour=served.get(slo.id, ...),
        ))
    return rows


async def _last_served(
    tenant_id: str, slos: Sequence[SloDefinition], readings: Mapping[str, SloReading],
    last_hours: Mapping[str, datetime | None], now: datetime,
) -> dict[str, datetime | None]:
    """R6: the last hour each SLO counted, up to now, of those whose SLI counts what their operation
    serves (R4) and whose range (R2) doesn't show one in the last day: one read, over how far back the
    store decides that. A removed SLO has nothing about now."""
    wanted = [
        slo for slo in slos
        if not isinstance(slo, RemovedSlo) and (reading := readings.get(slo.id)) is not None
        and reading.sli_set == SliSet.SERVED and reading.entry_lookback_days
        and not ((hour := last_hours.get(slo.id)) is not None and hour + HOUR > now - QUIET)
    ]
    if not wanted:
        return {}
    lookback = timedelta(days=max(int(readings[slo.id].entry_lookback_days or 0) for slo in wanted))
    return await last_buckets(tenant_id, wanted, now - lookback, now, HOUR, now=now)


async def _slo_row(
    tenant_id: str,
    slo: SloDefinition,
    time_range: TimeRange,
    now: datetime,
    day_starts: Sequence[datetime],
    *,
    service: Service | None,
    last_seen: datetime | None,
    saved: SloBudget | None,
    bucket: SliBucket | None,
    last_hour: datetime | None,
    daily: SliSeries | None,
    reading: SloReading | None,
    corrections: Sequence[CorrectionWindow],
    edits: Sequence[_Edit],
    warm_start: datetime | None,
    served_hour: datetime | None | object = ...,
) -> ReportSlo:
    """``warm_start``: R7's start of the SLO's warm-up, None when it has none. ``served_hour``: R6's last
    hour served up to now, None when it found none, ``...`` when not read."""
    start, end = time_range.start, time_range.end
    is_latency = needs_latency([slo])
    window = slo_window(slo) or timedelta(0)

    # The measured span's counts (R1), correction windows removed, as the budget does. A range
    # p99 keeps what they cover: it can't be recomputed without it.
    counts, _ = await without_corrections(tenant_id, slo, bucket, corrections, start, end, now=now)
    requests, bad = counts.total, counts.bad
    ratio = bad_ratio(counts)
    has_requests = ratio is not None
    p99 = bucket.latency_p99_ms if is_latency and not slo.unmeasurable_reason and bucket and bucket.total > 0 else None

    # Its warm-up starts where its budget's and its service's status bar's do: at its own start.
    history_start = warm_start
    warm_until = history_start + WARMUP if history_start is not None else None

    result: SloResult
    if not has_requests:
        result = "no_data"
    elif history_start is not None and history_start > end - WARMUP:
        result = "warming_up"
    else:
        result = "met" if ratio_met(ratio, slo.objective) else "missed"

    # R3: each UTC day's real status, and whether it was in the first 24 h of history.
    by_day = {b.start: b for b in daily.buckets} if daily else {}
    days = []
    for day in day_starts:
        found = by_day.get(day)
        if found is None:
            days.append(ReportDay(status="no_data", warming_up=False))
            continue
        days.append(ReportDay(
            status=slo_slice_status(slo, found, day, None),  # the slice rule, no warm-up override
            warming_up=found.total > 0 and warm_until is not None and day < warm_until,
        ))

    # The share of the window budget at `to` that bad requests inside the range spent (R4 for the
    # window; the range's own when the range fits in the window, else the window's).
    budget_used: float | None = None
    if reading is not None and reading.slo_window.total > 0 and slo.objective < 1.0:
        spent = bad if start >= end - window else reading.slo_window.bad
        budget_used = round(spent / allowed_bad(reading.slo_window.total, slo.objective), 4)

    # A removed SLO has no saved budget to read (get_all_slo_budgets): nothing about it now.
    removed_at = slo.removed_at if isinstance(slo, RemovedSlo) else None
    stopped, last_served = _stopped_serving(served_hour, last_seen, now)
    has_budget = saved is not None and saved.has_data
    first_seen = to_utc(service.first_seen) if service is not None and service.first_seen is not None else None
    return ReportSlo(
        slo_id=slo.id,
        service=slo.service_name,
        operation=slo.operation_name or None,
        type=slo.slo_type,
        target=slo.target,
        objective=slo.objective,
        threshold_ms=slo.threshold_ms,
        statement=slo.statement,
        statement_short=slo.statement_short,
        window_days=slo.window_days,
        created_at=slo.created_at,
        result=result,
        requests=round(requests, 3),
        errors=round(bad, 3) if not is_latency else None,
        bad=round(bad, 3),
        sli=round(1.0 - ratio, 6) if ratio is not None else None,
        p99_ms=round(p99, 2) if p99 is not None else None,
        unmeasurable_reason=slo.unmeasurable_reason,
        budget_used_in_range=budget_used,
        budget_left_now=saved.budget_remaining if saved is not None and has_budget else None,
        budget_covered_from=saved.covered_from if saved is not None and has_budget else None,
        sli_now=saved.sli if saved is not None and has_budget else None,
        status_now=None if removed_at else (saved.status or slo_status(saved)) if saved is not None and has_budget else "no_data",
        status_since=saved.status_since if saved is not None else None,
        status_reason=saved.status_reason if saved is not None else None,
        burn_rate_now=saved.burn_rate if saved is not None and has_budget else None,
        p99_ms_now=saved.p99_ms if saved is not None and has_budget and is_latency else None,
        warming_up_until=saved.warming_up_until if saved is not None else None,
        quiet_since=None if removed_at else _quiet_since(last_seen, now),
        stopped_serving=stopped and not removed_at,
        last_served=last_served if stopped and not removed_at else None,
        days=days,
        removed_at=removed_at,
        # A row that reads warming_up mustn't read as nothing wrong while an alert fires.
        note=ReportNote(code="alert_firing", at=None) if result == "warming_up" and has_budget and saved.firing_alert
        else _note(
            slo, time_range, has_requests=has_requests, first_seen=first_seen, last_seen=last_seen,
            last_hour=last_hour, edits=edits,
        ),
    )


def _last_seen(
    slo: SloDefinition, service: Service | None, operations: Mapping[tuple[str, str], Operation],
) -> datetime | None:
    """The SLO's last request: its operation's last_seen, or its service's for a service-wide SLO."""
    if slo.operation_name:
        found = operations.get((slo.service_name, slo.operation_name))
        seen = found.last_seen if found is not None else None
    else:
        seen = service.last_seen if service is not None else None
    return to_utc(seen) if seen is not None else None


def _quiet_since(last_seen: datetime | None, now: datetime) -> datetime | None:
    return last_seen if last_seen is not None and last_seen <= now - QUIET else None


def _last_request(last_seen: datetime | None, last_hour: datetime, end: datetime) -> datetime:
    """The last request in the last hour an SLO's SLI counted before ``end``: its operation's
    ``last_seen`` when that falls in the hour, or LAST_SEEN_SLACK past it (to the second, as it always
    was), else the hour's start. An operation that stopped serving and still calls out has later
    spans, which its SLI leaves out, so its last_seen is one of those."""
    if last_seen is not None and last_hour <= last_seen < min(last_hour + HOUR + LAST_SEEN_SLACK, end):
        return last_seen
    return last_hour


def _stopped_serving(
    served_hour: datetime | None | object, last_seen: datetime | None, now: datetime,
) -> tuple[bool, datetime | None]:
    """Whether the SLO's operation stopped serving a day or more ago while its other spans went on, and
    the end of the last hour it served (R6), None when the store found no hour of it. The hour is what
    the store reads whole: its last request may be anywhere in it, so the end is the one time nothing
    served comes after. Spans after that hour are what says it stopped serving rather than went quiet,
    which quiet_since says."""
    if not isinstance(served_hour, datetime):
        # Not read (served in the last day, or counting every span), or read and found no whole hour of
        # it: what it served is at the edge of what the store holds, so no date, while its other spans go on.
        return (served_hour is None and last_seen is not None and last_seen > now - QUIET), None
    end = served_hour + HOUR
    if end > now - QUIET or last_seen is None or last_seen < end + LAST_SEEN_SLACK:
        return False, None
    return True, end


def _note(
    slo: SloDefinition,
    time_range: TimeRange,
    *,
    has_requests: bool,
    first_seen: datetime | None,
    last_seen: datetime | None,
    last_hour: datetime | None,
    edits: Sequence[_Edit],
) -> ReportNote | None:
    """The first note that applies, in NoteCode's order (models/report.py)."""
    start, end = time_range.start, time_range.end
    if first_seen is not None and first_seen >= end:
        return ReportNote(code="first_span_after_range", at=first_seen)
    if slo.unmeasurable_reason:
        return ReportNote(code="needs_operation", at=None)
    if not has_requests:
        # The last request before the range; unknown when the operation sent again after it.
        return ReportNote(code="no_requests_since", at=last_seen if last_seen is not None and last_seen < start else None)
    changed = _edit_note(edits)
    if changed is not None:
        return changed
    if first_seen is not None and start <= first_seen < end:
        return ReportNote(code="first_span", at=first_seen)
    # The SLO's last request is in the last hour its SLI counted (R2): an operation that stopped
    # serving and still calls out has later spans, which its SLI leaves out.
    cutoff = end - QUIET
    if last_hour is not None:
        last = _last_request(last_seen, last_hour, end)
        # Its last span is in that hour: its last request, to the second. Otherwise it sent again after
        # `to`, or only spans its SLI leaves out: the start of that hour, once all of it is quiet.
        if (last <= cutoff) if last == last_seen else (last_hour + HOUR <= cutoff):
            return ReportNote(code="no_requests_after", at=last)
    created = to_utc(slo.created_at)
    if start <= created < end:
        return ReportNote(code="created_in_range", at=created)
    return None


def _edit_note(edits: Sequence[_Edit]) -> ReportNote | None:
    """target_changed (the first edit of the target or objective, what the range started with,
    and the window it started with when that changed too), else window_changed."""
    targets = [e for e in edits if e.target_changed]
    windows = [e for e in edits if e.window_changed]
    if targets:
        return ReportNote(
            code="target_changed", at=targets[0].at, previous_target=targets[0].previous_target,
            previous_objective=targets[0].previous_objective,
            previous_window_days=windows[0].previous_window_days if windows else None,
        )
    if windows:
        return ReportNote(code="window_changed", at=windows[0].at, previous_window_days=windows[0].previous_window_days)
    return None


async def _edits_since(start: datetime) -> dict[str, list[_Edit]]:
    """Every executed change to an SLO's target or window since ``start`` (after `to` too:
    the measurement uses today's values), oldest first, by SLO id. One query for up to
    1,000 rows; pending, failed and decision rows are dropped."""
    query = AuditQuery(action_types=EDIT_ACTIONS, start=start)
    entries: list[AuditEntry] = []
    after = None
    while True:
        page = await storage.query_audit_entries(query, limit=EDIT_PAGE, after=after)
        entries.extend(page.entries)
        if page.next_key is None:
            break
        after = page.next_key

    by_slo: dict[str, list[_Edit]] = {}
    for entry in sorted(entries, key=lambda e: (e.timestamp, e.id)):
        if entry.status != "executed":
            continue
        edit = _edit(entry)
        if edit is not None:
            by_slo.setdefault(edit[0], []).append(edit[1])
    return by_slo


def _number(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _edit(entry: AuditEntry) -> tuple[str, _Edit] | None:
    """(slo_id, the change) from a slo_target_edited row (PATCH /api/slos/{id}) or an
    adjust_slo_target run row (whose handler's details carry the target before and after)."""
    data = entry.input_data
    slo_id = data.get("slo_id")
    if not isinstance(slo_id, str) or not slo_id:
        return None
    if entry.action_type == "adjust_slo_target":
        details = entry.output_data.get("details")
        details = details if isinstance(details, dict) else {}
        previous, new = _number(details.get("previous_target")), _number(details.get("new_target", data.get("new_target")))
        previous_window = new_window = None
        previous_objective, new_objective = _number(details.get("previous_objective")), _number(details.get("new_objective"))
    else:
        previous, new = _number(data.get("previous_target")), _number(data.get("new_target"))
        previous_objective, new_objective = _number(data.get("previous_objective")), _number(data.get("new_objective"))
        previous_window, new_window = _number(data.get("previous_window_days")), _number(data.get("new_window_days"))
    window_changed = previous_window is not None and new_window is not None and previous_window != new_window
    # Agent edits recorded before the handler kept the previous target count as a change.
    target_changed = previous is None or new is None or previous != new or previous_objective != new_objective
    if not target_changed and not window_changed:
        return None
    return slo_id, _Edit(
        at=to_utc(entry.timestamp),
        target_changed=target_changed,
        previous_target=previous,
        previous_objective=previous_objective,
        window_changed=window_changed,
        previous_window_days=int(previous_window) if window_changed and previous_window is not None else None,
    )


# --- services[] and the summary --------------------------------------------------------------


def _service_row(service: Service, summary: ServiceSummary, results: SloResults, now: datetime) -> ReportService:
    last_seen = to_utc(service.last_seen) if service.last_seen is not None else None
    return ReportService(
        name=summary.name,
        status=summary.status,
        status_since=summary.status_since,
        from_=summary.from_,
        to=summary.to,
        window=summary.window,
        requests_per_second=summary.requests_per_second,
        error_rate=summary.error_rate,
        p50_ms=summary.p50_ms,
        p99_ms=summary.p99_ms,
        slo_counts=summary.slo_counts,
        pending_proposals=summary.pending_proposals,
        first_seen=service.first_seen,
        last_seen=summary.last_seen,
        quiet_since=_quiet_since(last_seen, now),
        slo_results=results,
    )


_PROPOSAL_STATUS = {
    "approved": "accepted", "pending": "waiting", "snoozed": "snoozed", "rejected": "dismissed",
    "expired": "dismissed",  # its SLO was removed: made stays the sum
}


def _summary(
    rows: Sequence[ReportSlo],
    service_rows: Sequence[ReportService],
    proposals: Sequence[SloProposal],
    pending_approvals: int,
    time_range: TimeRange,
) -> ReportSummary:
    by_result = Counter(row.result for row in rows)
    subjects = pending_subjects(proposals)
    cohort = ProposalCohort()
    for proposal in proposals:
        if not time_range.start <= to_utc(proposal.created_at) < time_range.end:
            continue
        cohort.made += 1
        bucket = _PROPOSAL_STATUS.get(proposal.status)
        if bucket is not None:
            setattr(cohort, bucket, getattr(cohort, bucket) + 1)
    return ReportSummary(
        slos=len(rows),
        met=by_result["met"],
        missed=by_result["missed"],
        not_counted=[
            NotCounted(slo_id=row.slo_id, reason=row.result)
            for row in rows if row.result in ("warming_up", "no_data")
        ],
        services=len(service_rows),
        pending_proposals=sum(s.count for s in subjects),
        pending_proposal_subjects=subjects,
        pending_approvals=pending_approvals,
        proposals=cohort,
    )
