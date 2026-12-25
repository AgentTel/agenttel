"""One summary per service, the same on every page.

The Services list, a service's page, Topology and the Report all read a service
through here, so they agree on its status and its numbers. Before, each computed
them its own way: three readings for one service, and a 5-minute snapshot labelled
as nothing.

    status ─────────▶ the worst of its SLOs' statuses (slo/status.py), "no_slo" without
                      SLOs; from the saved budgets, never measured on a request
    status_since ───▶ when the status last changed: recorded by the worker after the SLO
                      agent saves budgets (record_service_statuses), never on a read
    numbers ────────▶ one batched sli_window over [from, to) on each service's whole series:
                      requests ÷ seconds covered, errors ÷ requests (request-weighted, not a
                      mean of the operations' rates), p50 and p99 from the merged histogram;
                      the requests it served, counted as its SLOs count them (series.py): its
                      entry spans, not the middleware or calls inside each request, or every
                      span of a service that serves nothing
    health ─────────▶ the health scorer's score and its weighted components, judged against
                      the range's own requests (judged_health; left out by the Report:
                      with_health=False)
    history ────────▶ per slice, the worst of the SLOs' statuses in it and the SLOs at it,
                      fastest burn first (status_history)
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from agenttel_server.models.service import (
    SERVICE_STATUSES,
    HealthComponent,
    Service,
    ServiceStatusHistory,
    ServiceSummary,
    StatusSlice,
)
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal
from agenttel_server.models.telemetry_store import OperationKey, SliBucket
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.health import (
    HealthScore,
    error_rate_score,
    failure_cap,
    health_scorer,
    overall_score,
    status_from_score,
)
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import WARMUP, warm_up_starts
from agenttel_server.platform.slo.reads import sli_window, slo_series
from agenttel_server.platform.slo.status import slice_status, slo_status, worst
from agenttel_server.platform.slo.windows import Counts, bad_ratio, burn_rate
from agenttel_server.platform.storage import storage
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.series import plan_series, to_utc
from agenttel_server.platform.time_range import TimeRange

logger = logging.getLogger(__name__)

NO_SLO = "no_slo"


# --- status ----------------------------------------------------------------------------------


def service_status(slos: Sequence[SloDefinition], budgets: Mapping[str, SloBudget]) -> tuple[str, dict[str, int]]:
    """A service's status now and its SLOs' counts by status (zeros left out).

    The status is the worst SLO status, or "no_slo" without SLOs. Each SLO's is the one
    the SLO agent saved with its budget (firing burn alerts included); a budget saved
    without one gets ``slo_status`` of it. An SLO not measured yet has no data.
    """
    statuses = [
        (budgets[slo.id].status or slo_status(budgets[slo.id])) if slo.id in budgets else "no_data"
        for slo in slos
    ]
    return worst(statuses) or NO_SLO, dict(Counter(statuses))


async def service_statuses(
    names: Iterable[str],
    *,
    slos: Sequence[SloDefinition] | None = None,
    budgets: Mapping[str, SloBudget] | None = None,
) -> dict[str, tuple[str, dict[str, int]]]:
    """``service_status`` for each named service, from the saved SLOs and budgets.

    ``slos`` and ``budgets``: every SLO and saved budget of the tenant, when the caller
    has read them already; whichever isn't given is read here (one read each).
    """
    by_service: dict[str, list[SloDefinition]] = {}
    for slo in slos if slos is not None else await storage.list_slos():
        by_service.setdefault(slo.service_name, []).append(slo)
    if budgets is None:
        budgets = await storage.get_all_slo_budgets()
    return {name: service_status(by_service.get(name, []), budgets) for name in names}


async def record_service_statuses(now: datetime | None = None) -> list[str]:
    """Record every service's status for the current tenant; returns those that changed.

    The worker's step after the SLO agent saves budgets. ``status_since`` moves only when
    a service's status changes. API reads never call this.
    """
    services = await storage.list_services()
    statuses = await service_statuses(s.name for s in services)
    return await storage.record_service_statuses(
        {name: status for name, (status, _) in statuses.items()}, now or datetime.now(timezone.utc),
    )


# --- numbers -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Traffic:
    """A service's requests, errors and latency over a range."""

    requests_per_second: float | None
    error_rate: float | None
    p50_ms: float | None
    p99_ms: float | None
    # How many requests (sampling weights summed): 0 with none, None when the store can't answer.
    requests: float | None = None


