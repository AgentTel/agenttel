"""SLO Agent — proposes, creates, and tracks SLOs automatically."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ulid import ULID

from agenttel_server.agents.base import WOULD_HAVE_PREFIX, BaseAgent
from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.agents.llm_helpers import parse_and_validate
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.parallel import gather_operation_metrics
from agenttel_server.agents.report_cadence import mark_reported, report_due
from agenttel_server.agents.schemas import SloDecideResponse, SloReasonResponse
from agenttel_server.agents.schemas import SloProposal as SloProposalSchema
from agenttel_server.agents.slo.alert_delivery import (
    CLEARS_WITHIN,
    fired_stamp,
    owed_again,
    raised_within,
    recent_clears,
    resolves_owed,
)
from agenttel_server.agents.slo.baselines import (
    analyze_baseline_shifts,
    compute_percentile_baselines,
    detect_growth_trend,
    detect_maintenance_patterns,
    detect_seasonal_patterns,
    exclude_incident_windows,
)
from agenttel_server.agents.slo.benchmarks import (
    AVAILABILITY_FLOOR,
    LOW_AVAILABILITY,
    MAX_AVAILABILITY_TARGET,
    compare_target_to_industry,
    get_benchmark_for_tier,
    heuristic_availability_target,
    heuristic_latency_target,
    latency_target_ms,
    nines_label,
    snap_availability_target,
)
from agenttel_server.agents.slo.correlation import correlate_incidents_with_budgets
from agenttel_server.agents.slo.formatting import (
    format_ms,
    format_pct,
    format_slo_target,
    tidy_numbers,
)
from agenttel_server.agents.slo.handlers import (
    QuietMark,
    burn_alert_line,
    burn_cleared_line,
    clear_held_back,
    execute_burn_rate_alert,
    execute_burn_rate_alert_cleared,
    execute_incident_budget_impact,
    execute_proposal_rechecks,
    execute_risk_warning,
    execute_skipped_proposal,
    execute_slo_proposal,
    execute_slo_report,
    execute_target_recommendation,
    forget_recorded_open_burns,
    forget_removed_slos,
    note_quiet_time,
    open_burn_alerts,
    record_burn_alert_cleared,
    record_burn_alert_opened,
    recorded_open_burns,
    refuse_if_slo_removed,
    suggestion_line,
    worst_cleared_first,
)
from agenttel_server.agents.slo.learning import (
    PROPOSED,
    summarize_slo_learning,
    track_proposal_outcome,
    track_slo_breach,
)
from agenttel_server.agents.slo.prompts import (
    SLO_ANALYSIS_SYSTEM,
    SLO_BUDGET_ANALYSIS_PROMPT,
    SLO_DECISION_PROMPT,
)
from agenttel_server.agents.slo.recheck import (
    RECHECK_EVERY,
    evidence_update,
    missing_share,
    recheck_due,
    recheck_timed,
    recheck_update,
    wants_baseline,
)
from agenttel_server.agents.slo.reports import generate_compliance_report
from agenttel_server.agents.slo.sample import (
    MIN_AVAILABILITY_TARGET,
    availability_sample,
    availability_wait,
    baseline_bound,
    bound_words,
    cap_provisional,
    cap_to_sample,
    error_rate_upper_bound,
    held_to_the_baseline,
    is_provisional,
    ready_for_proposal,
    sample_decides,
    sample_fields,
    stands_on_the_steps,
    supported_availability,
    tier_floor,
)
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import get_provider_for_scope, log_llm_fallback
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS
from agenttel_server.models.slo import (
    DEFAULT_LATENCY_OBJECTIVE,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
    format_objective,
    format_threshold,
    slo_objective,
    slo_statement,
    slo_statement_short,
    slo_subject,
)
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSet
from agenttel_server.platform.actions import gate_action, has_action_handler
from agenttel_server.platform.benchmarks import PROPOSAL_MIN_NORMAL_HOURS
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.notifications import (
    IN_APP,
    goes_to_channels,
    inbox_severity,
    notification_service,
)
from agenttel_server.platform.service_summary import record_service_statuses
from agenttel_server.platform.slo.burn_events import (
    BURN_AGENT,
    LAST_QUIET_AT,
    OPEN_BURN_ALERTS,
    QUIET_SECONDS,
    RESOLVE_KEPT_PREFIX,
    burn_cleared_stamp,
)
from agenttel_server.platform.slo.measure import (
    ALERT_WINDOWS,
    burn_quiet,
    clear_wait,
    clears_within,
    measure_slos,
)
from agenttel_server.platform.slo.proposals import (
    ROOMY_BUDGET_LEFT,
    availability_note,
    budget_left_at,
    budget_left_words,
    data_hours,
    enough_to_judge,
    headroom_pct,
    history_start,
    hourly_p99s,
    is_a_gap,
    met_pct,
    normal_p99,
    observed_share,
    raise_cap,
    risk_of,
    slow_mode,
    span_words,
    threshold_floor,
    without_verdict,
)
from agenttel_server.platform.slo.reads import (
    BASELINE_DAYS,
    baseline_counts,
    baseline_histories,
    baseline_normals,
    baseline_windows,
    sli_window,
)
from agenttel_server.platform.slo.windows import (
    allowed_bad,
    burn_or_none,
    coverage_span,
    measured_over,
    measured_over_field,
)
from agenttel_server.platform.telemetry.baselines import BASELINE_WINDOW_DAYS
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.series import to_utc

logger = logging.getLogger(__name__)

# How long budgets wait through a telemetry store outage before they read as stale.
STORE_OUTAGE_GRACE = timedelta(minutes=5)
# The alert table's severities, most severe first: an SLO's open burn alerts clear in this order.
_SEVERITIES = list(dict.fromkeys(row.severity for row in ALERT_WINDOWS))


def _target_for_baseline(slo_type: str, baseline: float) -> float:
    """The target a recommendation or a risk warning suggests for a baseline: latency 1.35x the
    baseline p99; availability what 3x the baseline error rate leaves (a proposal's leaves half the
    budget instead, 1 - 2x: ``benchmarks.half_budget_target``), rounded down onto the agent's steps
    (``snap_availability_target``: over 99% to 0.01 points, at or under it to a 0.5-point step, so
    3 x 0.40% suggests 98.5%, never 98.8%) and kept within 90 % to 99.99 % (anything higher is
    100 %, which no target can be)."""
    if slo_type == "availability":
        return max(AVAILABILITY_FLOOR, snap_availability_target(1.0 - baseline * 3))
    return latency_target_ms(baseline * 1.35)


def _availability_target_words(target: float, rate: float, tier: str, rests_on_sample: bool) -> str:
    """What set an availability target, after the sentence that names its rate: it leaves at least
    half its error budget at ``rate`` (``benchmarks.half_budget_target``), the normal error rate or,
    with no baseline, the rate the sample supports at 95%. The ending is chosen by the target: capped
    at the tier maximum only at that maximum; rounded down to a 0.5-point step at or under 99%. Over
    5% failing even 90%, the lowest an SLO accepts, leaves less than half, and the words say that."""
    at_rate = "at that rate" if rests_on_sample else "at the normal error rate"
    shown = round(target, 4)
    if shown <= AVAILABILITY_FLOOR and round(1.0 - 2.0 * rate, 6) < AVAILABILITY_FLOOR:
        return f"The target is 90%, the lowest an SLO accepts: {at_rate} it leaves less than half its error budget."
    if shown >= get_benchmark_for_tier(tier)["availability_target"]:
        tail = f", capped at the {tier} tier maximum"
    elif shown <= LOW_AVAILABILITY:
        tail = ", rounded down to a 0.5-point step"
    else:
        tail = ""
    return f"The target leaves at least half its error budget {at_rate}{tail}."


def _availability_fits(target: float, baseline: float) -> bool:
    """Whether an availability target still fits a baseline that got worse, decided as before
    suggestions were rounded onto the steps: what 3x the baseline error rate leaves, to the nearest
    4 places within 90 % to 99.99 %, is at least the target. A 98.75% target fits an average of
    0.40%, which leaves 98.8%, though the step a suggestion rounds down to, 98.5%, is under it."""
    return min(round(max(1.0 - baseline * 3, AVAILABILITY_FLOOR), 4), MAX_AVAILABILITY_TARGET) >= target


def _model_floor(entry: Mapping[str, object]) -> float:
    """The lowest availability target of a model's that stands for an operation: its tier's lowest
    typical target (``sample.tier_floor``: 99.9% critical, 99.5% standard, 95% background), or where it's
    lower, the target the agent suggests for the operation's error rate (``_target_for_baseline``: one
    that allows 3 times it, rounded down onto the steps, so at least two thirds of the budget left at
    that rate, never under 90%). The rate is the one the agent's own target rests on: the baseline's,
    or with none the sample's 95% upper bound. A model's target under both is looser than the tier's
    range and than any target the agent would suggest: a 50% target, or 95% on a critical-tier
    operation, would seldom spend its budget, so no freeze would come. The agent's own target, which
    leaves half the budget, is never under it. With no rate to read, the 90% an SLO accepts."""
    rate = _optional_float(entry.get("baseline_error_rate"))
    if rate is None:
        sample = availability_sample(entry)
        if sample is None:
            return MIN_AVAILABILITY_TARGET
        rate = error_rate_upper_bound(sample[1], sample[0])
    return min(tier_floor(str(entry.get("tier", "standard"))), _target_for_baseline(SloType.AVAILABILITY.value, rate))


def _under_the_floor(proposal: Mapping[str, object], entry: Mapping[str, object]) -> bool:
    """Whether an availability proposal's target, to 4 places as its card shows it, is under
    ``_model_floor``. What isn't a target (none, or over 1, for Accept to refuse) isn't."""
    target = _optional_float(proposal.get("target"))
    return target is not None and target <= 1.0 and round(target, 4) < _model_floor(entry)


def _optional_float(value: object) -> float | None:
    """Parse an optional numeric field; None when absent or not a number."""
    if value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


# What an operation gets proposed: each by itself, as whatever the other has come to.
PROPOSED_TYPES = (SloType.AVAILABILITY, SloType.LATENCY)
# Who wrote a proposal's reasoning (models/explanation.py): "model" on one the LLM made that stands
# (``_on_the_steps``), kept to its card (SloProposal.worded_by); one without it is the rules'.
_WORDED_BY = "worded_by"


def _skip_stamp(service: object, operation: object) -> str:
    return f"skipped_proposal_{service}_{operation}"


def _unanswered_stamp(service: object, operation: object, slo_type: str) -> str:
    return f"llm_unanswered_{service}_{operation}_{slo_type}"


def _waiting_stamp(service: object, operation: object) -> str:
    """A week apart, what's said of a latency proposal waiting for a normal p99 (``_waiting_entry``). Not
    a look at the operation (``_looked_at_before``): once it has the hours its latency gets a first look,
    and what that skips, if anything, is said in its turn."""
    return f"waiting_proposal_{service}_{operation}"


def _availability_waiting_stamp(service: object, operation: object) -> str:
    """A week apart, what's said of an availability proposal waiting for its sample to settle a target
    (``_availability_waiting_entry``): apart from the latency wait's, as each is said in its own turn."""
    return f"waiting_availability_{service}_{operation}"


# How many availability waits one cycle works out the words of: each can take half a second the first time
# (sample.requests_needed), in a thread off the event loop. The rest stay due, for the cycles after.
AVAILABILITY_WAITS_PER_CYCLE = 20

# How long an operation the agent said was waiting has to stop waiting, with no proposal, skip, request or SLO
# of the type ending it, before the agent says the wait is over (``_wait_ended_entry``). One that drops under
# its proposal's traffic for a few minutes and comes back goes on waiting, with no rows either way.
WAIT_ENDS_AFTER = timedelta(hours=1)

# Where the agent keeps each wait it said and hasn't seen end: {service, operation, slo_type, left_at}, with
# left_at the first cycle it no longer waited, None while it does.
_OPEN_WAIT = "open_wait_"


def _open_wait_key(service: object, operation: object, slo_type: str) -> str:
    return f"{_OPEN_WAIT}{slo_type}_{service}_{operation}"


def _wait_stamp(service: object, operation: object, slo_type: str) -> str:
    """The stamp a wait of this type is said a week apart by."""
    return (_waiting_stamp if slo_type == SloType.LATENCY.value else _availability_waiting_stamp)(service, operation)


def _wait_ended_entry(wait: Mapping[str, object], entry: Mapping[str, object] | None) -> dict[str, object]:
    """What's recorded once an operation the agent said was waiting has stopped waiting with nothing else
    ending it (``WAIT_ENDS_AFTER``): a skip of the type, which ends the wait where the waits are counted
    (audit_facts), and why it stopped."""
    slo_type = str(wait["slo_type"])
    normal = _optional_float(entry.get("baseline_error_rate")) if entry else None
    failing = _current(entry, "error_rate") if entry else None
    if entry is None:
        reason = "it serves too few requests now for the agent to propose from. The agent looks again once it serves more."
    elif slo_type == SloType.AVAILABILITY.value and normal is not None and normal >= 0.1:
        reason = f"its normal error rate is {normal * 100:.2g}%: at 10% or more, the agent proposes no availability SLO."
    elif slo_type == SloType.AVAILABILITY.value and normal is None and (failing or 0.0) >= 0.1:
        reason = f"{failing * 100:.2g}% of its requests fail now: at 10% or more, the agent proposes no availability SLO."  # type: ignore[operator]
    elif slo_type == SloType.LATENCY.value and not _can_propose(entry, SloType.LATENCY):
        reason = "it has no p99 latency now to set a target from. The agent looks again once it has one."
    else:
        reason = "it no longer waits, but no proposal came of it this time. The agent looks again within the hour."
    return {
        "service": wait["service"],
        "operation": wait["operation"],
        "target": None,
        "slo_type": slo_type,
        "reason": reason,
        "wait_ended": True,
    }


def _availability_waits(entries: list[Mapping[str, object]]) -> list[tuple[Mapping[str, object], dict[str, object] | None]]:
    """``sample.availability_wait`` of each entry: CPU-bound, so the agent runs it in a thread."""
    return [(entry, availability_wait(entry)) for entry in entries]


def _answer_key(proposal: Mapping[str, object]) -> str:
    """Where the LLM's last answer on submitting a proposal is kept: one per operation and type."""
    return f"llm_submit_answer_{proposal.get('service')}_{proposal.get('operation')}_{_slo_type(proposal.get('type')).value}"


def _answered_on(proposal: Mapping[str, object]) -> dict[str, object]:
    """What an answer on submitting a proposal holds for: the target, whether it's provisional, and its
    risk. Its reasoning's words and the hours behind it change from one look to the next and leave the
    question the same; a new target, a first full day or a new risk make it a new one."""
    return {"target": proposal.get("target"), "provisional": proposal.get("provisional"), "risk": proposal.get("risk")}


async def _held_subjects(
    existing: Iterable[SloDefinition] | None = None, removed: set[tuple[str, str, str]] | None = None,
) -> set[tuple[str, str, str]]:
    """The (service, operation, type)s not to propose: those with an SLO, or a proposal waiting (the
    daily re-check keeps it up to date), and those a person turned down: "Never" for good, "Not now"
    until the snooze ends. A snooze that has ended isn't proposed afresh either: the re-check
    brings that proposal back. And SLOs a person removed: a renamed route is a new operation, so it's
    still proposed. ``existing`` and ``removed``, if the caller has read them."""
    existing = await storage.list_slos() if existing is None else existing
    removed = {slo.subject for slo in await storage.list_removed_slos()} if removed is None else removed
    return {(s.service_name, s.operation_name, s.slo_type.value) for s in existing} | {
        (p.service_name, p.operation_name, p.slo_type.value)
        for status in ("pending", "rejected", "snoozed")
        for p in await storage.list_slo_proposals(status)
    } | removed


def _current(entry: Mapping[str, object], field: str) -> float | None:
    """Where an operation is now, for a proposal with no normal to start from: its SLI so far
    (``sli_error_rate``, ``sli_latency_p99_ms``: ``SloAgent._with_sli_so_far``), else every span's
    current value (``error_rate``, ``latency_p99_ms``), as when the store couldn't answer."""
    so_far = _optional_float(entry.get(f"sli_{field}"))
    return so_far if so_far is not None else _optional_float(entry.get(field))


def _can_propose(entry: Mapping[str, object], slo_type: SloType) -> bool:
    """Whether an operation's numbers can support this type, as ``_heuristic_proposals`` reads them:
    with no p99, or errors at 10% or more as normal, asking won't get a proposal. With no baseline
    error rate, availability waits until its sample decides it (``sample.sample_decides``)."""
    if slo_type == SloType.LATENCY:
        return (_current(entry, "latency_p99_ms") or 0.0) > 0
    normal = _optional_float(entry.get("baseline_error_rate"))
    if normal is not None:
        return normal < 0.1
    return (_current(entry, "error_rate") or 0.0) < 0.1 and sample_decides(entry)