QUIET = Traffic(requests_per_second=0.0, error_rate=None, p50_ms=None, p99_ms=None, requests=0.0)
UNKNOWN = Traffic(requests_per_second=None, error_rate=None, p50_ms=None, p99_ms=None, requests=None)


def traffic(bucket: SliBucket | None, end: datetime) -> Traffic:
    """The numbers from a service's window bucket.

    The bucket covers [bucket.start, end): the range's start floored to the store's
    resolution, or later when the store's history starts inside the range, so the
    request rate is over the time it actually covers. No requests: a rate of 0 and
    no error rate or percentiles (never 0).
    """
    if bucket is None or bucket.total <= 0:
        return QUIET
    seconds = (end - bucket.start).total_seconds()
    return Traffic(
        # Not rounded: a request a day is a tiny rate, not none.
        requests_per_second=bucket.total / seconds if seconds > 0 else 0.0,
        error_rate=bad_ratio(Counts(bucket.total, bucket.errors)),
        p50_ms=round(bucket.latency_p50_ms, 2) if bucket.latency_p50_ms is not None else None,
        p99_ms=round(bucket.latency_p99_ms, 2) if bucket.latency_p99_ms is not None else None,
        requests=bucket.total,
    )


async def services_traffic(
    tenant_id: str, names: Sequence[str], start: datetime, end: datetime, *, now: datetime, strict: bool = False,
) -> tuple[dict[str, Traffic], datetime | None]:
    """Each service's numbers over [start, end), in one batched read of whole-service series,
    and the start of the window the store read, planned against ``now``, the clock the range came from.

    The window starts at ``start`` floored to the store's resolution, or later when the
    store's history starts inside the range (the oldest time it covers); None when nothing
    was read. When the store can't answer, every number is None (unknown), never 0; with
    ``strict`` the store's error is raised instead.
    """
    if not names:
        return {}, None
    if end <= start:
        return dict.fromkeys(names, QUIET), None
    keys = [OperationKey(name, None) for name in names]
    try:
        window = await sli_window(tenant_id, keys, start, end, now=now, with_p50=True)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError, TelemetryRequestError):
        if strict:
            raise
        logger.warning("Telemetry store can't answer: service numbers unknown for this read", exc_info=True)
        return dict.fromkeys(names, UNKNOWN), None
    covered = next((bucket.start for bucket in window.values()), None)
    return {key.service_name: traffic(window.get(key), end) for key in keys}, covered


# --- the summary -------------------------------------------------------------------------------


def health_components(score: HealthScore) -> dict[str, HealthComponent]:
    return {name: HealthComponent(score=c.score, weight=c.weight) for name, c in score.components.items()}


# Under this many requests in a range, a service's request figure is a count, not a rate, and with
# none of them failed there is too little to score its health by. The SLO agent waits for as many
# spans before it judges an operation's numbers (agents/slo/sample.py, MIN_PROPOSAL_SPANS).
MIN_JUDGED_REQUESTS = 50.0


def judged_health(score: HealthScore | None, found: Traffic) -> HealthScore | None:
    """The scorer's score as the range's own requests allow it. The scorer reads the operations'
    latest few minutes, which can miss what the range holds, or remember what it doesn't:

        no requests in the range ──────────────▶ None: No data, never a score
        a failed request ──────────────────────▶ the error part no better than errors ÷ requests
                                                  over the range, never 100 (MAX_WITH_FAILURES) and
                                                  never above the whole percentage of the range's
                                                  requests that succeeded (failure_cap), nor above
                                                  the scorer's own score: a failure counts however
                                                  few requests there were
        under MIN_JUDGED_REQUESTS, none failed ─▶ None: too few requests to judge
        otherwise, or the store can't answer ──▶ the scorer's score
    """
    if score is None or found.requests is None:
        return score
    if found.requests <= 0:
        return None
    if found.error_rate:
        error_part = score.components.get("error_rate")
        components = dict(score.components)
        if error_part is not None:
            components["error_rate"] = error_part.model_copy(
                update={"score": min(error_part.score, error_rate_score(found.error_rate))},
            )
        overall = min(
            score.overall_score,  # already capped by the failures the snapshot holds
            overall_score(components, failing=True, error_rate=found.error_rate)
            if components
            else failure_cap(found.error_rate),
        )
        return score.model_copy(update={"overall_score": overall, "status": status_from_score(overall), "components": components})
    if round(found.requests) < MIN_JUDGED_REQUESTS:  # whole requests, as the page shows them
        return None
    return score