def _only_what_was_asked(answer: Iterable[SloProposalSchema], asked: Iterable[Mapping[str, object]]) -> list[dict[str, object]]:
    """An LLM's proposals for what it was asked about: an operation and type in ``missing_types``, the
    first for each, with the type in the form everything reads. Anything else could be a duplicate, an
    operation nobody saw, or one on its way past a skip."""
    wanted = {(e["service"], e["operation"], t) for e in asked for t in e["missing_types"]}  # type: ignore[attr-defined]
    kept: dict[tuple[object, object, str], dict[str, object]] = {}
    for proposal in answer:
        fields = proposal.model_dump()
        slo_type = str(fields.get("type", "")).strip().lower()
        subject = (fields.get("service"), fields.get("operation"), slo_type)
        if subject not in wanted or subject in kept:
            logger.info("Leaving out an LLM's proposal it wasn't asked for: %s", subject)
            continue
        kept[subject] = {**fields, "type": slo_type}
    return list(kept.values())


def _slo_type(value: object) -> SloType:
    try:
        return SloType(str(value))
    except ValueError:
        return SloType.AVAILABILITY


def _past_the_cap(
    slo: SloDefinition, window: SliBucket | None, history: Iterable[Mapping[str, object]], now: datetime,
) -> str | None:
    """A warning's words when what would leave half the budget is past the cap, as a proposal says it:
    with no number, since that one would stop the SLO seeing them. None inside the cap."""
    cap = raise_cap(history)
    floor = threshold_floor(window, slo.objective)
    if window is None or cap is None or floor is None or latency_target_ms(floor) <= latency_target_ms(cap):
        return None
    slow, about = slow_mode(window, slo.target)
    left = budget_left_words(slo.objective, observed_share(SloType.LATENCY, slo.target, window))
    tail = (
        "Raising it far enough to leave half would mean the SLO no longer sees those requests."
        if is_a_gap(window, floor, slo.target) else
        f"Leaving half would take about {format_ms(_about(floor))}, over twice the normal p99 of {format_ms(cap / 2)}, "
        "so no new threshold is suggested."
    )
    return (
        f"{slow * 100:.1f}% of requests over {span_words(window.start, now)} take about {format_ms(_about(about or floor))}, "
        f"so {_short_statement(slo, slo.target)} leaves {left} of the budget. {tail}"
    )


def _skip_entry(proposal: Mapping[str, object]) -> dict[str, object]:
    """What's recorded of a proposal not offered, and why."""
    return {
        "service": proposal.get("service", ""),
        "operation": proposal.get("operation", ""),
        "target": proposal.get("target"),
        "slo_type": SloType.LATENCY.value,
        "reason": (
            f"{proposal.get('at_cap', '')} It'll be looked at again as those requests leave the last 14 days."
        ),
    }


def _stopped_serving_entry(entry: Mapping[str, object], missing: list[str]) -> dict[str, object]:
    """What's recorded of an operation that stopped serving and gets no proposal: its SLI counts
    what it serves and counted nothing over the baseline week, so the only figures there are are of its
    calls out or inner work. Of one type when only that one is missing, else of an SLO."""
    return {
        "service": entry.get("service", ""),
        "operation": entry.get("operation", ""),
        "target": None,
        "slo_type": missing[0] if len(missing) == 1 else None,
        "reason": f"it served no requests in the last {BASELINE_WINDOW_DAYS} days, so there is nothing to base a target on.",
    }


def _hours_short_of_a_normal(entry: Mapping[str, object], histories: Mapping[OperationKey, list[dict]]) -> int | None:
    """The hourly p99s an operation has (``hourly_p99s``), while they're too few for a normal p99 and no
    baseline stands in (``normal_p99``): a cap on fewer than 5 could rest on a slow start, and let a
    target built on it through. None once it has a normal."""
    history = histories.get(OperationKey(str(entry["service"]), str(entry["operation"] or "") or None), [])
    if normal_p99(history, _optional_float(entry.get("baseline_latency_p99_ms"))) is not None:
        return None
    return len(hourly_p99s(history))


def _waiting_entry(service: object, operation: object, hourly_readings: int) -> dict[str, object]:
    """What's recorded of a latency proposal not offered yet, waiting for its operation's normal p99. The
    words don't count the readings: one is a clock hour with requests, so "1 hour with requests" can be
    2 minutes of them, and a count's forms at 0 and 1 wouldn't read as the others do (``hourly_readings``
    has it, for the API). The readings are of the last 14 days (``baseline_histories``), the window the
    cap's own skip names."""
    return {
        "service": service,
        "operation": operation,
        "target": None,
        "slo_type": SloType.LATENCY.value,
        "hourly_readings": hourly_readings,
        "reason": (
            "it has too few hours with requests to tell its normal p99 from a slow start. "
            f"It'll be looked at again once it has {PROPOSAL_MIN_NORMAL_HOURS} hours with requests "
            f"in the last {BASELINE_DAYS} days."
        ),
    }


def _waits_for_its_sample(entry: Mapping[str, object]) -> bool:
    """Whether an operation's availability proposal waits only for its sample (``_can_propose``): no baseline
    error rate, requests counted, errors under 10% so far, and a sample that doesn't decide a target yet."""
    return (
        _optional_float(entry.get("baseline_error_rate")) is None
        and availability_sample(entry) is not None
        and (_current(entry, "error_rate") or 0.0) < 0.1
        and not sample_decides(entry)
    )


def _availability_waiting_entry(service: object, operation: object, wait: Mapping[str, object]) -> dict[str, object]:
    """What's recorded of an availability proposal not offered yet, waiting for its sample to settle a
    target it can keep (``sample.availability_wait``): its requests and failures so far, about how many
    requests it needs, and the words the Activity shows (``detail``). ``requests_so_far`` marks it as a wait
    (audit_facts.is_availability_wait)."""
    detail = str(wait["detail"])
    return {
        "service": service,
        "operation": operation,
        "target": None,
        "slo_type": SloType.AVAILABILITY.value,
        **wait,
        "reason": detail[:1].lower() + detail[1:],
    }


def _said_stamp(entry: Mapping[str, object]) -> str:
    """The stamp a skip is said a week apart by: a wait has its own, by type (``_waiting_stamp``,
    ``_availability_waiting_stamp``)."""
    if "hourly_readings" in entry:
        stamp = _waiting_stamp
    elif "requests_so_far" in entry:
        stamp = _availability_waiting_stamp
    else:
        stamp = _skip_stamp
    return stamp(entry["service"], entry["operation"])


def _with_so_far(entry: dict[str, object], so_far: Mapping[str, object]) -> dict[str, object]:
    """An entry with what ``SloAgent._with_sli_so_far`` read of it: stopped serving, whatever its normals;
    where its SLI is so far only while it has no normal for a type, as a normal is where a proposal
    starts from otherwise."""
    if so_far.get("stopped_serving"):
        return {**entry, "stopped_serving": True}
    has_normals = (
        _optional_float(entry.get("baseline_error_rate")) is not None
        and _optional_float(entry.get("baseline_latency_p99_ms")) is not None
    )
    return entry if has_normals else {**entry, **so_far}


def _short_statement(slo: SloDefinition, target: float) -> str:
    """What the SLO would promise at this target: "99% under 400 ms", "99.5%"."""
    return slo_statement_short(slo.slo_type, target, slo_objective(slo.slo_type, target, slo.latency_objective))


def _without_removed(
    proposals: list[dict[str, object]], removed: set[tuple[str, str, str]],
) -> list[dict[str, object]]:
    """The proposals, from the LLM or the heuristics, for what a person hasn't removed."""
    kept: list[dict[str, object]] = []
    for proposal in proposals:
        slo_type = _slo_type(proposal.get("type")).value
        service, operation = str(proposal.get("service", "")), str(proposal.get("operation", "") or "")
        if slo_subject(service, operation, slo_type) in removed:
            logger.info(
                "Not proposing the %s SLO for %s on %s: a person removed it",
                slo_type, operation or "the whole service", service,
            )
            continue
        kept.append(proposal)
    return kept


def _entry_hours(entry: dict[str, object], now: datetime) -> float:
    """Hours of data behind an operation's numbers (observe() sets history_start)."""
    start = entry.get("history_start")
    try:
        return data_hours(datetime.fromisoformat(str(start)), now) if start else 0.0
    except ValueError:
        return 0.0


def _with_sli_normals(entry: dict[str, object], normals: Mapping[str, float]) -> None:
    """A proposal is measured on the SLI, its backtest, share and budget counting what the operation
    serves, so its normals are the SLI's too: its baselines taken as the server takes its own,
    over the same hours, the median of the hourly readings of the last 7 days, a day of them at least
    (``reads.baseline_normals``), or for a quiet operation's error rate the median of its daily rates,
    where a clean hour proves nothing (``baselines.sli_baselines``). For an operation whose spans all
    count they're the server's figures, except that quiet operation's error rate.
    The server's own baselines are of every span under the name, as the current ``error_rate`` and
    ``latency_p99_ms`` are: kept as ``all_spans_baseline_*``, only to compare the two.

        baseline_error_rate      the SLI's normal; without a day of readings the server's figure goes,
                                 an SDK's own stays
        baseline_latency_p99_ms  the same, or the SDK's own if that's lower and the server has none,
                                 so a long slowdown can't become what a proposal starts from

    The latency one is also the known baseline the cap checks 14 days of hourly p99s against
    (``normal_p99``), as the server's 7-day baseline was, or the SDK's when the server had none: a
    week the server would take a baseline over, or what the SDK states, not the readings' own median.
    It's counted as those readings are, so spans of another kind under the name can't stand in for
    it: slow calls out lifting it, or fast inner spans holding the cap down."""
    entry["all_spans_baseline_error_rate"] = _optional_float(entry.get("baseline_error_rate"))
    normal = normals.get("error_rate")
    if normal is not None:
        entry["baseline_error_rate"] = normal
    elif entry.get("computed_baseline_error_rate") is not None:
        entry["baseline_error_rate"] = None

    stated = _optional_float(entry.get("baseline_latency_p99_ms"))
    entry["all_spans_baseline_latency_p99_ms"] = stated
    if entry.get("computed_baseline_latency_p99_ms") is not None:
        stated = None  # the server's, over every span: what replaces it is the SLI's own week
    week = normals.get("latency_p99_ms")
    known = [value for value in (week, stated) if value is not None and value > 0]
    entry["baseline_latency_p99_ms"] = min(known) if known else None


def _hours_behind(slo_type: SloType, window: SliBucket | None, entry: dict[str, object], now: datetime) -> float:
    """Hours of data behind a card's chip. An availability card with a share counts them from where
    its sentence does, the first request: observe()'s start is that hour's floor, so a card on 23.4 h
    wouldn't stop reading Provisional while saying "the last 23 hours". Otherwise observe()'s."""
    if slo_type == SloType.AVAILABILITY and window is not None and window.total > 0:
        return data_hours(window.start, now)
    return _entry_hours(entry, now)


def _untargeted(proposal: SloProposal, entry: dict[str, object] | None) -> bool:
    """An availability card on an operation in today's metrics and still serving, with a normal to read:
    when they give it no target (as when it fails 10% or more), its evidence is still refreshed."""
    return (
        proposal.slo_type == SloType.AVAILABILITY and entry is not None and not entry.get("stopped_serving")
        and _normal_availability(entry) is not None
    )


def _normal_availability(entry: dict[str, object]) -> float | None:
    """The operation's normal availability: its baseline when known, else where it is now (``_current``)."""
    error_rate = _optional_float(entry.get("baseline_error_rate"))
    if error_rate is None:
        error_rate = _current(entry, "error_rate")
    return None if error_rate is None else 1.0 - error_rate


def _within_the_cap(
    proposal: dict[str, object], history: list[Mapping[str, object]], known_baseline: float | None,
) -> dict[str, object]:
    """A latency target no higher than the cap a raise stops at, whoever wrote it: an LLM's, or the
    heuristics' from a normal the cap doesn't read (a slow last week, or where the SLI is so far),
    could otherwise make an outage, or anything else over twice the normal p99, the promise.

    A lowered target states the cap's normal as its ``baseline``, the p99 its reasoning names, and
    its headroom is from that. The baseline it came with can be a slow week's, over the cap: beside
    a target built on the normal, that would be a second p99 and a negative headroom. Its
    ``industry_comparison`` goes too, as a raise's does: it was about the target it had."""
    normal = normal_p99(history, known_baseline)
    if normal is None:
        return proposal
    target = _optional_float(proposal.get("target")) or 0.0
    cap = latency_target_ms(raise_cap(history, known_baseline))
    if target <= cap:
        return proposal
    kept = {key: value for key, value in proposal.items() if key != "industry_comparison"}
    return {**kept, "target": cap, "baseline": normal, "headroom_pct": headroom_pct(SloType.LATENCY, normal, cap), "reasoning": (
        f"Latency SLO based on normal p99 of {format_ms(normal)}. "
        f"Lowered from {format_threshold(target)} to {format_threshold(cap)}, twice the normal p99."
    )}


def with_threshold_floor(
    proposal: dict[str, object],
    window: SliBucket | None,
    history: Iterable[Mapping[str, object]],
    now: datetime,
    objective: float = DEFAULT_LATENCY_OBJECTIVE,
    known_baseline: float | None = None,
) -> dict[str, object]:
    """A latency proposal's threshold, no higher than twice the normal p99, and raised if it has to
    be to leave at least half the budget on the observed baseline: p99 with 10% headroom leaves
    about 43% on ordinary traffic. Whichever path picked the threshold, the LLM or the heuristics,
    new or re-checked, this applies.

    Over the cap, it comes down to it (``_within_the_cap``), with or without a histogram: past that
    an outage or a slow tail would become the promise. A raise goes only as far as that's sound, and
    it says what happened. Too few requests to judge: no raise. Otherwise up to the cap, where it
    stops, ``at_cap``, with its real budget figure and why.

    ``known_baseline``: a real baseline for the operation, of the requests its SLO counts: the SLI's
    last week, or the SDK's own (``_with_sli_normals``). Not the proposal's own ``baseline``, which
    with none known is the last reading: one low reading would drop the cap under a steady p99.

    With no normal p99 (``normal_p99``: no baseline, and under 5 hourly p99s) there's no cap, so no
    latency target is offered or re-checked to a new one then (``_hours_short_of_a_normal``).
    """
    if _slo_type(proposal.get("type")) != SloType.LATENCY:
        return proposal
    history = list(history)
    proposal = _within_the_cap(proposal, history, known_baseline)
    if window is None or not window.latency:
        return proposal
    floor = threshold_floor(window, objective)
    if floor is None or floor <= 0:
        return proposal
    target = _optional_float(proposal.get("target")) or 0.0
    span = span_words(window.start, now)
    if not enough_to_judge(window, objective):
        return {**proposal, "reasoning": (
            f"{without_verdict(str(proposal.get('reasoning', '')))} Only {window.total:,.0f} requests over {span}, so "
            f"{format_objective(objective)} allows {allowed_bad(window.total, objective):.1f} slow ones. "
            "That's too few to judge a budget by, so the threshold isn't raised."
        ).strip()}
    raised = latency_target_ms(floor)
    if raised <= target:
        return proposal
    baseline = _optional_float(proposal.get("baseline")) or 0.0
    normal = normal_p99(history, known_baseline)
    if normal is None:
        return proposal
    cap = latency_target_ms(raise_cap(history, known_baseline))
    opening = f"Latency SLO based on normal p99 of {format_ms(normal)}."
    headroom = {"headroom_pct": headroom_pct(SloType.LATENCY, baseline, raised)} if baseline > 0 else {}
    without_comparison = {key: value for key, value in proposal.items() if key != "industry_comparison"}
    if raised <= cap:
        return {**without_comparison, **headroom, "target": raised, "reasoning": (
            f"{opening} Raised from {format_threshold(target)} to {format_threshold(raised)} "
            f"to leave at least half the budget over {span}."
        )}
    kept = cap  # the target is at or under it (_within_the_cap)
    slow, about = slow_mode(window, kept)
    left = budget_left_words(objective, observed_share(SloType.LATENCY, kept, window))
    moved = f"Raised from {format_threshold(target)} to {format_threshold(kept)}, as far as the cap allows. " if kept > target else ""
    tail = (
        "Raising it far enough to leave half would mean the SLO no longer sees those requests."
        if is_a_gap(window, floor, kept) else
        f"Leaving half would take about {format_ms(_about(floor))}, over twice the normal p99 of {format_ms(normal)}, "
        "so it isn't raised that far."
    )
    what = (
        f"{slow * 100:.1f}% of requests over {span} take about {format_ms(_about(about or floor))}, "
        f"so {format_threshold(kept)} leaves {left} of the budget."
    )
    return {
        **without_comparison,
        **({"headroom_pct": headroom_pct(SloType.LATENCY, baseline, kept)} if baseline > 0 else {}),
        "target": kept,
        "at_cap": what,
        "reasoning": f"{opening} {moved}{what} {tail}",
    }


def _about(value: float) -> float:
    """A measured latency said roughly: two significant figures, so 799 reads about 800."""
    return float(format(value, ".2g"))