@dataclass(frozen=True)
class Summaries:
    """The summaries of some services over a range, and where the store's read began."""

    by_name: dict[str, ServiceSummary]
    # The start of the one window read (services_traffic): the range's start floored to
    # the store's resolution, or the store's history start when that is later. None when
    # nothing was read (no services, or the store couldn't answer a lenient read).
    window_start: datetime | None = None


async def summaries_over(
    services: Sequence[Service],
    time_range: TimeRange,
    *,
    scores: Mapping[str, HealthScore] | None = None,
    now: datetime | None = None,
    slos: Sequence[SloDefinition] | None = None,
    budgets: Mapping[str, SloBudget] | None = None,
    proposals: Sequence[SloProposal] | None = None,
    with_health: bool = True,
    strict: bool = False,
) -> Summaries:
    """``summarize_services``, plus the start of the window the store read (the Report's
    ``covered_from`` comes from it). ``now``: the clock the range was parsed against by default."""
    if not services:
        return Summaries(by_name={})
    now = now or time_range.now or datetime.now(timezone.utc)
    names = [s.name for s in services]
    end = min(time_range.end, now)
    statuses = await service_statuses(names, slos=slos, budgets=budgets)
    if proposals is None:
        proposals = await storage.list_slo_proposals("pending")
    pending = Counter(p.service_name for p in proposals if p.status == "pending")
    numbers, window_start = await services_traffic(get_tenant_id(), names, time_range.start, end, now=now, strict=strict)

    summaries: dict[str, ServiceSummary] = {}
    for svc in services:
        status, counts = statuses[svc.name]
        found = numbers[svc.name]
        # The score is worked out from figures read from the store (the worker's derive pass, the SLO agent's budgets):
        # while the store can't answer, they are old ones, so a service whose numbers are unknown has no score either
        answered = found != UNKNOWN
        score = scores.get(svc.name) if scores is not None and answered else None
        if score is None and with_health and answered:
            score = await health_scorer.compute_score(svc.name)
        score = judged_health(score, found)
        summaries[svc.name] = ServiceSummary(
            name=svc.name,
            status=status,
            # Recorded by the worker; until it records this status, when it began is unknown.
            status_since=svc.status_since if svc.status == status else None,
            from_=time_range.start,
            to=end,
            window=time_range.window,
            requests_per_second=found.requests_per_second,
            requests=found.requests,
            error_rate=found.error_rate,
            p50_ms=found.p50_ms,
            p99_ms=found.p99_ms,
            health_score=score.overall_score if score is not None else None,
            health_components=health_components(score) if score is not None else {},
            slo_counts=counts,
            pending_proposals=pending.get(svc.name, 0),
            last_seen=svc.last_seen,
        )
    return Summaries(by_name=summaries, window_start=window_start)


async def summarize_services(
    services: Sequence[Service],
    time_range: TimeRange,
    *,
    scores: Mapping[str, HealthScore] | None = None,
    slos: Sequence[SloDefinition] | None = None,
    budgets: Mapping[str, SloBudget] | None = None,
    proposals: Sequence[SloProposal] | None = None,
    with_health: bool = True,
    strict: bool = False,
) -> dict[str, ServiceSummary]:
    """Every given service's summary over the range, keyed by name.

    ``scores``: health scores already computed for these services (the scorer runs per
    service otherwise; ``with_health=False`` skips it and leaves the score out).
    ``slos``, ``budgets`` and ``proposals``: every SLO, saved budget and SLO proposal of
    the tenant, when the caller has read them (only the pending proposals count); what
    isn't given is read here. ``strict``: raise TelemetryStoreUnavailableError (or
    TelemetryQueryLimitError) when the store can't answer, instead of unknown numbers.
    A range ending in the future is read up to now.
    """
    return (await summaries_over(
        services, time_range, scores=scores, slos=slos, budgets=budgets, proposals=proposals,
        with_health=with_health, strict=strict,
    )).by_name


# --- status history ----------------------------------------------------------------------------


def slo_slice_status(
    slo: SloDefinition, bucket: SliBucket, start: datetime, warm_until: datetime | None,
) -> str:
    """One SLO's status over the slice starting at ``start``: by its burn, and warming_up in
    its first 24 h of history (``warm_until``: a day after its ``measure.warm_up_start``).

    The caller skips slices from before the SLO existed (the status bar does; the Report
    measures an SLO created inside its range over the whole range).
    """
    status = slice_status(sli_counts(slo, bucket), slo.objective)
    if status != "no_data" and warm_until is not None and start < warm_until:
        return "warming_up"
    return status