def _with_availability_note(
    proposal: dict[str, object], availability: float | None, window: SliBucket | None = None, now: datetime | None = None,
) -> dict[str, object]:
    """An availability proposal says what its target leaves on real requests. With none to read, it
    says so only when that's about nothing at the normal rate, for the card that reads risky on it:
    the default target can go red the day it's accepted."""
    target = _optional_float(proposal.get("target"))
    if _slo_type(proposal.get("type")) != SloType.AVAILABILITY or target is None:
        return proposal
    note = availability_note(target, availability, window, now)
    if note is None:
        return proposal
    return {**proposal, "reasoning": f"{without_verdict(str(proposal.get('reasoning', '')))} {note}".strip()}


def _still_stands(
    proposal: SloProposal,
    entry: Mapping[str, object],
    today: Mapping[str, object],
    window: SliBucket | None,
    history: list[Mapping[str, object]],
    now: datetime,
) -> bool:
    """Whether the rules every new card's target meets leave ``proposal``'s as it is on today's data, as
    they left the model's when its card was made: a threshold's cap and floor (``with_threshold_floor``,
    which holds every threshold, new or re-checked); an availability target's bound on a baseline
    (``sample.baseline_bound``), or on a sample its steps and what the sample supports
    (``stands_on_the_steps``, ``supported_availability``), and its floor (``_model_floor``). The
    re-check holds a target the model proposed only while they do (``recheck.recheck_update``): where
    they'd change it, the data moved."""
    target = proposal.proposed_target
    if proposal.slo_type == SloType.LATENCY:
        kept = with_threshold_floor(
            {"type": SloType.LATENCY.value, "target": target, "baseline": today.get("baseline")},
            window, history, now, proposal.latency_objective,
            known_baseline=_optional_float(entry.get("baseline_latency_p99_ms")),
        )
        return _optional_float(kept.get("target")) == target
    bound = baseline_bound(entry)
    supported = supported_availability(entry)
    return (
        stands_on_the_steps({"target": target}, entry)
        and (bound is None or round(target, 4) <= bound)
        and (supported is None or target <= supported)
        and not _under_the_floor({"target": target}, entry)
    )


def share_fields(slo_type: SloType, target: float, window: SliBucket | None) -> dict[str, object]:
    """A proposal's observed share, and the window it read, as JSON-shaped fields."""
    share = observed_share(slo_type, target, window)
    return {
        "observed_share": share,
        "observed_share_from": window.start.isoformat() if window is not None and share is not None else None,
        "observed_share_days": BASELINE_DAYS if share is not None else None,
    }


def _no_counts_after(
    due: Iterable[SloProposal],
    read_for: Iterable[SloProposal],
    read: Mapping[SloType, Mapping[OperationKey, SliBucket] | None],
    looked_at: Mapping[str, datetime],
    now: datetime,
    untargeted: set[str] | None = None,
) -> dict[str, datetime]:
    """Which cards the store had nothing for, after this run's read, and when. Only cards still waiting
    for a figure, or refreshed with no target from today's metrics (``untargeted``, ids): the rest are
    forgotten. A card read this run counts only if the store answered: one made in an outage is filled
    by the next run."""
    read_ids = {p.id for p in read_for}
    after: dict[str, datetime] = {}
    for proposal in due:
        if not missing_share(proposal) and proposal.id not in (untargeted or set()):
            continue
        if proposal.id not in read_ids:
            if proposal.id in looked_at:
                after[proposal.id] = looked_at[proposal.id]
            continue
        windows = read[proposal.slo_type]
        key = OperationKey(proposal.service_name, proposal.operation_name or None)
        if windows is not None and observed_share(proposal.slo_type, proposal.proposed_target, windows.get(key)) is None:
            after[proposal.id] = now
    return after


def _quiet_this_run(status: object, severity: str) -> bool | None:
    """Whether this run measured ``severity``'s rows of an SLO quiet (``burn_quiet``): None when the SLO wasn't
    measured or has no data in its window ("No data"), False when any row of the SLO fires."""
    budget = getattr(status, "budget", None)
    if status is None or budget is None or not budget.has_data:
        return None
    if getattr(status, "alerts", None):
        return False
    return burn_quiet(getattr(budget, "burn_windows", None), {severity})


def _counted_seconds(alert: Mapping[str, object]) -> float:
    """An open alert's ``QUIET_SECONDS``: the measured quiet time it has counted, in seconds; 0 when absent or not
    a count of seconds."""
    seconds = alert.get(QUIET_SECONDS)
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        return 0.0
    return float(seconds)


def _last_quiet(alert: Mapping[str, object], now: datetime) -> datetime | None:
    """An open alert's ``LAST_QUIET_AT`` as a time (naive read as UTC); None when absent, unreadable or later than
    ``now`` (another clock's: nothing counted up to now)."""
    try:
        last = datetime.fromisoformat(str(alert[LAST_QUIET_AT]))
    except (KeyError, TypeError, ValueError):
        return None
    last = last if last.tzinfo is not None else last.replace(tzinfo=timezone.utc)
    return None if last > now else last


def quiet_counted(alert: Mapping[str, object], now: datetime) -> float:
    """The measured quiet time, in seconds, an open alert has counted once a measured quiet run at ``now`` counts:
    its ``QUIET_SECONDS``, plus the time since ``LAST_QUIET_AT`` when the last run that measured it counted as
    measured quiet too. The first measured quiet run of a stretch adds nothing."""
    last = _last_quiet(alert, now)
    return _counted_seconds(alert) + ((now - last).total_seconds() if last is not None else 0.0)


def burn_quiet_marks(
    opened: Mapping[str, Mapping[str, Mapping[str, object]]], live_slo_ids: set[str],
    statuses: Mapping[str, object], now: datetime,
) -> list[QuietMark]:
    """What this run changes in each live open alert's wait: the measured quiet time it has counted
    (``QUIET_SECONDS``) and the last run that counted as measured quiet (``LAST_QUIET_AT``):

        its rows measured quiet (burn_quiet) ──────▶ counted = quiet_counted, last quiet = now
        a row of the SLO fires, or its rows are ───▶ both dropped: the wait starts again
        measured over their threshold in both windows
        "No data", or not measured this run ───────▶ last quiet dropped, counted kept: the run neither counts
                                                     toward the wait nor starts it again (a run whose observe()
                                                     raised before it got here too: _drop_burn_waits)

    So only time between two measured quiet runs in a row counts, the agent's downtime between them included (no
    run said otherwise). A removed SLO clears at once and has no wait. Only what changes is marked, and each mark
    carries the values it was worked out from (seen): note_quiet_time writes a quiet run's mark only if they're
    still there, and a drop whatever they are. Two cycles that overlap each decide their clears from their own
    read."""
    marks: list[QuietMark] = []
    for slo_id, severities in opened.items():
        if slo_id not in live_slo_ids:
            continue
        status = statuses.get(slo_id)
        for severity, alert in severities.items():
            quiet = _quiet_this_run(status, severity)
            seen = (alert.get(QUIET_SECONDS), alert.get(LAST_QUIET_AT))
            fired_at = str(alert.get("fired_at") or "")
            if quiet is True:
                counted, last = quiet_counted(alert, now), now.isoformat()
                if (counted, last) != seen:
                    marks.append(QuietMark(slo_id, severity, fired_at, seen, counted, last))
            elif quiet is False and seen != (None, None):
                marks.append(QuietMark(slo_id, severity, fired_at, seen, None, None, restarts=True))
            elif quiet is None and seen[1] is not None:
                marks.append(QuietMark(slo_id, severity, fired_at, seen, None, None))
    return marks


def _clears_within(budget: SloBudget, severity: str, now: datetime, looks_every: timedelta) -> float:
    """Minutes until an alert of ``severity`` on this SLO clears once nothing burns (``clears_within``). The agent
    sees it up to two looks late, as the wait starts at the first quiet one and ends at another, and requests are
    read by whole minutes."""
    held = now - to_utc(budget.covered_from) if budget.covered_from is not None else None
    late = 2 * looks_every + timedelta(minutes=1)
    return (clears_within(severity, budget.burn_windows or (), held) + late).total_seconds() / 60


def _short_spans(slos: Iterable[SloDefinition], statuses: Mapping[str, object]) -> dict[str, str]:
    """``coverage_span`` of each SLO measured this run with data, by its id, where it's less than its window."""
    spans: dict[str, str] = {}
    for slo in slos:
        budget = getattr(statuses.get(slo.id), "budget", None)
        if budget is None or not budget.has_data:
            continue
        span = coverage_span(budget.covered_from, slo.window_days, budget.computed_at)
        if span:
            spans[slo.id] = span
    return spans


def cleared_burn_alerts(
    opened: Mapping[str, Mapping[str, Mapping[str, object]]],
    live_slo_ids: set[str],
    statuses: Mapping[str, object],
    spans: Mapping[str, str],
    *,
    now: datetime,
) -> list[dict[str, object]]:
    """The open burn alerts (``open_burn_alerts``) that clear on this run, one entry per SLO:

        SLO no longer live ──────────────────────────▶ every open severity, reason "slo_removed", at once
        measured, with data, no row of it fires, and ─▶ those severities, reason "stopped_firing", with its
        a severity's rows measured in both windows        budget left and the span that covers
        and under their threshold (burn_quiet), its
        measured quiet time with this run's
        (quiet_counted) at least its wait (clear_wait),
        and every more severe open one clears too
        anything else (a row still fires, not measured this run, the store down, no data in the window
        or in a window the severity's row reads, not enough measured quiet time counted) ──▶ nothing for it

    While any row fires the burn is still on, whichever severity first fired. A row that can't fire because
    its short or long window had no requests is "No data", not a burn that stopped: its alert stays open until
    a run measures it under its threshold. Each severity clears on its own run, once measured quiet runs have
    counted its short window (burn_quiet_marks: only time between two measured quiet runs in a row counts), but
    never before a more severe open one: after an escalation, high clears with critical or after it.
    ``statuses``: this run's ``measure_slos``; ``spans``: each measured SLO's ``coverage_span`` when it's less
    than its window."""
    cleared: list[dict[str, object]] = []
    for slo_id, open_severities in opened.items():
        if not open_severities:
            continue
        if slo_id in live_slo_ids:
            status = statuses.get(slo_id)
            due = {
                severity: alert for severity, alert in open_severities.items()
                if _quiet_this_run(status, severity) is True
                and quiet_counted(alert, now) >= clear_wait(severity).total_seconds()
            }
            # A severity clears only if every more severe open one of the SLO clears on this run too. Otherwise
            # that alert's stamp would hold back (_alert_held_back) a burn that returns at the cleared severity,
            # and no new alert would go out for it.
            still_open = [_SEVERITIES.index(s) for s in open_severities if s not in due and s in _SEVERITIES]
            first_open = min(still_open, default=len(_SEVERITIES))
            severities = {
                severity: alert for severity, alert in due.items()
                if severity not in _SEVERITIES or _SEVERITIES.index(severity) < first_open
            }
            if not severities:
                continue
            reason, remaining = "stopped_firing", status.budget.budget_remaining  # type: ignore[union-attr]
            span = spans.get(slo_id)
        else:
            severities = dict(open_severities)
            reason, remaining, span = "slo_removed", None, None
        about = next(iter(open_severities.values()))
        cleared.append({
            "slo_id": slo_id,
            "slo_name": about.get("slo_name", ""),
            "service": about.get("service", ""),
            "operation": about.get("operation", ""),
            "slo_type": about.get("slo_type", ""),
            # The target its alert named, so its resolve names the same, also once the SLO is removed
            **({"statement_short": about["statement_short"]} if about.get("statement_short") else {}),
            "budget_remaining": remaining,
            **({"budget_span": span} if span else {}),
            "reason": reason,
            "severities": sorted(
                # "" for one kept without its time: the value its clear's stamp holds, so it's held back the same
                ({"severity": severity, "fired_at": str(alert.get("fired_at") or "")} for severity, alert in severities.items()),
                key=lambda one: (_SEVERITIES.index(one["severity"]) if one["severity"] in _SEVERITIES else len(_SEVERITIES)),
            ),
        })
    return cleared


@dataclass
class _BurnRun:
    """How far one observe() got with the open burn alerts, for a run that raises."""

    statuses: Mapping[str, object] = field(default_factory=dict)  # what it measured, once it has
    waits_moved: bool = False