def _summary(segments: Sequence[StatusSlice], seconds: float) -> dict[str, float]:
    spent = dict.fromkeys(SERVICE_STATUSES, 0.0)
    for seg in segments:
        spent[seg.status] += (seg.end - seg.start).total_seconds()
    # A slice of history has a burn or it doesn't: "stale" is only ever now.
    return {f"{status}_pct": round(100.0 * spent[status] / seconds, 1) if seconds > 0 else 0.0
            for status in SERVICE_STATUSES if status != "stale"}


async def status_history(service: Service, time_range: TimeRange, slices: int) -> ServiceStatusHistory:
    """A service's status over the range in about ``slices`` slices, and the time in each status.

    Slices are the store's SLI buckets: the range ÷ ``slices``, rounded up to whole minutes
    (whole hours for a range starting over 7 days ago) and aligned to multiples of itself,
    so there are ``slices`` or ``slices`` + 1 of them, the first and last clipped to the
    range; a range too short for that many minutes gets one slice per minute.

        per SLO and slice ──▶ its burn ──▶ slice_status
                              warming_up in the 24 h from its own start (its first request, as
                              its budget has it), skipped before it was created
        per slice ─────────▶ the worst of them, or no_slo before the first SLO existed;
                              slo_ids, the SLOs at it, fastest burn first

    Each slice says its unclipped bucket (``bucket_start``, ``bucket_end``), and the history
    the plan it read with (``as_of``, ``step_seconds``, ``resolution_seconds``).

    One batched SLI read for all the service's SLOs, and one of their first requests. Raises
    TelemetryStoreUnavailableError (or TelemetryQueryLimitError) when the store can't answer.
    """
    start, end = time_range.start, time_range.end
    now = time_range.now or datetime.now(timezone.utc)
    step = (end - start) / slices
    slos = await storage.list_slos(service.name)
    if slos:
        series = await slo_series(get_tenant_id(), slos, start, end, step, now=now, with_p99=False)
    else:
        series = {}
    any_series = next(iter(series.values()), None)
    if any_series is not None:
        bucket_starts = [b.start for b in any_series.buckets]
        step, resolution = any_series.step, any_series.resolution
    else:
        plan = plan_series(start, end, step, now=now)
        bucket_starts, step, resolution = plan.bucket_starts(), plan.step, plan.resolution

    begins = await warm_up_starts(get_tenant_id(), slos, now)
    warm_until = {slo.id: begin + WARMUP if (begin := begins.get(slo.id)) is not None else None for slo in slos}
    buckets = {slo_id: {b.start: b for b in found.buckets} for slo_id, found in series.items()}
    segments: list[StatusSlice] = []
    for bucket_start in bucket_starts:
        seg_start, seg_end = max(bucket_start, start), min(bucket_start + step, end)
        if seg_end <= seg_start:
            continue
        judged: list[tuple[str, float | None, str]] = []  # each SLO's status, burn and id
        for slo in slos:
            bucket = buckets.get(slo.id, {}).get(bucket_start)
            if bucket is None or to_utc(slo.created_at) >= seg_end:  # none yet, or not created yet
                continue
            judged.append((
                slo_slice_status(slo, bucket, seg_start, warm_until[slo.id]),
                burn_rate(sli_counts(slo, bucket), slo.objective),
                slo.id,
            ))
        status = worst(s for s, _, _ in judged) or NO_SLO
        segments.append(StatusSlice(
            start=seg_start, end=seg_end, status=status, slo_ids=_fastest_first(judged, status),
            bucket_start=bucket_start, bucket_end=bucket_start + step,
        ))

    return ServiceStatusHistory(
        service_name=service.name,
        from_=start,
        to=end,
        as_of=now,
        step_seconds=int(step.total_seconds()),
        resolution_seconds=int(resolution.total_seconds()),
        segments=segments,
        summary=_summary(segments, (end - start).total_seconds()),
    )


def _fastest_first(judged: Sequence[tuple[str, float | None, str]], status: str) -> list[str]:
    """The ids of the SLOs judged ``status``, fastest burn first: the ones that put the slice there.
    No burn goes last; ties keep the order given (the order the SLOs were created)."""
    at = [(burn, slo_id) for judged_as, burn, slo_id in judged if judged_as == status]
    return [slo_id for _, slo_id in sorted(at, key=lambda pair: (pair[0] is None, -(pair[0] or 0.0)))]