class SloAgent(BaseAgent):
    """Analyzes traffic to propose data-driven SLOs and tracks error budgets."""

    display_order = 10
    audits_own_actions = True  # act() and every execute path log
    # Under record-only no proposal is saved and no re-check applied, so these would be
    # decided again every run: their "would have" is written once per episode instead
    # (BaseAgent). A proposal's episode ends when its operation is covered (an SLO, a
    # proposal, or one a person turned down); the re-checks' when none is due.
    record_only_repeats = {
        "propose_slo": ("service", "operation", "slo_type"),
        "recheck_slo_proposals": (),
    }
    # What each action can't run without (BaseAgent.action_needs). A proposal's operation may be
    # blank: the whole service. create_slo and adjust_slo_target say theirs with their handlers.
    action_needs = {
        "propose_slo": ("service", "slo_type", "target", "baseline", "headroom_pct"),
        "skip_slo_proposal": ("service",),
        "burn_rate_alert": ("service", "slo_id"),
        "burn_rate_alert_cleared": ("service", "slo_id"),
        "recommend_target_adjustment": ("slo_id", "service", "new_target"),
        "slo_risk_warning": ("slo_id", "service"),
        "incident_budget_impact": ("incident_id", "slo_id"),
        "generate_slo_report": ("report",),
        "recheck_slo_proposals": ("rechecks",),
    }

    def __init__(self, runtime=None) -> None:
        super().__init__(
            agent_id=BURN_AGENT,
            name="SLO Agent",
            description="Proposes data-driven SLOs based on observed traffic and tracks error budgets",
            runtime=runtime,
        )
        self.memory = AgentMemory(BURN_AGENT)
        coordinator.register_handler(self.id, self.handle_message)
        coordinator.subscribe(self.id, EventType.BUDGET_ZONE_CHANGED, self._on_budget_zone_changed)
        # Each tenant's hourly SLI readings from the last observe, for reason() and
        # the proposal backtests; tenants whose last observe couldn't read them.
        self._histories_by_tenant: dict[str, dict[OperationKey, list[dict]]] = {}
        self._no_history_tenants: set[str] = set()
        # Per tenant, the cards the store last had nothing for, and when. In-process: a restart costs
        # one read each, and nothing else depends on it.
        self._no_counts_looked_at: dict[str, dict[str, datetime]] = {}

    def stop(self) -> None:
        """Stop the agent and clean up event subscriptions."""
        coordinator.unsubscribe(self.id, EventType.BUDGET_ZONE_CHANGED)
        super().stop()

    def register_capabilities(self) -> list:
        from agenttel_server.agents.slo.tools import create_tools
        return create_tools()

    def _param(self, key: str, default: float) -> float:
        """Read a tuning parameter from AgentConfig.params, falling back to *default*."""
        return float(self.config.params.get(key, default))

    # ------------------------------------------------------------------
    # observe: gather telemetry + compute budgets for existing SLOs
    # ------------------------------------------------------------------

    async def observe(self) -> dict[str, object]:
        """Query telemetry for operation baselines and existing SLO budget status.

            operations ──▶ services[] (+ percentile baselines from 14 days of hourly SLI)
            SLOs ──▶ measure_slos ──▶ the open burn alerts' waits, before anything else is written
                 ──▶ budgets[] (+ burn_alerts), saved for the API
                 ──▶ each service's status from the saved budgets (status_since on a change)
            telemetry store down, or a read too costly ──▶ budgets left as last saved,
                                                           no alerts for them this run, marked
                                                           stale (a store outage after 5 minutes)
            it raises before the waits moved ──▶ a run that measured nothing, for every open burn alert
        """
        run = _BurnRun()
        try:
            return await self._observe(run)
        except BaseException:  # a cancelled run too
            if not run.waits_moved:
                await self._drop_burn_waits(run.statuses)
            raise

    async def _observe(self, run: _BurnRun) -> dict[str, object]:
        """observe(), noting in ``run`` how far it got with the open burn alerts."""
        services = await query_engine.list_services()
        if not services:
            # A removed SLO is a recorded fact, not missing telemetry: its alerts clear even with no services left.
            cleared = await self._burn_alert_clears(datetime.now(timezone.utc), {}, {}, None)
            run.waits_moved = True
            return {"cleared_burn_alerts": cleared} if cleared else {}

        observations: dict[str, object] = {"services": [], "budgets": []}
        tenant_id = get_tenant_id()
        now = datetime.now(timezone.utc)

        # Parallel metric fetch across all services/operations
        all_metrics = await gather_operation_metrics(
            services=services,
            get_operations=query_engine.get_operations,
            get_metrics=query_engine.get_operation_metrics,
        )

        # Hourly readings per operation, for baselines, trends, seasonality and
        # the proposals' data hours and backtests.
        history_read = True
        try:
            keys = [OperationKey(e["service"], e["operation"] or None) for e in all_metrics]
            histories = await baseline_histories(tenant_id, keys, now)
            sli_normals = await baseline_normals(tenant_id, keys, now)  # from the same read
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store unavailable: SLO baselines skipped this run")
            histories, sli_normals, history_read = {}, {}, False
        self._histories_by_tenant[tenant_id] = histories
        if history_read:
            self._no_history_tenants.discard(tenant_id)
        else:
            self._no_history_tenants.add(tenant_id)
        first_seen = {s.name: s.first_seen for s in services}
        # Operations with no normal p99 to cap a latency target at, whose latency waits (reason()). Here,
        # read with the rest, so the cycle that brings the hour it waited for reasons again whatever its
        # metrics did: the readings themselves aren't in the observations the fingerprint is of. With
        # the store down nothing is known either way: latency waits for the readings (reason()).
        short_of_a_normal: list[dict[str, object]] = []

        for entry in all_metrics:
            svc_name = entry["service"]
            op_name = entry["operation"]
            obs_entry: dict[str, object] = {
                "service": svc_name,
                "operation": op_name,
                "tier": entry["service_tier"],
                **{k: v for k, v in entry.items()
                   if k not in ("service", "service_tier", "operation")},
            }
            key = OperationKey(svc_name, op_name or None)
            history = histories.get(key, [])
            if history_read:
                # A time, not hours: observations stay the same from run to run
                # (their fingerprint lets the agent skip the LLM when nothing changed).
                obs_entry["history_start"] = history_start(history, first_seen.get(svc_name), now).isoformat()
                _with_sli_normals(obs_entry, sli_normals.get(key, {}))
                if (readings := _hours_short_of_a_normal(obs_entry, histories)) is not None:
                    short_of_a_normal.append({"service": svc_name, "operation": op_name, "hourly_readings": readings})
            if len(history) >= 10:
                percentiles = compute_percentile_baselines(history)
                if percentiles:
                    obs_entry["percentile_baselines"] = percentiles
            observations["services"].append(obs_entry)  # type: ignore[union-attr]
        if short_of_a_normal:
            observations["short_of_a_normal_p99"] = short_of_a_normal

        # Budgets and burn alerts for existing SLOs, from the SLI series.
        existing_slos = await storage.list_slos()
        store_answered = True
        try:
            statuses = await measure_slos(tenant_id, existing_slos, now)
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store can't answer: SLO budgets left as last saved")
            statuses = {}
            store_answered = False
        run.statuses = statuses
        spans = _short_spans(existing_slos, statuses)
        looks_every = timedelta(seconds=self.config.loop_interval_seconds)
        # The burn alerts to clear: their SLO stopped burning, or was removed. Before anything below that writes to
        # the database: whatever fails after this, the run counts for their waits as it measured them. A clear lost
        # with the rest of a failed run is found again on the next quiet one: its wait has passed.
        cleared = await self._burn_alert_clears(now, statuses, spans, {slo.id for slo in existing_slos})
        run.waits_moved = True
        if cleared:
            observations["cleared_burn_alerts"] = cleared
        await self._mark_unmeasured(existing_slos, statuses, store_answered, now)
        await self._clear_resolved_alerts(statuses)
        await forget_removed_slos(self.memory, {slo.id for slo in await storage.list_removed_slos()})

        for slo in existing_slos:
            status = statuses.get(slo.id)
            if status is None:
                continue
            budget = status.budget
            await storage.save_slo_budget(budget)
            if not budget.has_data:
                continue  # no requests in the window, or too few to measure: nothing to decide on
            span = spans.get(slo.id)
            observations["budgets"].append({  # type: ignore[union-attr]
                "slo_id": slo.id,
                "slo_name": slo.name,
                "service": slo.service_name,
                "operation": slo.operation_name,
                "slo_type": slo.slo_type.value,
                "target": slo.target,
                "objective": slo.objective,
                "statement": slo.statement,
                "statement_short": slo.statement_short,
                "budget_remaining": budget.budget_remaining,
                "burn_rate": budget.burn_rate,
                "budget_minutes_remaining": budget.budget_minutes_remaining,
                "burn_alerts": [{**alert, CLEARS_WITHIN: _clears_within(budget, str(alert["severity"]), now, looks_every)} for alert in status.alerts],
                "warming_up": budget.warming_up,
                **({"covered_from": status.covered_from.isoformat()} if status.covered_from else {}),
                # How much of its window the budget covers, when it's less: an alert quoting it says so
                **({"budget_span": span} if span else {}),
            })

        # Every service's status from the budgets just saved; its status_since moves only
        # when the status changes. The API reads these, never writes them.
        try:
            await record_service_statuses(now)
        except Exception:
            logger.warning("Service statuses not recorded this run", exc_info=True)

        # Capability 3: Collect active incidents for correlation
        active_incidents = await storage.list_incidents(status="active")
        observations["active_incidents"] = [
            {
                "id": inc.id,
                "title": inc.title,
                "severity": inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity),
                "service_name": inc.service_name,
                "operation_name": inc.operation_name,
                "detected_at": inc.detected_at.isoformat(),
            }
            for inc in active_incidents
        ]

        return observations

    async def _burn_alert_clears(
        self, now: datetime, statuses: Mapping[str, object], spans: Mapping[str, str], live_slo_ids: set[str] | None,
    ) -> list[dict[str, object]]:
        """The burn alerts this run clears (cleared_burn_alerts). Under record-only, the open ones it recorded
        (recorded_open_burns); an agent that acts keeps no such copy. ``live_slo_ids`` None: the tenant has no
        services, so nothing was measured: only a removed SLO's alerts can clear, and the SLOs are read only when
        something is open."""
        if self.records_only_for_tenant:
            opened = recorded_open_burns(self.memory)
        else:
            await forget_recorded_open_burns(self.memory)
            opened = open_burn_alerts(self.memory)
        if live_slo_ids is None:
            if not opened:
                return []
            live_slo_ids = {slo.id for slo in await storage.list_slos()}
            # Read again: another cycle may have moved a wait while the SLOs were read.
            opened = recorded_open_burns(self.memory) if self.records_only_for_tenant else open_burn_alerts(self.memory)
        # The waits this run moves, then what clears: both from the open alerts as read before this run's marks.
        # A clear counts this run's quiet time as its mark does (quiet_counted), and a run that drops a severity's
        # wait clears neither that severity nor a less severe one.
        marks = burn_quiet_marks(opened, live_slo_ids, statuses, now)
        if marks:
            await note_quiet_time(self.memory, marks, records_only=self.records_only_for_tenant)
        return cleared_burn_alerts(opened, live_slo_ids, statuses, spans, now=now)

    async def _drop_burn_waits(self, statuses: Mapping[str, object]) -> None:
        """A run that raised before it moved the open burn alerts' waits measured nothing: each one's last quiet run
        goes and its count stays, as on a run that didn't measure its SLO. Except where ``statuses``, when it got
        that far, measured a burn: that still starts the wait again. A failure here is logged, so the run's own
        error is the one raised."""
        try:
            if self.records_only_for_tenant:
                opened = recorded_open_burns(self.memory)
            else:
                await forget_recorded_open_burns(self.memory)
                opened = open_burn_alerts(self.memory)
            dropped = [
                QuietMark(slo_id, severity, str(alert.get("fired_at") or ""), (None, None), None, None,
                          restarts=_quiet_this_run(statuses.get(slo_id), severity) is False)
                for slo_id, severities in opened.items() for severity, alert in severities.items()
            ]
            await note_quiet_time(self.memory, dropped, records_only=self.records_only_for_tenant)
        except Exception:
            logger.warning("Failed to end the burn alerts' quiet stretch after a run that failed", exc_info=True)

    # ------------------------------------------------------------------
    # reason: LLM-powered analysis of uncovered operations
    # ------------------------------------------------------------------

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        """Use LLM to analyze operations and propose SLO targets."""
        services_data = observations.get("services", [])
        budgets = observations.get("budgets", [])
        active_incidents = observations.get("active_incidents", [])

        if not isinstance(services_data, list) or not services_data:
            return {
                "proposals": [],
                "budgets": budgets if isinstance(budgets, list) else [],
                "cleared_burn_alerts": observations.get("cleared_burn_alerts", []),
                "baseline_shifts": [],
                "incident_correlations": [],
            }

        existing_slos = await storage.list_slos()
        now = datetime.now(timezone.utc)
        removed = {slo.subject for slo in await storage.list_removed_slos()}
        held = await _held_subjects(existing_slos, removed)

        candidates = await self._with_sli_so_far([
            entry for entry in services_data
            if any((entry["service"], entry["operation"], t.value) not in held for t in PROPOSED_TYPES)
            and float(entry.get("throughput_rpm", 0)) >= 1
            and ready_for_proposal(entry)  # enough spans, or a baseline (sample.py)
            # Only where requests come in: not INTERNAL work or calls out
            and entry.get("span_kind", "") not in NON_ENTRY_SPAN_KINDS
        ], now)
        # One that stopped serving gets none, and says why where a person will see it: what's left to
        # propose from is its calls out or inner work, which its SLO wouldn't count.
        stopped = [
            _stopped_serving_entry(entry, missing) for entry in candidates if entry.get("stopped_serving")
            and (missing := [t.value for t in PROPOSED_TYPES if (entry["service"], entry["operation"], t.value) not in held])
        ]
        candidates = [entry for entry in candidates if not entry.get("stopped_serving")]
        # A latency target with no normal p99 to cap it at, as in a new operation's first hours, isn't
        # asked for or proposed yet, and that says why where a person will see it (observe() read which).
        listed = observations.get("short_of_a_normal_p99")
        short = {
            (w.get("service"), w.get("operation")): int(w.get("hourly_readings") or 0)
            for w in (listed if isinstance(listed, list) else []) if isinstance(w, dict)
        }
        waiting = {
            (entry["service"], entry["operation"]): short[(entry["service"], entry["operation"])]
            for entry in candidates
            if (entry["service"], entry["operation"]) in short
            and (entry["service"], entry["operation"], SloType.LATENCY.value) not in held
            and _can_propose(entry, SloType.LATENCY)
        }
        uncovered = [
            # The LLM sees the flag and the sample; cap_provisional and cap_to_sample enforce them either way.
            {
                **entry, "provisional": is_provisional(entry, _entry_hours(entry, now)), "missing_types": missing,
                **(sample_fields(entry) if SloType.AVAILABILITY.value in missing else {}),
            }
            for entry in candidates
            if (missing := [
                t.value for t in PROPOSED_TYPES
                if (entry["service"], entry["operation"], t.value) not in held and _can_propose(entry, t)
                and not (t == SloType.LATENCY and (entry["service"], entry["operation"]) in waiting)
            ])
        ]
        provisional = {(e["service"], e["operation"]) for e in uncovered if e["provisional"]}

        proposals: list[dict[str, object]] = []
        skipped: list[dict[str, object]] = []
        # One already skipped comes back here as its requests leave the 14 days, and one the LLM was asked
        # about and answered nothing for stays missing. Either can last, so it's the heuristics alone,
        # hourly, rather than an LLM call and a long read every cycle.
        first_look: list[dict[str, object]] = []
        looked_at: list[dict[str, object]] = []
        for entry in uncovered:
            types = [str(t) for t in entry["missing_types"]]  # type: ignore[attr-defined]
            unasked = [t for t in types if not self._looked_at_before(entry, t)]
            if unasked:
                first_look.append({**entry, "missing_types": unasked})
            if len(unasked) < len(types):
                looked_at.append({**entry, "missing_types": [t for t in types if t not in unasked]})
        again = await self._skipped_due_again(looked_at, now)
        allowed = {
            (e["service"], e["operation"], t) for e in [*first_look, *again] for t in e["missing_types"]  # type: ignore[attr-defined]
        }
        if first_look:
            try:
                llm = get_provider_for_scope("background")
                llm_data: dict[str, object] = {
                    "operations": first_look,
                    "existing_slos": [
                        {
                            "service": s.service_name,
                            "operation": s.operation_name,
                            "type": s.slo_type.value,
                            "target": s.target,
                            "objective": s.objective,
                        }
                        for s in existing_slos
                    ],
                }
                learning_ctx = summarize_slo_learning(self.memory)
                if learning_ctx:
                    llm_data["learning_context"] = learning_ctx
                response = await llm.analyze(
                    system_prompt=SLO_ANALYSIS_SYSTEM,
                    data=llm_data,
                    question=SLO_BUDGET_ANALYSIS_PROMPT,
                )
                # The prompt asks for an array, which SloReasonResponse reads as its proposals.
                validated = parse_and_validate(response.content, SloReasonResponse)
                if validated is not None:
                    proposals = self._on_the_steps(_only_what_was_asked(validated.proposals, first_look), first_look)
                    await self._note_unanswered(first_look, proposals, now)
                else:
                    proposals = self._heuristic_proposals(first_look)
            except Exception as e:
                log_llm_fallback(logger, "LLM analysis failed, falling back to heuristics", e)
                proposals = self._heuristic_proposals(first_look)
        if first_look or again:
            looking_again = {(e["service"], e["operation"], t) for e in again for t in e["missing_types"]}  # type: ignore[attr-defined]
            proposals = [
                *proposals,
                *(
                    p for p in self._heuristic_proposals(again)
                    if (p.get("service"), p.get("operation"), _slo_type(p.get("type")).value) in looking_again
                ),
            ]
            entries = {(e["service"], e["operation"]): e for e in uncovered}
            proposals = _without_removed(cap_to_sample(cap_provisional(proposals, provisional), entries), removed)
            histories_now = self._histories_by_tenant.get(get_tenant_id(), {})
            wanted: dict[tuple[object, object, str], dict[str, object]] = {}
            for p in proposals:
                subject = (p.get("service"), p.get("operation"), _slo_type(p.get("type")).value)
                if subject not in held and subject in allowed:
                    wanted.setdefault(subject, p)  # a type being looked at again can come from both looks
            proposals = list(wanted.values())
            windows = await self._baseline_windows(
                OperationKey(str(p.get("service", "")), str(p.get("operation", "")) or None)
                for p in proposals if _slo_type(p.get("type")) == SloType.LATENCY
            )
            if windows is None or get_tenant_id() in self._no_history_tenants:
                # Nothing to guard a latency threshold with: not offered this run, rather than unguarded.
                # The look an hour after this one comes as usual, and a skip stays a skip until then.
                proposals = [p for p in proposals if _slo_type(p.get("type")) != SloType.LATENCY]
                windows = {}
            # With the store not answering an availability proposal is still offered: no share, its
            # chip by the backtest, and the next run fills it (``missing_share``).
            counts = await self._baseline_counts(
                OperationKey(str(p.get("service", "")), str(p.get("operation", "")) or None)
                for p in proposals if _slo_type(p.get("type")) == SloType.AVAILABILITY
            )
            evidenced: list[dict[str, object]] = []
            for p in proposals:
                entry = entries.get((p.get("service"), p.get("operation"))) or {}
                read = (counts or {}) if _slo_type(p.get("type")) == SloType.AVAILABILITY else windows
                evidenced.append(self._with_agent_target(
                    self._with_evidence(p, entry, histories_now, read, now), entry, histories_now, read, now,
                ))
            proposals = evidenced
            # One that leaves nothing even at the cap can't be met under normal circumstances: not
            # offered, and said where a person will see it (skip_slo_proposal). A re-check of one
            # already pending keeps it, with what it says.
            skipped = [_skip_entry(p) for p in proposals if p.get("skip")]
            proposals = [p for p in proposals if not p.get("skip")]
        waits = [_waiting_entry(service, operation, readings) for (service, operation), readings in waiting.items()]
        # An availability proposal its sample can't settle yet says so too, a week apart. Its words are worked
        # out only when it's due, and off the event loop the API shares, as how many requests it needs takes up
        # to half a second to find: AVAILABILITY_WAITS_PER_CYCLE at most, the rest in the cycles after.
        sample_waiting = [
            entry for entry in candidates
            if (entry["service"], entry["operation"], SloType.AVAILABILITY.value) not in held and _waits_for_its_sample(entry)
        ]
        due = [
            entry for entry in sample_waiting
            if self._wait_due(_availability_waiting_stamp(entry["service"], entry["operation"]), now)
        ][:AVAILABILITY_WAITS_PER_CYCLE]
        availability_waits = [
            _availability_waiting_entry(entry["service"], entry["operation"], wait)
            for entry, wait in (await asyncio.to_thread(_availability_waits, due) if due else [])
            if wait is not None
        ]
        # A wait the agent said ends where the waits are counted once something of its type comes of it; one
        # that stops waiting with nothing coming of it is said to end, an hour on (WAIT_ENDS_AFTER).
        ended = await self._ended_waits(
            waiting_now={
                *((service, operation, SloType.LATENCY.value) for service, operation in waiting),
                *((e["service"], e["operation"], SloType.AVAILABILITY.value) for e in sample_waiting),
            },
            settled={
                *held,
                *((p.get("service"), p.get("operation"), _slo_type(p.get("type")).value) for p in proposals),
                *(
                    (e["service"], e["operation"], t.value) for e in [*stopped, *skipped] for t in PROPOSED_TYPES
                    if e.get("slo_type") in (None, t.value)
                ),
            },
            entries={(e["service"], e["operation"]): e for e in candidates},
            now=now,
        )
        skipped = [*stopped, *waits, *availability_waits, *skipped, *ended]

        # Capability 2: Analyze baseline shifts (last 7 days against the 7 before)
        histories = self._histories_by_tenant.get(get_tenant_id(), {})
        baseline_shifts = analyze_baseline_shifts(
            {(key.service_name, key.operation_name): h for key, h in histories.items()},
        )

        # Capability 3: Correlate incidents with budgets
        incident_correlations = correlate_incidents_with_budgets(
            active_incidents if isinstance(active_incidents, list) else [],
            budgets if isinstance(budgets, list) else [],
        )

        # Enhanced: Detect growth trends and seasonal patterns per service
        growth_trends: list[dict[str, object]] = []
        seasonal_patterns: list[dict[str, object]] = []
        for entry in services_data:
            history = histories.get(OperationKey(entry["service"], entry["operation"] or None), [])
            if len(history) >= 10:
                # Exclude incident windows for cleaner analysis
                clean_history = exclude_incident_windows(
                    history,
                    active_incidents if isinstance(active_incidents, list) else [],
                )
                trend = detect_growth_trend(clean_history)
                if trend.get("is_growing"):
                    growth_trends.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **trend,
                    })

                seasonal = detect_seasonal_patterns(clean_history)
                if seasonal.get("has_daily_pattern") or seasonal.get("has_weekly_pattern"):
                    seasonal_patterns.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **seasonal,
                    })

        # Detect maintenance patterns and suggest correction windows
        suggested_correction_windows: list[dict[str, object]] = []
        for entry in services_data:
            history = histories.get(OperationKey(entry["service"], entry["operation"] or None), [])
            if len(history) >= 20:
                clean_history = exclude_incident_windows(
                    history,
                    active_incidents if isinstance(active_incidents, list) else [],
                )
                maint_patterns = detect_maintenance_patterns(clean_history)
                for mp in maint_patterns:
                    suggested_correction_windows.append({
                        "service": entry["service"],
                        "operation": entry["operation"],
                        **mp,
                    })

        return {
            "proposals": proposals,
            "budgets": budgets if isinstance(budgets, list) else [],
            "cleared_burn_alerts": observations.get("cleared_burn_alerts", []),
            "baseline_shifts": baseline_shifts,
            "incident_correlations": incident_correlations,
            "growth_trends": growth_trends,
            "seasonal_patterns": seasonal_patterns,
            "suggested_correction_windows": suggested_correction_windows,
            "skipped_proposals": skipped,
            # Every operation, for decide()'s daily re-check of waiting proposals.
            "services": services_data,
        }

    def _with_agent_target(
        self,
        proposal: dict[str, object],
        entry: dict[str, object],
        histories: dict[OperationKey, list[dict]],
        windows: Mapping[OperationKey, SliBucket],
        now: datetime,
    ) -> dict[str, object]:
        """A proposal the LLM made (``_on_the_steps`` marks it) with ``agent_target``: the agent's own
        target for the same operation and type on the same data, worked out as its re-check works one
        out (``_todays_own``, then the threshold floor). The re-check keeps the LLM's target, and its
        reasoning, until that one moves or a new card's rules would change the LLM's
        (``recheck.recheck_update``). Without a target of the agent's own for it there's none, and the
        agent's own proposals carry none."""
        if proposal.get(_WORDED_BY) != WordedBy.MODEL.value:
            return proposal
        own = self._todays_own(entry, _slo_type(proposal.get("type")), histories)
        if own is None:
            return proposal
        key = OperationKey(str(proposal.get("service", "")), str(proposal.get("operation", "")) or None)
        own = with_threshold_floor(
            own, windows.get(key), histories.get(key, []), now, DEFAULT_LATENCY_OBJECTIVE,
            known_baseline=_optional_float(entry.get("baseline_latency_p99_ms")),
        )
        return {**proposal, "agent_target": float(own["target"])}  # type: ignore[arg-type]

    def _todays_own(
        self, entry: Mapping[str, object] | None, slo_type: SloType, histories: Mapping[OperationKey, list[dict]],
    ) -> dict[str, object] | None:
        """The agent's own proposal of this type for an operation on today's data, as the heuristics make a
        new card's, before the threshold floor. None with no entry for it in today's metrics, no target
        from them, or for latency no normal p99 to cap a target at."""
        if not entry or (slo_type == SloType.LATENCY and _hours_short_of_a_normal(entry, histories) is not None):
            return None
        return next((p for p in self._heuristic_proposals([dict(entry)]) if _slo_type(p.get("type")) == slo_type), None)

    def _with_evidence(
        self,
        proposal: dict[str, object],
        entry: dict[str, object],
        histories: dict[OperationKey, list[dict]],
        windows: Mapping[OperationKey, SliBucket],
        now: datetime,
    ) -> dict[str, object]:
        """A proposal with what it rests on: a threshold that leaves half the budget, hours of
        data, provisional, the hourly backtest of its target (met_pct), the share of requests
        under it, and its risk; reasoning numbers rounded."""
        slo_type = _slo_type(proposal.get("type"))
        key = OperationKey(str(proposal.get("service", "")), str(proposal.get("operation", "")) or None)
        window = windows.get(key)
        proposal = with_threshold_floor(
            proposal, window, histories.get(key, []), now, known_baseline=_optional_float(entry.get("baseline_latency_p99_ms")),
        )
        target = float(proposal.get("target", 0) or 0)  # type: ignore[arg-type]
        if slo_type == SloType.AVAILABILITY:
            # An LLM's too, as the heuristic path has it, and under the 100% nobody can accept. Over 1 isn't
            # a target at all: it stays what it is, for Accept to refuse.
            rounded = round(target, 4)
            target = rounded if rounded > 1 else min(rounded, 0.9999)
            proposal = {**proposal, "target": target}
        hours = _hours_behind(slo_type, window, entry, now)
        met = met_pct(histories.get(key, []), slo_type, target)
        # What was measured, when it was: a card's figure and chip don't rest on what an LLM wrote.
        stated = _optional_float(proposal.get("baseline"))
        measured = _normal_availability(entry)
        availability = measured if measured is not None else (stated if stated and stated > 0 else None)
        if slo_type == SloType.AVAILABILITY and measured is not None and measured != stated:
            proposal = {**proposal, "baseline": measured, "headroom_pct": headroom_pct(slo_type, measured, target)}
        share = share_fields(slo_type, target, window)
        objective = slo_objective(slo_type, target, DEFAULT_LATENCY_OBJECTIVE)
        proposal = _with_availability_note(proposal, availability, window, now)
        if proposal.get("at_cap") and (budget_left_at(objective, share["observed_share"]) or 0.0) <= 0:  # type: ignore[arg-type]
            proposal = {**proposal, "skip": True}
        risk = risk_of(
            slo_type, objective, availability, share["observed_share"], met, hours,  # type: ignore[arg-type]
            enough_requests=enough_to_judge(window, objective),
        )
        return {
            **proposal,
            **share,
            "reasoning": tidy_numbers(without_verdict(str(proposal.get("reasoning", "")), risk)),
            "data_hours": hours,
            "provisional": is_provisional(entry, hours),
            "met_pct": met,
            "risk": risk.value,
        }

    async def _with_sli_so_far(self, entries: list[dict[str, object]], now: datetime) -> list[dict[str, object]]:
        """Each operation given whether it stopped serving, and those with no normal yet for a type where
        their SLI is so far: errors over requests, and the p99, of what an SLO on them would count over
        the server's baseline week up to now (``sli_error_rate``, ``sli_latency_p99_ms``). A proposal
        with no normal, in an operation's first day, starts there (``_current``), not from every span's
        current values, which count its calls out too. That's also where its first minutes are,
        before a whole hour of readings. One whose SLI counts what it serves (it had a deciding span in
        the lookback) and counted nothing over the week stopped serving (``stopped_serving``): no
        proposal rests on what's left, its calls out or inner work, whatever normals it has, as a
        baseline the AgentTel SDK states is no reading of what it serves. One read, of every operation
        here. With the store not answering, or nothing counted, an entry stays as it was."""
        tenant_id = get_tenant_id()
        keys = sorted(
            {OperationKey(str(entry["service"]), str(entry["operation"] or "") or None) for entry in entries},
            key=lambda k: (k.service_name, k.operation_name or ""),
        )
        if not keys or tenant_id in self._no_history_tenants:
            return entries  # with no readings there are no SLI normals either: the server's baselines stand
        try:
            found = await sli_window(tenant_id, keys, now - timedelta(days=BASELINE_WINDOW_DAYS), now, now=now)
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store can't answer: proposals with no normal start from every span this run")
            return entries
        so_far = {
            (key.service_name, key.operation_name or ""): {
                "sli_error_rate": min(bucket.errors, bucket.total) / bucket.total,
                # The sample behind it, which an availability target with no normal rests on (sample.py).
                "sli_requests": bucket.total,
                "sli_errors": min(bucket.errors, bucket.total),
                **({"sli_latency_p99_ms": bucket.latency_p99_ms} if bucket.latency_p99_ms else {}),
            } if bucket.total > 0 else {"stopped_serving": True}
            for key, bucket in found.items() if bucket.total > 0 or bucket.sli_set == SliSet.SERVED
        }
        return [_with_so_far(entry, so_far.get((str(entry["service"]), str(entry["operation"] or "")), {})) for entry in entries]

    async def _baseline_windows(self, keys: Iterable[OperationKey]) -> dict[OperationKey, SliBucket] | None:
        """The baseline buckets latency proposals read, one read. None when the store couldn't
        answer, which isn't the same as a key with no histogram: a new latency proposal waits, and a
        re-check leaves the proposal as it is and tries again."""
        wanted = list(keys)
        if not wanted:
            return {}
        try:
            return await baseline_windows(get_tenant_id(), wanted, datetime.now(timezone.utc))
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store can't answer: latency proposals wait for the next run")
            return None

    async def _baseline_counts(self, keys: Iterable[OperationKey]) -> dict[OperationKey, SliBucket] | None:
        """The baseline buckets availability proposals read, every request counted, one read. None when
        the store couldn't answer, which isn't the same as a key with no requests."""
        wanted = list(keys)
        if not wanted:
            return {}
        try:
            return await baseline_counts(get_tenant_id(), wanted, datetime.now(timezone.utc))
        except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
            logger.warning("Telemetry store can't answer: availability shares wait for the next run")
            return None

    def _looked_at_before(self, entry: Mapping[str, object], slo_type: str) -> bool:
        """It was skipped, or the LLM has been asked about this type and answered nothing for it, or
        turned its proposal down when asked which to submit (``_proposals_to_submit``)."""
        return bool(
            self.cadence_stamp(_skip_stamp(entry["service"], entry["operation"]))
            or self.cadence_stamp(_unanswered_stamp(entry["service"], entry["operation"], slo_type))
        )

    def _on_the_steps(
        self, proposals: list[dict[str, object]], asked: list[dict[str, object]],
    ) -> list[dict[str, object]]:
        """An LLM's proposals, with the heuristics' availability proposal, in their words, in place of
        one whose target can't stand where it rests on a sample (``sample.stands_on_the_steps``): off
        the agent's steps, over a cap that isn't the most its sample supports, or over a tier's ceiling
        that is at or under what the sample supports. One on a baseline error rate is held to the
        tier's ceiling and the target that leaves half the budget at the normal error rate, as the
        heuristics' is (``sample.held_to_the_baseline``): lowered to that, or the heuristics' in its place
        where every sentence of its reasoning is about the target it had. One under the floor
        (``_model_floor``) gives way to the heuristics' too. With no heuristics' proposal for that
        operation there's none, and the next look is the heuristics' too. What's kept of the LLM's is
        marked as its (``worded_by`` "model"), for ``_with_agent_target`` and the card."""
        entries = {(e["service"], e["operation"]): e for e in asked}
        kept: list[dict[str, object]] = []
        for proposal in proposals:
            entry = entries.get((proposal.get("service"), proposal.get("operation")))
            if entry is None or _slo_type(proposal.get("type")) != SloType.AVAILABILITY:
                kept.append({**proposal, _WORDED_BY: WordedBy.MODEL.value})
                continue
            held = held_to_the_baseline(proposal, entry) if stands_on_the_steps(proposal, entry) else None
            if held is not None and not _under_the_floor(held, entry):
                kept.append({**held, _WORDED_BY: WordedBy.MODEL.value})
                continue
            logger.info(
                "An LLM's availability target %s for %s %s can't stand as the agent's rules hold it: the heuristics' proposal instead",
                proposal.get("target"), proposal.get("service"), proposal.get("operation"),
            )
            kept.extend(p for p in self._heuristic_proposals([entry]) if _slo_type(p.get("type")) == SloType.AVAILABILITY)
        return kept

    async def _note_unanswered(
        self, asked: list[dict[str, object]], answered: list[dict[str, object]], now: datetime,
    ) -> None:
        """What the LLM was asked about and gave no proposal for: asking every cycle won't change that."""
        given = {(p.get("service"), p.get("operation"), str(p.get("type", "")).lower()) for p in answered}
        for entry in asked:
            for slo_type in entry["missing_types"]:  # type: ignore[attr-defined]
                if (entry["service"], entry["operation"], slo_type) not in given:
                    await self.memory.set(
                        self.cadence_key(_unanswered_stamp(entry["service"], entry["operation"], slo_type)), now.isoformat(),
                    )

    async def _skipped_due_again(self, entries: list[dict[str, object]], now: datetime) -> list[dict[str, object]]:
        """The skipped operations an hour past their last look, and it's now their look."""
        due: list[dict[str, object]] = []
        for entry in entries:
            key = self.cadence_key(f"skip_looked_{entry['service']}_{entry['operation']}")
            last = self.memory.get(key)
            if not last or now - datetime.fromisoformat(str(last)) >= timedelta(hours=1):
                await self.memory.set(key, now.isoformat())
                due.append(entry)
        return due

    async def _end_proposal_episodes(self) -> None:
        """Under record-only a would-be proposal is recorded once per episode: the episode
        ends when the agent stops proposing for that operation and type, because it has an
        SLO or a proposal, or a person turned the proposal down (as reason() leaves them
        out). Run every cycle, as decide() is (reason() isn't, when nothing changed)."""
        prefix = f"{WOULD_HAVE_PREFIX}propose_slo:"
        if not any(self.memory.get(key) is not None for key in self.memory.keys_with_prefix(prefix)):
            return
        subjects = {(s.service_name, s.operation_name, s.slo_type.value) for s in await storage.list_slos()} | {
            (p.service_name, p.operation_name, p.slo_type.value)
            for status in ("pending", "rejected", "snoozed")
            for p in await storage.list_slo_proposals(status)
        } | {slo.subject for slo in await storage.list_removed_slos()}
        for svc, op, slo_type in subjects:
            await self.end_would_have("propose_slo", {"service": svc, "operation": op, "slo_type": slo_type})

    def _heuristic_proposals(
        self, operations: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        """Fallback heuristic when LLM is unavailable.

        An availability target leaves half its error budget at the normal error
        rate, or with no baseline at the rate its sample supports
        (``benchmarks.half_budget_target``), and its reasoning says so
        (``_availability_target_words``); a latency target uses dynamic
        headroom based on variance. Adds industry comparison context: for an
        availability target, only where it rests on a baseline.
        """
        proposals: list[dict[str, object]] = []
        for entry in operations:
            if entry.get("stopped_serving"):
                continue  # what's left is its calls out or inner work (_with_sli_so_far): nothing to propose
            error_rate = float(entry.get("error_rate", 0) or 0)  # of every span: only beside its baseline
            current_error_rate = _current(entry, "error_rate") or 0.0
            p99 = _current(entry, "latency_p99_ms") or 0.0
            baseline_error_rate = _optional_float(entry.get("baseline_error_rate"))
            baseline_p99 = _optional_float(entry.get("baseline_latency_p99_ms"))
            tier = str(entry.get("tier", "standard"))

            # Compute variance from percentile baselines if available
            percentiles = entry.get("percentile_baselines", {})
            error_stddev = 0.0
            latency_stddev = 0.0
            if isinstance(percentiles, dict):
                er_stats = percentiles.get("error_rate", {})
                if isinstance(er_stats, dict):
                    error_stddev = float(er_stats.get("stddev", 0))
                lat_stats = percentiles.get("latency_p99_ms", {})
                if isinstance(lat_stats, dict):
                    latency_stddev = float(lat_stats.get("stddev", 0))

            normal_error_rate = (
                baseline_error_rate if baseline_error_rate is not None else current_error_rate
            )
            # The current error rate is of every span: it's compared with a baseline of every span.
            compared_with = (
                _optional_float(entry["all_spans_baseline_error_rate"])
                if "all_spans_baseline_error_rate" in entry else normal_error_rate
            )
            if compared_with == 0 and baseline_error_rate is not None and baseline_error_rate > 0:
                # The server's median over every span is 0 and the SLI's normal isn't, as for a quiet
                # operation read over days (baselines.sli_baselines): compared with the SLI's normal.
                compared_with = baseline_error_rate
            # With no baseline the target rests on the sample: built from the error rate it supports at
            # 95%, not from its point estimate, and never above what it supports (sample.py). With
            # nothing counted, or less supported than an SLO accepts, there's no target to give.
            sample = availability_sample(entry)
            supported = supported_availability(entry)
            rests_on_sample = baseline_error_rate is None
            if normal_error_rate < 0.1 and (
                not rests_on_sample or supported is not None and supported >= MIN_AVAILABILITY_TARGET
            ):
                avail_target, normal_avail = heuristic_availability_target(
                    error_rate_upper_bound(sample[1], sample[0]) if sample is not None else current_error_rate,
                    baseline_error_rate, error_stddev, tier,
                )
                observed_avail = normal_avail
                if rests_on_sample and supported is not None:
                    avail_target = min(avail_target, supported)
                    observed_avail = 1.0 - current_error_rate  # what the card states, as _with_evidence has it
                headroom_pct = round(
                    abs(avail_target - observed_avail) / avail_target * 100, 1
                ) if avail_target > 0 else 0.0

                # Industry comparison, beside a baseline only: a target resting on a sample is the most
                # that sample supports, and the industry's typical target beside it would read as one to
                # raise it to, which the sample can't back. The nines label is a sentence of its own.
                comparison = None if rests_on_sample else compare_target_to_industry(avail_target, "availability", tier)
                label = nines_label(avail_target)
                degraded_note = (
                    f" Current error rate {format_pct(error_rate)} is above normal; the "
                    f"target is based on normal behaviour, not the current incident."
                    if compared_with is not None and error_rate > compared_with * 1.5 and error_rate - compared_with > 0.001
                    else ""
                )
                basis = (
                    f"Availability SLO based on {bound_words(entry)}. " if rests_on_sample
                    else f"Availability SLO based on normal error rate {format_pct(normal_error_rate)}. "
                ) + _availability_target_words(avail_target, 1.0 - normal_avail, tier, rests_on_sample)

                proposals.append({
                    "service": entry["service"],
                    "operation": entry["operation"],
                    "type": "availability",
                    "target": avail_target,
                    "baseline": observed_avail,
                    "headroom_pct": headroom_pct,
                    "reasoning": (
                        f"{basis} "
                        f"{label}.{degraded_note}"
                        f"{'' if comparison is None else ' ' + comparison['recommendation']}"
                    ),
                    **({} if comparison is None else {"industry_comparison": comparison["recommendation"]}),
                    "confidence": 0.7,
                })

            if p99 > 0:
                latency_target, normal_p99_ms = heuristic_latency_target(
                    p99, baseline_p99, latency_stddev, tier
                )
                headroom = round((latency_target / normal_p99_ms - 1.0) * 100, 1)

                # Industry comparison
                comparison = compare_target_to_industry(latency_target, "latency", tier)

                proposals.append({
                    "service": entry["service"],
                    "operation": entry["operation"],
                    "type": "latency",
                    "target": latency_target,
                    "baseline": normal_p99_ms,
                    "headroom_pct": headroom,
                    "reasoning": (
                        f"Latency SLO based on normal p99 of {format_ms(normal_p99_ms)} with dynamic "
                        f"{headroom}% headroom (variance-adjusted). "
                        f"{comparison['recommendation']}"
                    ),
                    "industry_comparison": comparison["recommendation"],
                    "confidence": 0.7,
                })

        return proposals

    # ------------------------------------------------------------------
    # decide: the LLM picks the proposals to submit; the rest is the budgets'
    # ------------------------------------------------------------------

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        """Turn an analysis into actions, one sub-method per kind.

        The LLM is asked only which proposals to submit, and only when there are some
        (``_proposals_to_submit``). Burn alerts, re-checks, target adjustments, incident
        correlations and the report come from the analysis alone.
        """
        proposals = analysis.get("proposals", [])
        budgets = analysis.get("budgets", [])

        if not isinstance(proposals, list):
            proposals = []
        if not isinstance(budgets, list):
            budgets = []
        existing: list[SloDefinition] = []
        if proposals:
            # An analysis can be a cached one: since it was made, a person may have turned one down, or
            # it may already have been proposed.
            existing = await storage.list_slos()
            held = await _held_subjects(existing)
            proposals = [
                p for p in proposals
                if (p.get("service"), p.get("operation"), _slo_type(p.get("type")).value) not in held
            ]

        submit_indexes = await self._proposals_to_submit(proposals, existing)

        await self._end_proposal_episodes()
        actions: list[AgentAction] = []
        # What wasn't proposed comes before what was: the actions run, and their rows are written, in
        # this order, and the audit log reads newest first. So a cycle's proposals read above its
        # skips, and of the two, Home's SLO agent card (the agent's newest row) shows a proposal, not
        # the line saying why another type waits. What follows the proposals is written after them.
        actions.extend(await self._decide_skipped_proposals(analysis.get("skipped_proposals", [])))
        actions.extend(self._decide_proposals(proposals, submit_indexes))
        actions.extend(await self._decide_rechecks(analysis.get("services", [])))
        actions.extend(await self._decide_burn_rate_alerts(budgets))
        actions.extend(await self._decide_cleared_burn_alerts(analysis.get("cleared_burn_alerts", [])))
        actions.extend(await self._decide_resolve_resends())
        actions.extend(
            await self._decide_target_adjustments(
                analysis.get("baseline_shifts", []),
            )
        )
        actions.extend(
            self._decide_incident_correlations(
                analysis.get("incident_correlations", []),
            )
        )
        actions.extend(await self._decide_compliance_report(budgets))
        return actions

    async def _proposals_to_submit(
        self, proposals: list[dict[str, object]], existing: Iterable[SloDefinition],
    ) -> set[int]:
        """The indexes of the proposals to submit, as the LLM answers, beside the SLOs already set on
        their services. With no proposals it isn't asked.

        An answer is kept per operation and type with what it holds for (``_answered_on``): a proposal
        shown again unchanged, from a cached analysis or the hourly look, gets the same answer without
        asking. One the LLM turns down also counts, for reason(), as a type it answered nothing for
        (``_note_unanswered``): it isn't asked to propose it again, and the heuristics look at it hourly.

            proposals ──▶ kept answer for each, where it holds
                      ──▶ the rest asked about, if any ──▶ answer kept ──▶ submit what it chose
            no answer it can read ──▶ submit every one asked about, keep nothing
        """
        submit: set[int] = set()
        asking: list[int] = []
        for i, proposal in enumerate(proposals):
            kept = self.memory.get(_answer_key(proposal))
            if isinstance(kept, dict) and {k: kept.get(k) for k in _answered_on(proposal)} == _answered_on(proposal):
                if kept.get("submit"):
                    submit.add(i)
            else:
                asking.append(i)
        if not asking:
            return submit

        asked = [proposals[i] for i in asking]
        services = {p.get("service") for p in asked}
        validated: SloDecideResponse | None = None
        try:
            llm = get_provider_for_scope("background")
            response = await llm.analyze(
                system_prompt=SLO_ANALYSIS_SYSTEM,
                data={
                    # As they were asked about before agent_target: it's the re-check's, not this question's.
                    "proposals": [
                        {key: value for key, value in p.items() if key not in ("agent_target", _WORDED_BY)} for p in asked
                    ],
                    # For the prompt's duplicate and consistency checks: the SLOs on the same services.
                    "existing_slos": [
                        {
                            "service": s.service_name,
                            "operation": s.operation_name,
                            "type": s.slo_type.value,
                            "target": s.target,
                            "objective": s.objective,
                        }
                        for s in existing if s.service_name in services
                    ],
                },
                question=SLO_DECISION_PROMPT,
            )
            validated = parse_and_validate(response.content, SloDecideResponse)
        except Exception as e:
            log_llm_fallback(logger, "LLM decision failed, submitting all proposals", e)
        if validated is None:
            return submit | set(asking)

        chosen = {asking[i] for i in validated.submit_proposals if i < len(asking)}
        now = datetime.now(timezone.utc)
        for i in asking:
            proposal = proposals[i]
            await self.memory.set(_answer_key(proposal), {**_answered_on(proposal), "submit": i in chosen})
            if i not in chosen:
                slo_type = _slo_type(proposal.get("type")).value
                stamp = _unanswered_stamp(proposal.get("service"), proposal.get("operation"), slo_type)
                await self.memory.set(self.cadence_key(stamp), now.isoformat())
        return submit | chosen

    # -- decide sub-methods ------------------------------------------------

    def _decide_proposals(
        self,
        proposals: list[object],
        submit_indexes: set[int],
    ) -> list[AgentAction]:
        """Create actions for LLM-approved SLO proposals."""
        actions: list[AgentAction] = []
        for idx in sorted(submit_indexes):
            if not 0 <= idx < len(proposals):  # a negative one would count from the end: a proposal twice
                continue
            p = proposals[idx]
            try:
                slo_type = SloType(p.get("type", "availability"))
            except ValueError:
                slo_type = SloType.AVAILABILITY
            target_display = slo_statement(
                slo_type, float(p.get("target", 0)),
                slo_objective(slo_type, float(p.get("target", 0)), DEFAULT_LATENCY_OBJECTIVE),
            )
            baseline = _optional_float(p.get("baseline"))
            baseline_display = (
                ("" if slo_type == SloType.AVAILABILITY else "p99 ") + format_slo_target(slo_type.value, baseline)
                if baseline is not None else "N/A"
            )
            headroom = _optional_float(p.get("headroom_pct"))
            # Its card says whose words its reasoning is: the model's where its proposal stood, else the rules'
            worded_by = WordedBy.MODEL if p.get(_WORDED_BY) == WordedBy.MODEL.value else WordedBy.RULES

            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="propose_slo",
                description=(
                    f"Propose {slo_type.value} SLO for {p.get('operation', '')} on {p.get('service', '')}: "
                    f"{target_display} "
                    f"(baseline: {baseline_display}"
                    # An availability target leaves half its budget at the baseline: no headroom to state.
                    + (
                        "" if slo_type == SloType.AVAILABILITY
                        else f", headroom: {f'{round(headroom, 2):g}' if headroom is not None else 'N/A'}%"
                    )
                    + ")"
                ),
                params={
                    "service": p.get("service", ""),
                    "operation": p.get("operation", ""),
                    "slo_type": p.get("type", "availability"),
                    "target": p.get("target", 0),
                    "baseline": round(baseline, 6) if baseline is not None else 0,
                    "headroom_pct": round(headroom, 2) if headroom is not None else 0,
                    "reasoning": p.get("reasoning", ""),
                    "confidence": p.get("confidence", 0.5),
                    "provisional": p.get("provisional", True),
                    "data_hours": p.get("data_hours", 0.0),
                    "met_pct": p.get("met_pct"),
                    "observed_share": p.get("observed_share"),
                    "observed_share_from": p.get("observed_share_from"),
                    "observed_share_days": p.get("observed_share_days"),
                    "risk": p.get("risk", "risky"),
                    # A target the LLM proposed: the agent's own beside it, for the re-check.
                    **({"agent_target": p["agent_target"]} if p.get("agent_target") is not None else {}),
                },
                tenant_id=get_tenant_id(),
                worded_by=worded_by,
            )
            actions.append(action)
        return actions

    async def _ended_waits(
        self,
        *,
        waiting_now: set[tuple[object, object, str]],
        settled: set[tuple[object, object, str]],
        entries: Mapping[tuple[object, object], Mapping[str, object]],
        now: datetime,
    ) -> list[dict[str, object]]:
        """The waits this agent said that are over with nothing of their type to show it, to say so
        (``_wait_ended_entry``): each open wait (``_OPEN_WAIT``) that no proposal, skip, request or SLO this
        cycle settled, and that hasn't waited for WAIT_ENDS_AFTER, as when the operation drops out of what's
        looked at, its normal error rate comes in at 10% or more, or nothing came of a first look. One that
        something settled is closed with no row: that ends it where the waits are counted. Either way a wait
        that starts again is said at once."""
        ended: list[dict[str, object]] = []
        for key in self.memory.keys_with_prefix(_OPEN_WAIT):
            wait = self.memory.get(key)
            if not isinstance(wait, Mapping):
                continue
            subject = (wait.get("service"), wait.get("operation"), str(wait.get("slo_type")))
            left_at = wait.get("left_at")
            if subject in settled:
                await self._close_wait(subject)
            elif subject in waiting_now:
                if left_at:
                    await self.memory.set(key, {**wait, "left_at": None})
            elif not left_at:
                await self.memory.set(key, {**wait, "left_at": now.isoformat()})
            elif now - datetime.fromisoformat(str(left_at)) >= WAIT_ENDS_AFTER:
                ended.append(_wait_ended_entry(wait, entries.get((subject[0], subject[1]))))
        return ended

    async def _close_wait(self, subject: tuple[object, object, str]) -> None:
        """Forget an open wait, and when it was last said: one that starts again is said at once."""
        service, operation, slo_type = subject
        await self.memory.set(_open_wait_key(service, operation, slo_type), None)
        stamp = _wait_stamp(service, operation, slo_type)
        await self.memory.set(stamp, None)
        await self.memory.set(f"{WOULD_HAVE_PREFIX}{stamp}", None)

    def _wait_due(self, stamp: str, now: datetime) -> bool:
        """Whether what's said under ``stamp``, a skip or a wait, is due again: a week apart by default."""
        last = self.cadence_stamp(stamp)
        repeat = timedelta(hours=self._param("recommendation_repeat_hours", 7 * 24))
        return not last or now - datetime.fromisoformat(str(last)) >= repeat

    async def _decide_skipped_proposals(self, skipped: object) -> list[AgentAction]:
        """Say what wasn't proposed and why, a week apart per operation: "no SLO" with nothing
        saying why looks like the agent never looked."""
        actions: list[AgentAction] = []
        now = datetime.now(timezone.utc)
        for entry in skipped if isinstance(skipped, list) else []:
            stamp = _said_stamp(entry)
            # The end of a wait is said once, when it ends, however recently a skip of the operation was
            if not entry.get("wait_ended") and not self._wait_due(stamp, now):
                continue
            # Of one type, or of an SLO at all (one that stopped serving gets neither)
            kind = f"{entry.get('slo_type')} " if entry.get("slo_type") else ""
            logger.info("Not proposing %sSLO for %s on %s: %s", f"an {kind}" if kind.startswith("a") else f"a {kind}", entry["operation"], entry["service"], entry["reason"])
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="skip_slo_proposal",
                description=f"No {kind}SLO proposed for {entry['operation']} on {entry['service']}: {entry['reason']}",
                params=dict(entry),
                tenant_id=get_tenant_id(),
            )
            actions.append(action)
            await self.stamp_decided(action, self.cadence_key(stamp), now.isoformat())
            slo_type = str(entry.get("slo_type"))
            if entry.get("wait_ended"):
                await self._close_wait((entry["service"], entry["operation"], slo_type))
            elif "hourly_readings" in entry or "requests_so_far" in entry:
                # Open until something of its type comes of it, or it stops waiting (_ended_waits). A row that
                # can't be written gives it back, as it does its stamp.
                await self.stamp_decided(action, _open_wait_key(entry["service"], entry["operation"], slo_type), {
                    "service": entry["service"], "operation": entry["operation"], "slo_type": slo_type, "left_at": None,
                })
        return actions

    async def _decide_rechecks(self, services: object) -> list[AgentAction]:
        """One action re-checking every proposal that is due (agents/slo/recheck.py):
        pending ones a day after their last check (an hour, for an availability card on under a day
        of data), snoozed ones whose snooze ended.

        Skipped while the telemetry store can't be read (there would be no data
        to re-check against), for operations with no traffic right now, and for a
        latency card on one with no normal p99 to cap a new target at. An availability
        card on an operation still serving that gets no target from today's metrics (as
        when it fails 10% or more) keeps its target, and its evidence is refreshed on the
        same timetable.
        """
        tenant_id = get_tenant_id()
        if not isinstance(services, list) or not services or tenant_id in self._no_history_tenants:
            return []
        now = datetime.now(timezone.utc)
        every = timedelta(hours=self._param("proposal_recheck_hours", RECHECK_EVERY.total_seconds() / 3600))
        due = [
            p for status in ("pending", "snoozed")
            for p in await storage.list_slo_proposals(status)
            if recheck_due(p, now, every)
        ]
        if not due:
            self._no_counts_looked_at.pop(tenant_id, None)
            await self.end_would_have("recheck_slo_proposals", {})  # the next one is a new episode
            return []

        entries = {(str(e.get("service")), str(e.get("operation"))): e for e in services if isinstance(e, dict)}
        # Today's target for one with no normal yet starts where its SLI is, as a new proposal's does.
        for entry in await self._with_sli_so_far(
            list({key: entries[key] for p in due if (key := (p.service_name, p.operation_name)) in entries}.values()), now,
        ):
            entries[(str(entry.get("service")), str(entry.get("operation")))] = entry
        histories = self._histories_by_tenant.get(tenant_id, {})
        # With no normal p99 to cap today's latency target at, there's no new one to give it (``_todays_own``).
        fresh_targets = {
            p.id: [own] if (own := self._todays_own(entries.get((p.service_name, p.operation_name)), p.slo_type, histories)) else []
            for p in due
        }
        untargeted = {
            p.id for p in due
            if not fresh_targets[p.id] and _untargeted(p, entries.get((p.service_name, p.operation_name)))
        }
        looked_at = self._no_counts_looked_at.get(tenant_id, {})
        wanted = [
            p for p in due
            if wants_baseline(p, bool(fresh_targets[p.id]), looked_at.get(p.id), now, every, untargeted=p.id in untargeted)
        ]
        read = {
            SloType.LATENCY: await self._baseline_windows(
                OperationKey(p.service_name, p.operation_name or None) for p in wanted if p.slo_type == SloType.LATENCY
            ),
            SloType.AVAILABILITY: await self._baseline_counts(
                OperationKey(p.service_name, p.operation_name or None) for p in wanted if p.slo_type == SloType.AVAILABILITY
            ),
        }
        self._no_counts_looked_at[tenant_id] = _no_counts_after(due, wanted, read, looked_at, now, untargeted)
        rechecks: list[dict[str, object]] = []
        for proposal in due:
            windows = read[proposal.slo_type]
            entry = entries.get((proposal.service_name, proposal.operation_name))
            fresh = fresh_targets[proposal.id]
            if not fresh:
                # No traffic in today's metrics, or no target from them: nothing new to propose,
                # but a card with no figure can still get one from the store's own history.
                key = OperationKey(proposal.service_name, proposal.operation_name or None)
                window = (windows or {}).get(key)
                if proposal.id in untargeted and entry is not None:
                    # The card's target kept, the evidence of today: with no share from the store,
                    # nothing changes, and it's looked for again in an hour (``_no_counts_after``).
                    if observed_share(proposal.slo_type, proposal.proposed_target, window) is not None:
                        hours = _hours_behind(proposal.slo_type, window, entry, now)
                        today = {"target": proposal.proposed_target, "baseline": _normal_availability(entry)}
                        rechecks.append({
                            "proposal_id": proposal.id,
                            "service": proposal.service_name,
                            "operation": proposal.operation_name,
                            "slo_type": proposal.slo_type.value,
                            "from_target": proposal.proposed_target,
                            "update": recheck_update(
                                proposal, today, histories.get(key, []), hours, is_provisional(entry, hours), now, window,
                                keep_target=True,
                            ),
                        })
                    continue
                if missing_share(proposal) and observed_share(proposal.slo_type, proposal.proposed_target, window) is not None:
                    rechecks.append({
                        "proposal_id": proposal.id,
                        "service": proposal.service_name,
                        "operation": proposal.operation_name,
                        "slo_type": proposal.slo_type.value,
                        "from_target": proposal.proposed_target,
                        "update": evidence_update(proposal, window, now),
                    })
                continue
            key = OperationKey(proposal.service_name, proposal.operation_name or None)
            history = histories.get(key, [])
            if windows is None:
                continue  # the store couldn't answer: as it is, and tried again next cycle
            window = (windows or {}).get(key)
            hours = _hours_behind(proposal.slo_type, window, entry, now)
            if (
                missing_share(proposal) and observed_share(proposal.slo_type, proposal.proposed_target, window) is None
                and not recheck_timed(proposal, now, every)
            ):
                continue  # no histogram to fill it from: not an action every cycle
            today = with_threshold_floor(
                fresh[0], window, history, now, proposal.latency_objective,
                known_baseline=_optional_float(entry.get("baseline_latency_p99_ms")),
            )
            today = _with_availability_note(today, _optional_float(today.get("baseline")), window, now)
            # A target the model proposed is held only while a new card's rules would let it stand.
            stands = proposal.agent_target is None or _still_stands(proposal, entry, today, window, history, now)
            rechecks.append({
                "proposal_id": proposal.id,
                "service": proposal.service_name,
                "operation": proposal.operation_name,
                "slo_type": proposal.slo_type.value,
                "from_target": proposal.proposed_target,
                "update": recheck_update(
                    proposal, today, history, hours, is_provisional(entry, hours), now, window, stands=stands,
                ),
            })
        if not rechecks:
            return []

        moved = sum(1 for r in rechecks if r["update"].get("previous_target") is not None)  # type: ignore[union-attr]
        revived = sum(1 for r in rechecks if r["update"].get("status") == "pending")  # type: ignore[union-attr]
        details = [f"{moved} target(s) moved more than 5%"] if moved else []
        details += [f"{revived} back from a snooze"] if revived else []
        return [AgentAction(
            id=str(ULID()),
            agent_id=self.id,
            action_type="recheck_slo_proposals",
            description=(
                f"Re-checked {len(rechecks)} SLO proposal(s) against the latest data"
                + (f": {', '.join(details)}" if details else "")
            ),
            params={"rechecks": rechecks},
            tenant_id=get_tenant_id(),
        )]

    async def _mark_unmeasured(
        self, slos: list[SloDefinition], statuses: dict, store_answered: bool, now: datetime,
    ) -> None:
        """The SLOs that couldn't be measured say so rather than keep reading as healthy: at once
        when only they failed, after STORE_OUTAGE_GRACE when no SLO could be read, so a blip of
        the store doesn't redden every screen."""
        missing = [slo.id for slo in slos if slo.id not in statuses]
        if not missing:
            return
        if not store_answered:
            saved = await storage.get_all_slo_budgets()
            cutoff = now - STORE_OUTAGE_GRACE
            missing = [
                slo_id for slo_id in missing
                if (b := saved.get(slo_id)) is not None and to_utc(b.computed_at) < cutoff
            ]
        try:
            await storage.mark_slo_budgets_stale(missing, now)
        except Exception:
            logger.warning("Unmeasured SLO budgets not marked stale this run", exc_info=True)

    async def _clear_resolved_alerts(self, statuses: dict) -> None:
        """An alert leaves ``active_alerts`` once its row stops firing; an SLO not measured this
        run keeps its alerts."""
        alerts = self.memory.get("active_alerts", []) or []
        if not isinstance(alerts, list):
            return

        def still_firing(alert: object) -> bool:
            if not isinstance(alert, dict) or alert.get("slo_id") not in statuses:
                return True
            hours = (alert.get("alert_window") or {}).get("long_window_hours")
            return any(fired["long_window_hours"] == hours for fired in statuses[alert["slo_id"]].alerts)

        kept = [alert for alert in alerts if still_firing(alert)]
        if len(kept) != len(alerts):
            await self.memory.set("active_alerts", kept)

    def _alert_held_back(self, slo_id: str, alert: dict) -> datetime | None:
        """When this SLO's alert of the same or a higher severity fired, if within the alert's
        own long window, which holds this one back; else None. A higher severity is never held
        back by a lower one. What's held back is still in the SLO's firing rows and status word,
        but sends nothing: a slow burn of its own right after a page raises no ticket for up to
        its row's long window."""
        return raised_within(
            lambda fired: self.cadence_stamp(fired_stamp(slo_id, fired)),
            alert["severity"], alert["long_window_hours"], datetime.now(timezone.utc),
        )

    async def _channels_on(self) -> list[str]:
        """The tenant's channels an alert goes to, as recipients. Unreadable, nobody is tried again this run: new alerts still go."""
        try:
            return [notification_service.recipient(channel) for channel in await notification_service.channels_on()]
        except Exception as exc:
            logger.warning("Couldn't read the channels to see who missed an alert: %s", type(exc).__name__)
            return []

    async def _pages_on(self) -> frozenset[str] | None:
        """The tenant's channels that keep an alert open, as recipients. Unreadable, None: only the bell is asked about then."""
        try:
            return frozenset(await notification_service.pages_on())
        except Exception as exc:
            logger.warning("Couldn't read which channels page: %s", type(exc).__name__)
            return None

    async def _decide_burn_rate_alerts(
        self,
        budgets: list[object],
    ) -> list[AgentAction]:
        """Burn rate alert actions from the multiwindow alerts observe() measured.

        An alert fires when both its long and short window burn at or above
        the threshold (Google SRE workbook, ch. 5) on enough failed requests; the
        most severe one per SLO is raised, unless it's held back (``_alert_held_back``),
        so that an outage's windows clearing one by one don't each page. A budget warming
        up can alert: observe() only has alerts its rows let fire, the same rows the API's
        firing flags show. Each service gets one action a run: the worst SLO's, listing
        every SLO in ``params["slos"]``.

        One held back that somebody missed (a channel that was down) is decided again for them, in an
        action of its own that only ``finishes`` the first: see ``alert_delivery``. Nothing is stamped here:
        a new alert is as it goes out, so a cycle that fails or stops before that raises it next time.
        """
        by_service: dict[tuple[str, bool], list[dict[str, object]]] = {}
        stamps: dict[str, str] = {}
        raised: dict[str, datetime] = {}
        channels: list[str] | None = None  # read once, and only when an alert is held back
        for budget in budgets:
            slo_id = str(budget.get("slo_id", ""))
            triggered = budget.get("burn_alerts") or []
            if not slo_id or not triggered:
                continue
            # The last hour's; None without requests in it, though a longer alert window can still fire.
            burn_rate = burn_or_none(budget.get("burn_rate"))

            alert = triggered[0]  # Highest severity
            raised_at = self._alert_held_back(slo_id, alert)
            if raised_at is not None:
                if self.records_only_for_tenant:
                    continue
                if channels is None:
                    channels = await self._channels_on()
                to = [IN_APP, *(channels if goes_to_channels(inbox_severity(alert["severity"])) else [])]
                if not owed_again(self.memory, slo_id, raised_at, to, datetime.now(timezone.utc)):
                    continue
                raised[slo_id] = raised_at

            service = str(budget.get("service", ""))
            by_service.setdefault((service, raised_at is not None), []).append({
                "threshold": alert["threshold"],
                "slo_id": slo_id,
                "slo_name": budget.get("slo_name", slo_id),
                "service": budget.get("service", ""),
                "operation": budget.get("operation", ""),
                # Its notice names it by operation, type and target, as they were when it fired
                "slo_type": budget.get("slo_type"),
                "statement_short": budget.get("statement_short"),
                "burn_rate": burn_rate,
                "budget_remaining": budget.get("budget_remaining", 0),
                # Said after it in the alert's words while it covers less than the SLO's window
                **({"budget_span": budget["budget_span"]} if budget.get("budget_span") else {}),
                "severity": alert["severity"],
                "alert_window": {
                    "long_window_hours": alert["long_window_hours"],
                    "short_window_minutes": alert["short_window_minutes"],
                    "long_avg_burn_rate": round(float(alert["long_burn_rate"]), 4),
                    "short_avg_burn_rate": round(float(alert["short_burn_rate"]), 4),
                },
                "projected_exhaustion_hours": alert.get("projected_exhaustion_hours"),
                # When it clears if the burn stops, for its words
                **({CLEARS_WITHIN: alert[CLEARS_WITHIN]} if CLEARS_WITHIN in alert else {}),
                "warming_up": bool(budget.get("warming_up", False)),
            })
            if raised_at is None:
                stamps[slo_id] = fired_stamp(slo_id, alert["severity"])

        actions: list[AgentAction] = []
        for (_service, again), entries in by_service.items():
            entries.sort(key=lambda entry: float(entry["threshold"]), reverse=True)  # type: ignore[arg-type]
            slos = [{k: v for k, v in entry.items() if k != "threshold"} for entry in entries]
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="burn_rate_alert",
                # Its line in the activity: the worst SLO by name, as the screens name it, then the others
                description=burn_alert_line(slos, str(slos[0]["severity"])),
                params={**slos[0], "slos": slos},
                tenant_id=get_tenant_id(),
            )
            for slo_id in (str(entry["slo_id"]) for entry in slos):
                if again:
                    action.finishes[slo_id] = raised[slo_id]
                else:
                    action.due_stamps[slo_id] = stamps[slo_id]
            actions.append(action)
        return actions

    async def action_handled(self, action: AgentAction) -> None:
        """A burn alert that was only recorded, or refused, is stamped by its row.

        A burn-rate alert or its clear only recorded (record-only) also changes the record-only copy of the open
        alerts as the real one would have changed: an alert opens its SLOs there, a clear takes them out and gives
        back the "would have" alert stamps. So a recorded burn that stops records its clear once, and one that
        comes back records its alert again, as an agent that acts would clear and page."""
        await self._stamp_due(action)
        if action.status != RECORDED_ONLY_STATUS:
            return
        if action.action_type == "burn_rate_alert":
            await record_burn_alert_opened(self.memory, action, self.cadence_stamp)
        elif action.action_type == "burn_rate_alert_cleared":
            await record_burn_alert_cleared(self.memory, action, self.cadence_stamp)

    async def _stamp_due(self, action: AgentAction) -> None:
        """The stamps a burn alert is due, unless it has them from being sent (``execute_burn_rate_alert``)."""
        for key in map(self.cadence_key, action.due_stamps.values()):
            if key not in action.stamps:
                await self.stamp_decided(action, key)

    async def _decide_cleared_burn_alerts(self, cleared: object) -> list[AgentAction]:
        """Clear actions from the burn alerts observe() found cleared: one action per service a run, the SLO whose
        most urgent alert cleared first, every SLO in ``params["slos"]``. Each (SLO, severity) is stamped with the
        fired_at it clears (``burn_cleared_stamp``): an agent that only records records each clear once, while its
        alert stays open; one that acts holds back a clear that ran while its alert stays listed, and decides one
        that never ran again after its severity's short window (``clear_wait``, ``clear_held_back``)."""
        by_service: dict[str, list[dict[str, object]]] = {}
        stamps: dict[str, list[tuple[str, str]]] = {}
        now = datetime.now(timezone.utc)
        for entry in cleared if isinstance(cleared, list) else []:
            if not isinstance(entry, dict) or not entry.get("slo_id"):
                continue
            slo_id = str(entry["slo_id"])
            due = [
                one for one in entry.get("severities") or []
                if isinstance(one, dict) and not clear_held_back(
                    self.cadence_stamp(burn_cleared_stamp(slo_id, str(one.get("severity")))),
                    str(one.get("fired_at") or ""), now, records_only=self.records_only_for_tenant,
                    wait=clear_wait(str(one.get("severity"))),
                )
            ]
            if not due:
                continue
            service = str(entry.get("service", ""))
            by_service.setdefault(service, []).append({**entry, "severities": due})
            stamps.setdefault(service, []).extend(
                (self.cadence_key(burn_cleared_stamp(slo_id, str(one.get("severity")))), str(one.get("fired_at") or ""))
                for one in due
            )

        actions: list[AgentAction] = []
        for service, entries in by_service.items():
            slos = worst_cleared_first(entries)
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="burn_rate_alert_cleared",
                # Its line in the activity: the first SLO by name, then the others
                description=burn_cleared_line(slos),
                params={**slos[0], "slos": slos},
                tenant_id=get_tenant_id(),
            )
            actions.append(action)
            for key, fired_at in stamps[service]:
                await self.stamp_decided(action, key, {"fired_at": fired_at, "at": now.isoformat()})
        return actions

    async def _decide_resolve_resends(self) -> list[AgentAction]:
        """A clear's resolve message decided again for whoever missed it (a channel that was down), in an action of
        its own that only ``finishes`` the clear: see ``alert_delivery``. One action per service. Under record-only
        nothing went out, so nothing is owed."""
        if self.records_only_for_tenant:
            return []
        now = datetime.now(timezone.utc)
        kept = recent_clears(self.memory, self.memory.keys_with_prefix(RESOLVE_KEPT_PREFIX), now)
        if not kept:  # the channels are read only for a clear that can still be owed
            return []
        owed = resolves_owed(
            self.memory, kept, [IN_APP, *await self._channels_on()], now, open_key=OPEN_BURN_ALERTS, pages=await self._pages_on(),
        )
        by_service: dict[str, list[tuple[datetime, dict[str, object]]]] = {}
        for cleared_at, entry in owed:
            by_service.setdefault(str(entry.get("service", "")), []).append((cleared_at, dict(entry)))
        actions: list[AgentAction] = []
        for clears in by_service.values():
            slos = worst_cleared_first([entry for _, entry in clears])
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="burn_rate_alert_cleared",
                description=burn_cleared_line(slos),
                params={**slos[0], "slos": slos},
                tenant_id=get_tenant_id(),
            )
            for cleared_at, entry in clears:
                action.finishes[str(entry["slo_id"])] = cleared_at
            actions.append(action)
        return actions

    async def _decide_target_adjustments(
        self,
        baseline_shifts: object,
    ) -> list[AgentAction]:
        """Handle adaptive target recommendations based on baseline shifts."""
        actions: list[AgentAction] = []
        if not isinstance(baseline_shifts, list):
            return actions

        existing_slos = await storage.list_slos()
        # The budget says whether a latency threshold fits, from its histogram. A p99 shift only
        # says when to look: p99 x 1.35 can empty the budget, or leave it untouched.
        latency_ids = {(s.service_name, s.operation_name or "") for s in existing_slos if s.slo_type == SloType.LATENCY}
        windows = await self._baseline_windows(
            OperationKey(shift["service"], shift["operation"] or None)
            for shift in baseline_shifts
            if shift.get("metric") != "error_rate" and (shift["service"], shift["operation"]) in latency_ids
        )
        slo_lookup: dict[tuple[str, str, str], SloDefinition] = {}
        for s in existing_slos:
            slo_lookup[
                (s.service_name, s.operation_name or "", s.slo_type.value)
            ] = s

        # One recommendation per (SLO, metric, direction) per baseline window:
        # the comparison is 7 days against the 7 before, so the same shift is
        # seen on every run for days and would otherwise be re-sent each cycle.
        repeat = timedelta(hours=self._param("recommendation_repeat_hours", 7 * 24))
        now = datetime.now(timezone.utc)

        for shift in baseline_shifts:
            slo_type = (
                "availability"
                if shift["metric"] == "error_rate"
                else "latency"
            )
            existing = slo_lookup.get(
                (shift["service"], shift["operation"], slo_type)
            )
            if not existing:
                continue

            stamp = f"recommended_{existing.id}_{shift['metric']}_{shift['direction']}"
            dedup_key = self.cadence_key(stamp)
            last_made = self.cadence_stamp(stamp)
            if last_made:
                try:
                    if now - datetime.fromisoformat(str(last_made)) < repeat:
                        continue
                except (ValueError, TypeError):
                    pass

            # The target the new baseline supports: what 3x the error rate leaves,
            # rounded down onto the agent's steps, or 1.35x the p99.
            suggested = _target_for_baseline(slo_type, float(shift["current_avg"]))
            left: float | None = None
            if slo_type == "latency":
                window = (windows or {}).get(OperationKey(shift["service"], shift["operation"] or None))
                floor = threshold_floor(window, existing.objective)
                if floor is None or existing.unmeasurable_reason:
                    continue  # nothing to judge a threshold by
                suggested = max(suggested, latency_target_ms(floor))
                left = budget_left_at(existing.objective, observed_share(SloType.LATENCY, existing.target, window))
            stricter = (
                suggested > existing.target if slo_type == "availability" else suggested < existing.target
            )
            if shift["direction"] == "tighten":
                if not stricter:
                    continue  # the target is already at least this strict
                new_target = suggested
                params: dict[str, object] = {
                    "slo_id": existing.id,
                    "service": shift["service"],
                    "operation": shift["operation"],
                    "slo_type": slo_type,
                    "old_target": existing.target,
                    # A latency target's other half: the SLO page reads a suggestion as open while both hold.
                    "old_objective": existing.objective,
                    "old_target_statement": _short_statement(existing, existing.target),
                    "new_target_statement": _short_statement(existing, new_target),
                    "new_target": new_target,
                    "direction": "tighten",
                    "metric": shift["metric"],
                    "previous_avg": shift["previous_avg"],
                    "current_avg": shift["current_avg"],
                    # The figures the notice reads: the means unrounded.
                    "previous_mean": shift.get("previous_mean"),
                    "current_mean": shift.get("current_mean"),
                    "change_pct": shift["change_pct"],
                    "reasoning": shift["reasoning"],
                }
                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="recommend_target_adjustment",
                    description=suggestion_line(params, tighter=True),
                    params=params,
                    tenant_id=get_tenant_id(),
                )
                actions.append(action)
            else:
                past_cap = None
                if slo_type == "latency":
                    key = OperationKey(shift["service"], shift["operation"] or None)
                    history = self._histories_by_tenant.get(get_tenant_id(), {}).get(key, [])
                    past_cap = _past_the_cap(existing, (windows or {}).get(key), history, now)
                    if past_cap is None and (cap := raise_cap(history)) is not None:
                        # Held to twice the normal p99, as a proposal is. The floor is within that here
                        # (_past_the_cap), so what's suggested still leaves at least half the budget.
                        suggested = min(suggested, latency_target_ms(cap))
                        stricter = suggested < existing.target
                fits = (
                    _availability_fits(existing.target, float(shift["current_avg"]))
                    if slo_type == "availability"
                    else stricter or suggested == existing.target
                )
                if fits:
                    continue  # worse, but the target still fits the new baseline
                if left is not None and left >= ROOMY_BUDGET_LEFT:
                    continue  # the budget says it fits, whatever the p99 did
                params = {
                    "slo_id": existing.id,
                    "service": shift["service"],
                    "operation": shift["operation"],
                    "slo_type": slo_type,
                    "current_target": existing.target,
                    "current_objective": existing.objective,
                    "current_target_statement": _short_statement(existing, existing.target),
                    "suggested_target_statement": None if past_cap else _short_statement(existing, suggested),
                    "suggested_target": None if past_cap else suggested,
                    # Past the cap, why no target is suggested: the warning's body.
                    "past_cap": past_cap,
                    "metric": shift["metric"],
                    "previous_avg": shift["previous_avg"],
                    "current_avg": shift["current_avg"],
                    # The figures the notice reads: the means unrounded.
                    "previous_mean": shift.get("previous_mean"),
                    "current_mean": shift.get("current_mean"),
                    "change_pct": shift["change_pct"],
                    "reasoning": shift["reasoning"],
                }
                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="slo_risk_warning",
                    description=suggestion_line(params, tighter=False),
                    params=params,
                    tenant_id=get_tenant_id(),
                )
                actions.append(action)
            await self.stamp_decided(action, dedup_key, now.isoformat())
        return actions

    def _decide_incident_correlations(
        self,
        incident_correlations: object,
    ) -> list[AgentAction]:
        """Create actions for incident-budget impact correlations."""
        actions: list[AgentAction] = []
        if not isinstance(incident_correlations, list):
            return actions

        for corr in incident_correlations:
            # The span its budget covers, when it's less than the SLO's window
            span = corr.get("budget_span")
            action = AgentAction(
                id=str(ULID()),
                agent_id=self.id,
                action_type="incident_budget_impact",
                description=(
                    f"Incident '{corr.get('incident_title', '')}' "
                    f"({corr.get('incident_severity', '')}) is impacting "
                    f"SLO {corr.get('slo_name', '')} on {corr.get('service', '')}. "
                    f"Burn rate: {corr.get('burn_rate_during_incident', 0):.1f}x, "
                    f"Budget remaining: "
                    f"{float(corr.get('budget_remaining', 0)) * 100:.1f}%"
                    f"{measured_over(span if isinstance(span, str) else None)}."
                ),
                params={
                    "incident_id": corr.get("incident_id", ""),
                    "incident_title": corr.get("incident_title", ""),
                    "incident_severity": corr.get("incident_severity", ""),
                    "slo_id": corr.get("slo_id", ""),
                    "slo_name": corr.get("slo_name", ""),
                    "service": corr.get("service", ""),
                    "operation": corr.get("operation", ""),
                    "burn_rate_during_incident": corr.get(
                        "burn_rate_during_incident", 0
                    ),
                    "budget_remaining": corr.get("budget_remaining", 0),
                    **({"budget_span": span} if span else {}),
                    "estimated_budget_consumed_pct": corr.get(
                        "estimated_budget_consumed_pct", 0
                    ),
                },
                tenant_id=get_tenant_id(),
            )
            actions.append(action)
        return actions

    def _report_state(self, budgets: list[object]) -> dict[str, object]:
        """What the compliance report is about: the SLOs, which are breached (budget
        gone, past warming up), and the Error Budget agent's last zone change."""
        entries = [b for b in budgets if isinstance(b, dict)]
        zone_events = self.memory.get("event_budget_zones", [])
        last_zone_change = (
            str(zone_events[-1].get("timestamp", ""))
            if isinstance(zone_events, list) and zone_events and isinstance(zone_events[-1], dict)
            else ""
        )
        return {
            "slos": sorted(str(b.get("slo_id", "")) for b in entries),
            "breached": sorted(
                str(b.get("slo_id", "")) for b in entries
                if float(b.get("budget_remaining", 1.0) or 0.0) <= 0 and not b.get("warming_up")
            ),
            "zone_change": last_zone_change,
        }

    async def _decide_compliance_report(
        self,
        budgets: list[object],
    ) -> list[AgentAction]:
        """The SLO compliance report: at most once an hour, or at once when the
        SLOs, a breach or a budget zone changed (agents/report_cadence.py)."""
        actions: list[AgentAction] = []
        if not budgets:
            return actions
        state = self._report_state(budgets)
        if report_due(self.memory, state, timedelta(hours=self._param("report_interval_hours", 1))):
            await mark_reported(self.memory, state)
            report = await generate_compliance_report(self.memory, budgets)
            if report:
                action = AgentAction(
                    id=str(ULID()),
                    agent_id=self.id,
                    action_type="generate_slo_report",
                    description=(
                        f"SLO Compliance Report: "
                        f"{report['slos_meeting_target']}/{report['total_slos']} SLOs meeting target"
                        + (f" ({report['compliance_pct']}%)" if report["compliance_pct"] is not None else "")
                    ),
                    params={"report": report},
                    tenant_id=get_tenant_id(),
                )
                actions.append(action)
        return actions

    # ------------------------------------------------------------------
    # act: through the action gate (policy, approval, run, audit)
    # ------------------------------------------------------------------

    async def act(self, action: AgentAction) -> AgentAction:
        """Through the one gate (platform/actions.py gate_action): policy, a person where it asks, the run, its row.
        A request is stamped due before it's made: a request without its row is still a request."""
        return await gate_action(self, action, before_ask=self._stamp_due)

    async def execute(self, action: AgentAction) -> AgentAction:
        """Carry out an action that policy or a person approved."""
        try:
            if action.action_type == "burn_rate_alert_cleared":
                # Before the removed-SLO check: clearing a removed SLO's alerts is what it's for
                return await execute_burn_rate_alert_cleared(self.id, self.memory, action)
            refused = await refuse_if_slo_removed(self.id, action)
            if refused is not None:
                return refused
            if action.action_type == "propose_slo":
                action = await execute_slo_proposal(self.id, self.memory, action)
                if action.status == "executed":
                    await self._publish_done(AgentEvent(
                        event_type=EventType.SLO_PROPOSED,
                        source_agent=self.id,
                        data={
                            "service": action.params.get("service", ""),
                            "operation": action.params.get("operation", ""),
                            "slo_type": action.params.get("slo_type", ""),
                            "target": action.params.get("target", 0),
                        },
                    ))
                return action
            elif action.action_type == "burn_rate_alert":
                return await execute_burn_rate_alert(self.id, self.memory, action)
            elif action.action_type == "recommend_target_adjustment":
                return await execute_target_recommendation(self.id, self.memory, action)
            elif action.action_type == "slo_risk_warning":
                return await execute_risk_warning(self.id, self.memory, action)
            elif action.action_type == "skip_slo_proposal":
                return await execute_skipped_proposal(self.id, action)
            elif action.action_type == "incident_budget_impact":
                return await execute_incident_budget_impact(self.id, self.memory, action)
            elif action.action_type == "generate_slo_report":
                return await execute_slo_report(self.id, self.memory, action)
            elif action.action_type == "recheck_slo_proposals":
                return await execute_proposal_rechecks(self.id, self.memory, action)
            elif has_action_handler(action.action_type):
                return await super().execute(action)
            else:
                action.status = "executed"
                action.executed_at = datetime.now(timezone.utc)
                action.result = f"Action {action.action_type} auto-approved and executed"
                await audit_logger.log_action(
                    agent_id=self.id,
                    action_type=action.action_type,
                    description=action.description,
                    input_data=action.params,
                    status="executed",
                )
                return action
        except Exception as e:
            logger.exception("Handler execution failed for action %s: %s", action.id, e)
            action.status = "failed"
            action.executed_at = datetime.now(timezone.utc)
            action.result = ACTION_FAILED_MESSAGE
            await audit_logger.log_action(
                agent_id=self.id,
                action_type=action.action_type,
                description=action.description,
                input_data=action.params,
                output_data={"result": action.result},
                status="failed",
            )
            return action

    # ------------------------------------------------------------------
    # learn + handle_message
    # ------------------------------------------------------------------

    async def learn(self, actions: list[AgentAction]) -> None:
        """Record actions and track outcomes for future learning."""
        for action in actions:
            await self.memory.append_to_list("actions", {
                "action_id": action.id,
                "action_type": action.action_type,
                "params": action.params,
                "status": action.status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            # Track proposal outcomes for learning. Running propose_slo only saves the proposal for a
            # person to decide on (handlers.execute_slo_proposal): it's proposed, not accepted.
            if action.action_type == "propose_slo" and action.status == "executed":
                track_proposal_outcome(
                    self.memory,
                    proposal={
                        "type": action.params.get("slo_type", ""),
                        "tier": action.params.get("tier", "standard"),
                        "service": action.params.get("service", ""),
                        "operation": action.params.get("operation", ""),
                        "target": action.params.get("target", 0),
                        "headroom_pct": action.params.get("headroom_pct", 0),
                    },
                    outcome=PROPOSED,
                )
            elif action.action_type == "propose_slo" and action.status == "denied":
                track_proposal_outcome(
                    self.memory,
                    proposal={
                        "type": action.params.get("slo_type", ""),
                        "tier": action.params.get("tier", "standard"),
                        "service": action.params.get("service", ""),
                        "operation": action.params.get("operation", ""),
                        "target": action.params.get("target", 0),
                        "headroom_pct": action.params.get("headroom_pct", 0),
                    },
                    outcome="rejected",
                )

            # Track SLO breaches for learning
            # A budget under 24 h of history isn't a breach to learn from
            if action.action_type == "burn_rate_alert":
                for entry in action.params.get("slos") or [action.params]:
                    if entry.get("warming_up") or float(entry.get("budget_remaining", 1.0)) > 0:
                        continue
                    track_slo_breach(
                        self.memory,
                        slo_id=str(entry.get("slo_id", "")),
                        breach_details={
                            "service": entry.get("service", ""),
                            "operation": entry.get("operation", ""),
                            "burn_rate": burn_or_none(entry.get("burn_rate")),
                            "budget_remaining": float(entry.get("budget_remaining", 1.0)),
                            "slo_created_at": entry.get("slo_created_at", ""),
                        },
                    )

        # Persist learning data
        await self.memory.save()

    async def _on_budget_zone_changed(self, event: AgentEvent) -> None:
        """Handle BUDGET_ZONE_CHANGED events from Error Budget Agent."""
        await self.memory.append_to_list("event_budget_zones", {
            "source": event.source_agent,
            "data": event.data,
            "timestamp": event.timestamp.isoformat(),
        }, max_items=50)

    async def handle_message(self, message: AgentMessage) -> dict[str, object]:
        """Handle queries from other agents (e.g. asking for the current budget)."""
        if message.query == "budget_status":
            service = str(message.params.get("service", ""))
            slo_id = str(message.params.get("slo_id", ""))

            if slo_id:
                budget = await storage.get_slo_budget(slo_id)
                if budget:
                    slo = await storage.get_slo(slo_id)
                    # Beside its budget left, the span that covers when it's less than the window (left out over the
                    # whole): with no data, no figure to cover
                    span = coverage_span(budget.covered_from, slo.window_days, budget.computed_at) if slo and budget.has_data else None
                    return {"status": "ok", "budget": {**budget.model_dump(), **measured_over_field(span)}}

            if service:
                slos = await storage.list_slos(service_name=service)
                budgets: list[dict[str, object]] = []
                for slo in slos:
                    b = await storage.get_slo_budget(slo.id)
                    if b:
                        budgets.append({
                            "slo_id": slo.id,
                            "slo_name": slo.name,
                            "slo_type": slo.slo_type.value,
                            "target": slo.target,
                            "budget_remaining": b.budget_remaining,
                            # How much of its window that budget covers, when it's less (left out over the whole):
                            # with no data, no figure to cover
                            **measured_over_field(
                                coverage_span(b.covered_from, slo.window_days, b.computed_at) if b.has_data else None,
                            ),
                            "burn_rate": b.burn_rate,
                            "budget_minutes_remaining": b.budget_minutes_remaining,
                            "has_data": b.has_data,
                            "unmeasurable_reason": slo.unmeasurable_reason,
                            "statement": slo.statement,
                            "window_days": slo.window_days,
                            "exhaustion_hours": b.exhaustion_hours,
                            "firing_alert": b.firing_alert,
                            "low_traffic": b.low_traffic,
                            "warming_up": b.warming_up,
                            "served_none_last_hour": b.served_none_last_hour,
                        })
                return {"status": "ok", "service": service, "budgets": budgets}

        return {"status": "not_found", "error": f"Unknown query: {message.query}"}
