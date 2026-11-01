"""SLO management endpoints."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from ulid import ULID

from agenttel_server.agents.memory import memory_for
from agenttel_server.agents.slo.budget import (
    compute_composite_budget,
    compute_status_history,
    forecast_target_impact,
)
from agenttel_server.agents.slo.formatting import format_slo_target
from agenttel_server.agents.slo.handlers import forget_removed_slos
from agenttel_server.api.schemas import (
    SloBudgetEnvelope,
    SloBudgetHistoryEnvelope,
    SloDetailEnvelope,
    SloListResponse,
    SloProposalEnvelope,
    SloProposalListResponse,
    SloRemovedEnvelope,
    SloSeriesEnvelope,
)
from agenttel_server.api.time_range import requested_range
from agenttel_server.auth.dependencies import require_operator
from agenttel_server.auth.models import UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams
from agenttel_server.models.slo import (
    CompositeSloDef,
    CorrectionWindow,
    CorrectionWindowCreate,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloTargetUpdate,
    SloType,
)
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.charts import budget_history, chart_series, chart_step
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.proposals import headroom_pct, met_pct, proposal_risk
from agenttel_server.platform.slo.reads import (
    baseline_histories,
    burn_series,
    covered_from,
    sli_points,
    slo_window,
)
from agenttel_server.platform.storage.repositories.slos import SORT_BY_STATUS
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.series import HOUR
from agenttel_server.platform.time_range import TimeRange, TimeRangeError, parse_time_range
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


# Below this a p99 over the target can overflow; no real latency target is this small.
MIN_LATENCY_TARGET_MS = 0.001


def _finite(value: float) -> float | None:
    """A saved number as JSON and agent memory can hold it: non-finite values are null."""
    return value if math.isfinite(value) else None


def _no_data_budget(slo: SloDefinition) -> SloBudget:
    """A "No data" budget: not measured yet, never a made-up full budget."""
    return SloBudget(slo_id=slo.id, budget_remaining=1.0, burn_rate=None, has_data=False)


async def _measure_and_save(slo: SloDefinition) -> SloBudget:
    """Measure one SLO's budget from the telemetry store and save it; returns what's saved
    now. The change that asked for it is saved by now, so a store that can't answer doesn't
    fail the request.

    Then the last saved budget stays, as it does for an agent run, rather than "No data" over a
    real figure, and it says it's stale; the SLO agent's next run measures it. An SLO with
    none saved starts as "No data".
    """
    try:
        status = (await measure_slos(get_tenant_id(), [slo])).get(slo.id)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        logger.warning("Telemetry store can't answer: budget for SLO %s not measured", slo.id)
        status = None
    if status is None:
        saved = await storage.get_slo_budget(slo.id)
        if saved is not None:
            await storage.mark_slo_budgets_stale([slo.id], datetime.now(timezone.utc))
            return saved
    budget = status.budget if status is not None else _no_data_budget(slo)
    await storage.save_slo_budget(budget)
    return budget


async def _first_budget(slo: SloDefinition) -> None:
    """The first budget of an SLO just created (POST, or an accept). The SLO is committed
    by now, so nothing here fails the request: if measuring fails for any reason the
    budget is saved as "No data", and if saving fails too it is only logged. The SLO
    agent's next run measures it either way."""
    try:
        status = (await measure_slos(get_tenant_id(), [slo])).get(slo.id)
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        logger.warning("Telemetry store can't answer: budget for SLO %s not measured", slo.id)
        status = None
    except Exception:
        logger.warning("Budget for new SLO %s not measured; the SLO agent's next run will", slo.id, exc_info=True)
        status = None
    budget = status.budget if status is not None else _no_data_budget(slo)
    try:
        await storage.save_slo_budget(budget)
    except Exception:
        logger.warning("Budget for new SLO %s not saved; the SLO agent's next run will", slo.id, exc_info=True)


# "Not now" snoozes a proposal for a week by default (POST .../snooze, or the
# older POST .../reject with this reason); "Never" (POST .../dismiss, or reject
# with any other reason) is final: the agent never proposes that SLO again.
MAX_WINDOW_DAYS = 3650
SNOOZE_REASON = "snoozed_7d"
SNOOZE_DAYS = 7
SNOOZE_FOR = timedelta(days=SNOOZE_DAYS)

# GET /api/slos/proposals?status=...; "all" (or none) lists every status.
PROPOSAL_STATUSES = ("pending", "approved", "rejected", "snoozed", "expired")
# POST .../restore brings these back to pending; a dismissed proposal is "rejected".
RESTORABLE_STATUSES = ("snoozed", "rejected")
# A rejection with a reason is noted at the end of the reasoning; a restore takes it off
# and keeps it in its own audit entry (input_data.rejection_note).
REJECTION_NOTE = "\n\n[REJECTED] "


class RejectProposalBody(BaseModel):
    """Optional reason for rejecting a proposal."""

    reason: str = Field("", description="Reason for rejection")


class SnoozeProposalBody(BaseModel):
    """How long "Not now" holds a proposal back."""

    days: int = Field(SNOOZE_DAYS, ge=1, le=90, description="Days until the proposal comes back")


# A person's target for a proposal: PATCH .../{id} and POST .../accept validate it alike
# (the type's range is checked against the proposal: _check_target).
ProposalTarget = Annotated[float, Field(
    description="New proposed target, in the proposal's unit: a fraction between 0 and 1 for "
    "availability (0.999), a positive number of milliseconds for latency (250)",
)]


def _check_target(slo_type: SloType, target: float) -> None:
    """422 unless ``target`` is a finite number in range for ``slo_type``: a fraction
    strictly between 0 and 1 for availability, at least MIN_LATENCY_TARGET_MS for latency.
    The one range POST, PATCH and a proposal's accept all use."""
    if not math.isfinite(target):
        raise HTTPException(status_code=422, detail="The target must be a finite number")
    if slo_type == SloType.AVAILABILITY and not 0 < target < 1:
        raise HTTPException(
            status_code=422,
            detail="An availability target is a fraction between 0 and 1, such as 0.999",
        )
    if slo_type == SloType.LATENCY and target < MIN_LATENCY_TARGET_MS:
        raise HTTPException(
            status_code=422,
            detail=f"A latency target is a number of milliseconds of at least {MIN_LATENCY_TARGET_MS}, such as 250",
        )


class UpdateProposalBody(BaseModel):
    """Fields that can be tweaked on a pending proposal."""

    proposed_target: ProposalTarget


class AcceptProposalBody(BaseModel):
    """Optional: the target to accept the proposal at, set in the same request."""

    # A misspelt field is a 422, not an accept at the agent's target.
    model_config = ConfigDict(extra="forbid")

    target: ProposalTarget | None = None


router = APIRouter()


@router.get(
    "",
    response_model=SloListResponse,
    summary="List SLO definitions",
    description="Return a paginated list of SLO definitions. "
    "Supports filtering by service name, SLO type, and free-text search.",
)
async def list_slos(
    response: Response,
    service_name: str | None = None,
    slo_type: str | None = None,
    search: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    """List SLOs with current burn-rate / budget data joined in a single query.

    Filters (server-side): service_name, slo_type, search (name OR service_name).
    Sort: any of `name`, `service_name`, `slo_type`, `target`, `created_at`,
    `burn_rate`, `budget_remaining`, `budget_minutes_remaining`. The default is status
    (`breached`, `at_risk`, `stale`, `healthy`, `warming_up`, `no_data`), then `burn_rate` desc
    and `created_at` desc, so degraded SLOs surface on page 1 even with no burn rate.
    Pagination: `limit` (default 50, max 200) + `offset`.

    Returns the standard envelope and also sets the `X-Total-Count` response
    header to the filtered total, so clients can show 'Showing X of Y' without
    re-reading `meta.total`.
    """
    # By default the worst status first, the hottest within it, so they surface on page 1.
    sort_by = pagination.sort_by or SORT_BY_STATUS
    sort_order = pagination.sort_order or "desc"

    total = await storage.count_slos(
        service_name=service_name, slo_type=slo_type, search=search,
    )
    summary = await storage.count_slos_by_burn_status(
        service_name=service_name, slo_type=slo_type, search=search,
    )
    rows = await storage.list_slos_with_budgets(
        service_name=service_name,
        slo_type=slo_type,
        search=search,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=sort_by,
        sort_order=sort_order,
    )

    response.headers["X-Total-Count"] = str(total)

    # `summary` carries aggregate counts across the FILTERED set (not just the
    # current page) so the dashboard stat cards can show global burning/healthy
    # numbers without falling back to per-page counting.
    body = PaginatedResponse(
        data=rows,
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()
    body["summary"] = summary
    return body


# The windows an SLO can have (POST and PATCH /api/slos, composites).
VALID_WINDOW_DAYS = (7, 28, 30, 90)


def _check_window(window_days: int) -> None:
    if window_days not in VALID_WINDOW_DAYS:
        raise HTTPException(status_code=422, detail="window_days must be one of: 7, 28, 30, 90")


# Stripped first: a name of spaces is empty. An operation's name can be blank (the whole
# service); the lengths are well over any real name, and well under what a store can be
# asked for: a read with a 150,000-character name fails.
MAX_NAME_LENGTH = 512
_SloName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_LENGTH)]
_OperationName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=MAX_NAME_LENGTH)]


class CreateSloRequest(BaseModel):
    """Request body for POST /api/slos.

    `id` is intentionally absent — the server always assigns a ULID so all
    SLO ids share one format with the agent-accept path. See issue #61.
    Other fields mirror SloDefinition; created_at/updated_at/created_by are
    server-managed. The target and window are checked in the route (else 422).
    """
    name: _SloName
    service_name: _SloName
    operation_name: _OperationName | None = None
    slo_type: SloType
    target: float
    window_days: int = Field(30, ge=1, le=MAX_WINDOW_DAYS)


@router.post(
    "",
    response_model=SloDetailEnvelope,
    summary="Create an SLO",
    description="Create a new SLO definition for a service or operation and measure its budget. "
    "`target` is a fraction strictly between 0 and 1 for availability, at least 0.001 ms for "
    "latency; `window_days` is 7, 28, 30 or 90; `name` and `service_name` are stripped and can't "
    "be empty (else 422); `operation_name` is stripped, and blank means the whole service; "
    "each is at most 512 characters (else 422). "
    "The server assigns a ULID; any client-supplied `id` is ignored so all "
    "SLO ids share one format (#61). `created_by` is set to the authenticated "
    "user (#62), not whatever the client sent. If measuring fails the budget starts as "
    "\"No data\" and the SLO agent's next run measures it. Operator or admin.",
)
async def create_slo(
    body: CreateSloRequest,
    user: UserResponse = Depends(require_operator),
) -> dict:
    _check_target(body.slo_type, body.target)
    _check_window(body.window_days)
    slo = SloDefinition(
        id=str(ULID()),
        name=body.name,
        service_name=body.service_name,
        operation_name=body.operation_name or None,
        slo_type=body.slo_type,
        target=body.target,
        window_days=body.window_days,
        created_by=user.username,
    )
    await storage.save_slo(slo)
    await _first_budget(slo)
    return {"data": slo.model_dump(), "error": None}


@router.get(
    "/{slo_id}/budget",
    response_model=SloBudgetEnvelope,
    summary="Get SLO error budget",
    description="Return the SLO definition together with its current error budget state, "
    "including remaining budget and burn rate. A latency SLO keeps its budget and `p99_ms` through "
    "a quiet hour, from the most recent hour with requests in the last 72 (`p99_at` says when), "
    "with `burn_rate` null; such a p99 sets no zone and no freeze. For an availability SLO "
    "`budget.burn_windows` has the four rows of the multiwindow burn table, measured with "
    "`firing_alert`, so a row's `firing` always agrees with it; a window without requests has a "
    "null burn rate and can't fire, nor can a row with too few failed requests (`enough_traffic` "
    "false, under 5 in the long window or 2 in the short) or whose long window isn't fully held by "
    "the store and the SLO's own traffic (`covered` false). The fastest row alone can fire with "
    "`covered` false, on a real outage: 15 minutes held, 100 requests, its share of the budget "
    "already spent. Rates and `firing` have correction windows removed. Null for a latency SLO. "
    "`budget` is null until measured, with no requests in the window, or for a latency SLO with "
    "none in the last 72 hours (\"No data\"). A read touches no telemetry: these are the figures "
    "saved by the last measurement, as of `computed_at`; `stale_since` is set while the last "
    "measurement failed, and a healthy or warming_up status then reads `stale`. `service_frozen` "
    "says the service has an active deployment freeze. A removed SLO answers 404 with `removed_at`, "
    "`removed_by`, `name` and `statement` beside `detail`, so an old link can say so; an unknown id "
    "is a plain 404.",
)
async def get_budget(slo_id: str) -> dict | JSONResponse:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        removed = await storage.get_removed_slo(slo_id)
        if removed is not None:
            return JSONResponse(status_code=404, content={
                "detail": f"SLO {removed.name} was removed",
                "removed_at": removed.removed_at.isoformat(),
                "removed_by": removed.removed_by,
                "name": removed.name,
                "statement": _statement(removed),
            })
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    budget = await storage.get_slo_budget(slo_id)
    return {
        "data": {
            "slo": slo.model_dump(),
            # None until measured, or while the window has no requests ("No data")
            "budget": budget.model_dump() if budget and budget.has_data else None,
            "service_frozen": await storage.get_active_deploy_freeze(slo.service_name) is not None,
        },
        "error": None,
    }


def _statement(slo: SloDefinition) -> str:
    """What the SLO promised, in words: "99.9% availability" or "p99 under 300 ms"."""
    if not math.isfinite(slo.target):
        return "a target that can't be read"
    if slo.slo_type == SloType.AVAILABILITY:
        return f"{slo.target * 100:.10g}% availability"
    return f"p99 under {format_slo_target(slo.slo_type.value, slo.target)}"


@router.delete(
    "/{slo_id}",
    response_model=SloRemovedEnvelope,
    summary="Remove an SLO",
    description="Stop measuring an SLO and take it out of every list. Its row, budget and history "
    "stay, and the audit log and past Reports keep reading it. In one transaction with the removal, "
    "and audited: pending approvals on it and pending or snoozed proposals for the same service, "
    "operation and type close with status `expired` and `closed_reason` \"SLO removed\", as does a "
    "pending freeze request on its service (the agent asks again if its other SLOs still hold the "
    "budget low). Firing alerts on it close. An active freeze on the service stays until a person "
    "lifts it. The SLO agent doesn't propose it again; a renamed route is a new operation, and "
    "POST /api/slos adds one back as a new row. 404 for an unknown id, another tenant's, or one "
    "already removed. Operator or admin.",
)
async def remove_slo(slo_id: str, user: UserResponse = Depends(require_operator)) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    memory = await memory_for("slo-agent")
    firing = memory.get("active_alerts", []) or []
    audit = audit_logger.entry(
        agent_id="user",
        action_type="slo_removed",
        description=f"Removed SLO {slo.name}",
        input_data={
            "slo_id": slo.id, "name": slo.name, "service": slo.service_name, "operation": slo.operation_name,
            "slo_type": slo.slo_type.value, "target": _finite(slo.target), "window_days": slo.window_days,
        },
        output_data={"closed_alerts": [
            {"severity": alert.get("severity"), "fired_at": alert.get("fired_at")}
            for alert in firing if isinstance(alert, dict) and alert.get("slo_id") == slo.id
        ]},
        status="executed",
        person=user.username,
        service=slo.service_name,
        operation=slo.operation_name,
    )
    removal = await storage.remove_slo(slo_id, user.username, audit)
    if removal is None:  # another request removed it first
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    try:
        await forget_removed_slos(memory, {slo_id})
    except Exception:  # the removal is committed: the SLO agent's next run does this
        logger.warning("Alerts on removed SLO %s not closed yet", slo_id, exc_info=True)
    await _announce_expired(removal.slo, removal.expired_approvals)
    return {
        "data": {
            "id": removal.slo.id,
            "removed_at": removal.slo.removed_at,
            "removed_by": removal.slo.removed_by,
        },
        "error": None,
    }


async def _announce_expired(slo: RemovedSlo, approvals: list[ApprovalRequest]) -> None:
    """Open approval screens drop the cards that just closed. They're closed either way."""
    for approval in approvals:
        try:
            await event_bus.publish(
                "approval_resolved",
                {
                    "approval_id": approval.id, "status": approval.status.value, "decided_by": slo.removed_by,
                    "action_type": approval.action_type, "execution_status": None,
                    "closed_reason": approval.closed_reason,
                },
                agent_id=approval.agent_id,
            )
        except Exception:
            logger.warning("Failed to announce approval %s closed", approval.id, exc_info=True)


@router.post(
    "/proposals/{proposal_id}/accept",
    response_model=SloDetailEnvelope,
    summary="Accept an SLO proposal",
    description="Convert a pending SLO proposal into an active SLO definition and measure its "
    "budget. An optional body `{\"target\": number}` (a fraction between 0 and 1 for "
    "availability, at least 0.001 ms for latency; else 422) sets the target first, as "
    "PATCH /api/slos/proposals/{id} does; the target accepted is checked either way. The approval, the target, the SLO and the audit "
    "entry are saved in one transaction, or not at all; of two accepts at once, one wins and "
    "the other is a 400. The budget is measured after: if that fails it starts as \"No "
    "data\" and the SLO agent's next run measures it. Operator or admin.",
)
async def accept_proposal(
    proposal_id: str,
    body: AcceptProposalBody | None = None,
    user: UserResponse = Depends(require_operator),
) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    target = body.target if body else None
    if target is not None:
        _check_target(proposal.slo_type, target)
    if proposal.status != "pending":
        raise HTTPException(status_code=400, detail=f"Proposal is {proposal.status}")

    if target is not None and target != proposal.proposed_target:
        # Only in memory: _accept saves it with the approval, so a failed accept
        # leaves the proposal as it was.
        await _set_target(proposal, target)
    slo = await _accept(proposal, user.username)
    if slo is None:  # someone decided it since it was read: say what they decided
        decided = await storage.get_slo_proposal(proposal_id)
        if decided is None:
            raise HTTPException(status_code=404, detail="Proposal not found")
        raise HTTPException(status_code=400, detail=f"Proposal is {decided.status}")
    return {"data": slo.model_dump(), "error": None}


async def _accept(proposal: SloProposal, username: str) -> SloDefinition | None:
    """Accept the proposal as ``username``, all or nothing: in one transaction, save it
    as approved (only if it is still pending) and linked to the SLO it creates, that
    SLO, and the accept's audit entry. Then measure the SLO's first budget.

    None, with nothing saved, when the proposal was no longer pending: another
    request decided it first. A 422, with nothing saved, when its target isn't one POST
    would take: a proposal's target can come from an LLM.
    """
    _check_target(proposal.slo_type, proposal.proposed_target)
    slo = SloDefinition(
        id=str(ULID()),
        name=f"{proposal.service_name}-{proposal.slo_type.value}-{proposal.operation_name}",
        service_name=proposal.service_name,
        operation_name=proposal.operation_name,
        slo_type=SloType(proposal.slo_type),
        target=proposal.proposed_target,
        window_days=30,
        created_at=datetime.now(timezone.utc),
        created_by=proposal.agent_id,
    )
    _decide(proposal, "approved", username)
    proposal.slo_id = slo.id
    audit = audit_logger.entry(
        **_decision_entry(proposal, username, action_type="accept_slo_proposal", slo_id=slo.id),
    )
    if not await storage.accept_slo_proposal(proposal, slo, audit):
        return None
    await _first_budget(slo)
    return slo


@router.post(
    "/proposals/{proposal_id}/reject",
    response_model=dict,
    summary="Reject an SLO proposal",
    description="Reject a pending SLO proposal with an optional reason. Operator or admin.",
)
async def reject_proposal(
    proposal_id: str,
    body: RejectProposalBody | None = None,
    user: UserResponse = Depends(require_operator),
) -> dict:
    proposal = await _proposal_in(proposal_id, ("pending",))

    # "Not now" snoozes: the agent proposes it again after a week. Any other
    # rejection ("Never", or a reason typed by someone) is final for that SLO.
    reason = body.reason if body else ""
    if reason == SNOOZE_REASON:
        await _snooze(proposal, SNOOZE_FOR, user.username)
    else:
        if reason:
            proposal.reasoning = f"{proposal.reasoning}{REJECTION_NOTE}{reason}"
        await _dismiss(proposal, user.username, reason=reason)
    return {
        "data": {
            "status": proposal.status,
            "proposal_id": proposal_id,
            "decided_by": proposal.decided_by,
            "decided_at": proposal.decided_at,
        },
        "error": None,
    }


async def _proposal_in(
    proposal_id: str, statuses: tuple[str, ...], *, wrong_status: int = 400,
) -> SloProposal:
    """The proposal, if it exists and is in one of ``statuses`` (else 404, or
    ``wrong_status``)."""
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status not in statuses:
        raise HTTPException(status_code=wrong_status, detail=f"Proposal is {proposal.status}")
    return proposal


def _decide(proposal: SloProposal, status: str, username: str) -> datetime:
    """Move the proposal to ``status``, recording who did it and when (Decisions → History);
    returns that time."""
    now = datetime.now(timezone.utc)
    proposal.status = status
    proposal.decided_by = username
    proposal.decided_at = now
    return now


async def _snooze(proposal: SloProposal, period: timedelta, username: str) -> None:
    """Hold the proposal back until now + ``period``; the SLO agent then brings
    it back as pending, re-checked against the data since."""
    proposal.snoozed_until = _decide(proposal, "snoozed", username) + period
    await storage.save_slo_proposal(proposal)
    await _audit_proposal_decision(
        proposal, username, action_type="snooze_slo_proposal", days=period.days,
    )


async def _dismiss(proposal: SloProposal, username: str, reason: str = "") -> None:
    """Final: the SLO agent never proposes this SLO (service, operation, type) again."""
    _decide(proposal, "rejected", username)
    proposal.snoozed_until = None
    await storage.save_slo_proposal(proposal)
    await _audit_proposal_decision(
        proposal, username, action_type="dismiss_slo_proposal", reason=reason,
    )


async def _audit_proposal_decision(
    proposal: SloProposal, username: str, *, action_type: str, **details: object,
) -> None:
    """Record a person's decision on an SLO proposal in the audit log."""
    await audit_logger.log_action(**_decision_entry(proposal, username, action_type=action_type, **details))


def _decision_entry(
    proposal: SloProposal, username: str, *, action_type: str, **details: object,
) -> dict:
    """The audit entry of a person's decision on an SLO proposal (as log_action's
    arguments): theirs, about the agent that proposed it. Empty ``details`` are left out."""
    verb = {
        "accept_slo_proposal": "Accepted",
        "snooze_slo_proposal": "Snoozed",
        "dismiss_slo_proposal": "Dismissed",
        "restore_slo_proposal": "Brought back",
    }[action_type]
    return {
        "agent_id": proposal.agent_id,
        "action_type": action_type,
        "description": (
            f"{verb} the proposed {proposal.slo_type.value} SLO for "
            f"{proposal.service_name} {proposal.operation_name}"
        ),
        "input_data": {
            "proposal_id": proposal.id,
            "service": proposal.service_name,
            "operation": proposal.operation_name,
            "slo_type": proposal.slo_type.value,
            "target": proposal.proposed_target,
            **{key: value for key, value in details.items() if value},
        },
        "person": username,
    }


@router.post(
    "/proposals/{proposal_id}/snooze",
    response_model=SloProposalEnvelope,
    summary="Snooze an SLO proposal (\"Not now\")",
    description="Hold a pending (or already snoozed) proposal back for `days` days (1 to 90, "
    "default 7). When the snooze ends the SLO agent brings it back as pending, re-checked "
    "against the data since. Operator or admin.",
)
async def snooze_proposal(
    proposal_id: str,
    body: SnoozeProposalBody | None = None,
    user: UserResponse = Depends(require_operator),
) -> dict:
    proposal = await _proposal_in(proposal_id, ("pending", "snoozed"))
    await _snooze(proposal, timedelta(days=(body or SnoozeProposalBody()).days), user.username)
    return {"data": proposal.model_dump(), "error": None}


@router.post(
    "/proposals/{proposal_id}/dismiss",
    response_model=SloProposalEnvelope,
    summary="Dismiss an SLO proposal (\"Don't propose this again\")",
    description="Turn down a pending or snoozed proposal for good: its status becomes "
    "\"rejected\" and the SLO agent never proposes that SLO (service, operation, type) again. "
    "Operator or admin.",
)
async def dismiss_proposal(proposal_id: str, user: UserResponse = Depends(require_operator)) -> dict:
    proposal = await _proposal_in(proposal_id, ("pending", "snoozed"))
    await _dismiss(proposal, user.username)
    return {"data": proposal.model_dump(), "error": None}


@router.post(
    "/proposals/{proposal_id}/restore",
    response_model=SloProposalEnvelope,
    summary="Bring back an SLO proposal",
    description="Bring a snoozed or dismissed (rejected) proposal back to pending: any snooze "
    "ends, and the SLO agent re-checks it against the latest data on its next run, as when a "
    "snooze ends. Operator or admin. 409 when it is already pending or was accepted.",
)
async def restore_proposal(proposal_id: str, user: UserResponse = Depends(require_operator)) -> dict:
    proposal = await _proposal_in(proposal_id, RESTORABLE_STATUSES, wrong_status=409)
    previous_status = proposal.status
    _decide(proposal, "pending", user.username)
    proposal.snoozed_until = None
    # The reason someone typed when rejecting it moves to this entry: proposals
    # rejected before rejections were audited have no other copy.
    proposal.reasoning, _, rejection_note = proposal.reasoning.partition(REJECTION_NOTE)
    await storage.save_slo_proposal(proposal)
    await _audit_proposal_decision(
        proposal, user.username, action_type="restore_slo_proposal",
        previous_status=previous_status, rejection_note=rejection_note,
    )
    return {"data": proposal.model_dump(), "error": None}


@router.patch(
    "/proposals/{proposal_id}",
    response_model=dict,
    summary="Update an SLO proposal",
    description="Modify the proposed target of a pending SLO proposal before accepting: a "
    "fraction between 0 and 1 for availability, at least 0.001 ms for latency (else 422). "
    "Operator or admin.",
    dependencies=[Depends(require_operator)],
)
async def update_proposal(proposal_id: str, body: UpdateProposalBody) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    _check_target(proposal.slo_type, body.proposed_target)
    if proposal.status != "pending":
        raise HTTPException(
            status_code=400, detail=f"Cannot edit {proposal.status} proposal"
        )

    await _set_target(proposal, body.proposed_target)
    await storage.save_slo_proposal(proposal)
    return {"data": proposal.model_dump(), "error": None}


async def _set_target(proposal: SloProposal, target: float) -> None:
    """A person's target on a pending proposal (PATCH, or accept with a target), not
    saved: the headroom and backtest follow it, and the agent's re-checks keep it."""
    proposal.proposed_target = target
    proposal.target_edited = True
    if proposal.observed_baseline > 0:
        proposal.headroom_pct = headroom_pct(proposal.slo_type, proposal.observed_baseline, target)
    await _reassess(proposal)


async def _reassess(proposal: SloProposal) -> None:
    """The backtest and risk for the proposal's (new) target, from the same hourly
    readings the SLO agent uses. Without the telemetry store there's no backtest:
    met_pct is None and the risk says so (risky), rather than the old target's."""
    key = OperationKey(proposal.service_name, proposal.operation_name or None)
    try:
        history = (await baseline_histories(get_tenant_id(), [key], datetime.now(timezone.utc))).get(key, [])
    except TelemetryStoreUnavailableError:
        logger.warning("Telemetry store unavailable: proposal %s not backtested", proposal.id)
        history = []
    proposal.met_pct = met_pct(history, proposal.slo_type, proposal.proposed_target)
    proposal.risk = proposal_risk(
        proposal.slo_type, proposal.proposed_target, proposal.observed_baseline,
        proposal.met_pct, proposal.data_hours,
    )


@router.post(
    "/proposals/accept-all",
    response_model=dict,
    summary="Accept all pending proposals",
    description="Bulk-accept all pending SLO proposals, creating active SLOs "
    "with initial budgets. Skips duplicate (service, operation, type) combinations, and leaves "
    "pending any proposal whose target can't be accepted (`skipped_invalid`). Operator or admin.",
)
async def accept_all_proposals(user: UserResponse = Depends(require_operator)) -> dict:
    proposals = await storage.list_slo_proposals("pending")
    created = 0
    skipped = 0
    invalid = 0
    # The SLO created for each (service, operation, type): a duplicate proposal is
    # approved without one of its own, linked to that SLO.
    seen: dict[str, str] = {}

    # Each proposal is claimed as _accept claims one: one decided meanwhile by another
    # request is left as that request decided it, and counted in neither.
    for proposal in proposals:
        key = f"{proposal.service_name}/{proposal.operation_name}/{proposal.slo_type.value}"
        if key in seen:
            _decide(proposal, "approved", user.username)
            proposal.slo_id = seen[key]
            if await storage.accept_slo_proposal(proposal):
                skipped += 1
            continue

        try:
            slo = await _accept(proposal, user.username)
        except HTTPException:  # its target can't be accepted: left pending for a person to edit
            logger.warning("Proposal %s has a target that can't be accepted: left pending", proposal.id)
            invalid += 1
            continue
        if slo is not None:
            seen[key] = slo.id
            created += 1

    return {"data": {"created": created, "skipped_duplicates": skipped, "skipped_invalid": invalid}, "error": None}


@router.get(
    "/proposals",
    response_model=SloProposalListResponse,
    summary="List SLO proposals",
    description="Return a paginated list of SLO proposals generated by agents, "
    "optionally filtered by status: pending, approved, rejected (dismissed), snoozed or expired "
    "(`closed_reason`: its SLO was removed); "
    "`all` or no status lists every one.",
)
async def list_proposals(
    status: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    if status == "all":
        status = None
    if status is not None and status not in PROPOSAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status: {status}. Valid: {[*PROPOSAL_STATUSES, 'all']}",
        )
    total = await storage.count_slo_proposals(status=status)
    proposals = await storage.list_slo_proposals(
        status,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )
    return PaginatedResponse(
        data=[p.model_dump() for p in proposals],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()


# ── Charts: the SLO page's series and budget over time ──


@router.get(
    "/{slo_id}/series",
    response_model=SloSeriesEnvelope,
    summary="Get an SLO's chart series",
    description="Requests, errors, SLI, burn rate and p99 per bucket over the range (from/to or "
    "window; the last hour by default, `to` alone gives the hour before it; [from, to) in UTC, at "
    "most 90 days, else 422). Steps: 1h is 1m, 6h is 5m, 24h is 15m, 7d is 1h, 30d is 6h, 90d is "
    "1d; any other range gets the finest of those keeping it to about 400 buckets, and a range "
    "starting over 7 days ago has whole hours: `step_seconds` is the step used. The response's "
    "`from` and `to` are what was counted, which can be wider than asked: `from` is the first "
    "bucket's start, `to` the asked end rounded up to the store's resolution (a minute, or an "
    "hour for a range starting over 7 days ago), never past now. Every bucket is there, oldest "
    "first; the last is still filling up when `to` is now. A bucket with no requests has null "
    "sli, burn_rate and p99_ms. `covered_from` is set when the store's retention starts inside "
    "the range: buckets before it are deleted history, not hours without requests. `sli` is "
    "availability, null for a latency SLO, whose burn_rate is p99 over target. Correction windows "
    "stay in: this is what the service did. One telemetry read. 503 when the telemetry store "
    "can't answer, 422 when it refuses the read as too costly.",
    responses={
        422: {"description": "The range is bad, or too costly for the telemetry store"},
        503: {"description": "Telemetry store unavailable"},
    },
)
async def get_slo_series(slo_id: str, time_range: TimeRange = Depends(requested_range)) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")
    try:
        series = await chart_series(get_tenant_id(), slo, time_range)
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail="Telemetry store unavailable") from None
    return {"data": series.model_dump(by_alias=True), "error": None}


@router.get(
    "/{slo_id}/budget-history",
    response_model=SloBudgetHistoryEnvelope,
    summary="Get an SLO's budget over its window",
    description="The budget remaining as of each step over the SLO's window, oldest first, the "
    "last point as of now with the same reads and rule as GET /api/slos/{id}/budget. Steps are "
    "the series' (7d is 1h, 30d is 6h, 90d is 1d); `step_seconds` is the step used. Each point "
    "is the rolling window ending at it, against the SLO's current target, correction windows "
    "removed. A latency point is the worst hour of the step ending at it, p99 against the "
    "target, so a breach anywhere in a step shows; one more point, just before the last, covers "
    "the whole hours after the last step boundary. A point whose window has no requests left to "
    "count is null (\"No data\"), never a full budget. `covered_from` is set when the store holds "
    "less than some point needs: such a point has `partial` true and is computed over what's "
    "held, as the last point is; a null with `partial` true is history running out, not a quiet "
    "window. Under an hour missing isn't cut short: a store starts at a whole hour. When today's "
    "window is cut short `covered_from` is that budget's own. Points read the telemetry whenever "
    "the SLO was created, as the budget does. 422 for a saved SLO whose window_days can't be read "
    "(PATCH can repair it), or when the telemetry store refuses the read as too costly. 503 when "
    "it can't answer.",
    responses={
        422: {"description": "The SLO's saved window_days can't be read, or the read is too costly"},
        503: {"description": "Telemetry store unavailable"},
    },
)
async def get_slo_budget_history(slo_id: str) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")
    if slo_window(slo) is None:
        raise HTTPException(
            status_code=422,
            detail=f"This SLO's window_days ({slo.window_days}) can't be read: set one of 7, 28, 30, 90 with PATCH",
        )
    try:
        history = await budget_history(get_tenant_id(), slo, datetime.now(timezone.utc))
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail="Telemetry store unavailable") from None
    return {"data": history.model_dump(), "error": None}


# ── T5: Status History Endpoint ──


VALID_PERIODS = {"7d": 7, "28d": 28, "30d": 30, "90d": 90}
DEFAULT_PERIOD = "30d"


@router.get(
    "/{slo_id}/status-history",
    summary="Get SLO status history",
    description="Return status segments and summary for an SLO over a period (7d, 28d, 30d or "
    "90d; 30d by default) or a range (from/to or window, at most 90 days; `to` alone gives the 7 "
    "days before it; a bad range is a 422, and asking for both a period and a range too). Slices are "
    "hourly, or the series' step for a range under 7 days, merged while the status holds. "
    "`period_start` and `period_end` are what was counted, rounded out as /series rounds `from` "
    "and `to`: a range starting over 7 days ago counts whole hours at both ends, never past now. "
    "A merged availability segment's `avg_sli` is good requests over all its requests; a merged "
    "latency segment's is the mean of its slices' p99. Time without requests is in no segment "
    "and counts as no data. `covered_from` is set when the store holds only part of the range: "
    "time before it is in no segment either and counts as `summary.not_held_pct`, not as no data. "
    "Correction windows stay in: this is what the service did, so it can read breached over an "
    "outage the budget has corrected out. 503 when the telemetry store can't answer, 422 when it "
    "refuses the read as too costly.",
)
async def get_status_history(
    slo_id: str,
    period: str | None = Query(None, description="7d, 28d, 30d or 90d. Not with from, to or window."),
    from_: str | None = Query(None, alias="from", description="Start: ISO 8601, or now-<n><m|h|d>."),
    to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>. Default now."),
    window: str | None = Query(None, description="Shorthand for from=now-<window>&to=now."),
) -> dict:
    if period is not None and period not in VALID_PERIODS:
        raise HTTPException(status_code=400, detail=f"Invalid period: {period}. Valid: {list(VALID_PERIODS.keys())}")

    now = datetime.now(timezone.utc)
    ranged = from_ is not None or to is not None or window is not None
    if period is not None and ranged:
        raise HTTPException(status_code=422, detail="give either period or a range (from, to, window), not both")
    if ranged:
        try:
            time_range = parse_time_range(from_, to, window, now=now, default_window="7d")
        except TimeRangeError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        start, end = time_range.start, time_range.end
        step = min(chart_step(end - start), HOUR)
    else:
        start, end = now - timedelta(days=VALID_PERIODS[period or DEFAULT_PERIOD]), now
        step = HOUR

    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    # SLI from the telemetry store; slices without requests count as no data.
    try:
        sli_data, step, (start, end) = await sli_points(get_tenant_id(), slo, start, end, step, now)
        held_from = await covered_from(start, now)
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail="Telemetry store unavailable") from None

    result = compute_status_history(slo, sli_data, start, end, step, held_from)
    return {"data": result.model_dump(), "error": None, "meta": {"timestamp": datetime.now(timezone.utc).isoformat()}}


# ── T6: PATCH SLO Target Endpoint ──


@router.patch(
    "/{slo_id}",
    summary="Update SLO target",
    description="Update an SLO target with impact forecast and audit trail. The target's range "
    "is POST's: a fraction strictly between 0 and 1 for availability, at least 0.001 ms for "
    "latency (else 422). `previous_target` is null when the saved one wasn't a finite number. "
    "Operator or admin.",
)
async def patch_slo_target(
    slo_id: str,
    body: SloTargetUpdate,
    user: UserResponse = Depends(require_operator),
) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    _check_target(slo.slo_type, body.target)
    if body.window_days is not None:
        _check_window(body.window_days)

    # A saved row can hold a target JSON and agent memory can't: this PATCH may be its repair.
    previous_target = _finite(slo.target)
    previous_window_days = slo.window_days

    # Impact forecast: replay the SLO window's hourly burn against the new target
    now = datetime.now(timezone.utc)
    # A saved row with an unreadable window has no history to replay: this PATCH may be its repair.
    window = slo_window(slo)
    try:
        burn_history = (await burn_series(
            get_tenant_id(), [slo], now - window, now, timedelta(hours=1),
        ))[slo.id] if window else []
    except TelemetryStoreUnavailableError:
        burn_history = []

    impact = forecast_target_impact(slo, body.target, burn_history)

    # Apply update
    slo.target = body.target
    if body.window_days is not None:
        slo.window_days = body.window_days
    await storage.save_slo(slo)

    # Recalculate budget against the new target
    await _measure_and_save(slo)

    # Audit (a window change too: the Report's window_changed note reads it)
    edit: dict[str, object] = {
        "slo_id": slo_id, "previous_target": previous_target, "new_target": body.target, "reason": body.reason,
    }
    if slo.window_days != previous_window_days:
        edit.update(previous_window_days=previous_window_days, new_window_days=slo.window_days)
    await audit_logger.log_action(
        agent_id="user",
        action_type="slo_target_edited",
        description=(
            f"SLO {slo.name} target changed from "
            f"{previous_target if previous_target is not None else 'an unreadable value'} to {body.target}: {body.reason}"
        ),
        input_data=edit,
        status="executed",
        person=user.username,
        service=slo.service_name,
        operation=slo.operation_name,
    )

    # Update memory
    memory = await memory_for("slo-agent")
    await memory.set(f"target_history_{slo_id}", {
        "previous": previous_target,
        "new": body.target,
        "reason": body.reason,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    # Publish SLO_TARGET_CHANGED event for Error Budget Agent
    try:
        from agenttel_server.agents.coordinator import coordinator
        from agenttel_server.models.events import AgentEvent, EventType

        await coordinator.publish_event(AgentEvent(
            event_type=EventType.SLO_TARGET_CHANGED,
            source_agent="user",
            data={
                "slo_id": slo_id,
                "service": slo.service_name,
                "previous_target": previous_target,
                "new_target": body.target,
                "reason": body.reason or "Target updated via API",
            },
        ))
    except Exception:
        logger.warning("Failed to publish SLO_TARGET_CHANGED event", exc_info=True)

    return {
        "data": {
            "slo": slo.model_dump(),
            "previous_target": previous_target,
            "impact_forecast": impact,
        },
        "error": None,
    }


# ── T7: Correction Window Endpoints ──


@router.post(
    "/{slo_id}/correction-windows",
    status_code=201,
    summary="Create correction window",
    description="Create a correction window for an availability SLO, excluding a time range from "
    "its budget, burn rates and alerts. Whole minutes inside the range are removed; `/series` and "
    "`/status-history` keep the traffic. A latency SLO is a 422: its budget is a p99, which can't "
    "have a time range removed. A window overlapping one of the SLO's is a 422, however close "
    "together the requests. Operator or admin: it changes what counts against the budget.",
)
async def create_correction_window(
    slo_id: str,
    body: CorrectionWindowCreate,
    user: UserResponse = Depends(require_operator),
) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    # Validation
    if slo.slo_type == SloType.LATENCY:
        raise HTTPException(
            status_code=422,
            detail="A latency SLO's budget is a p99, which can't have a time range removed",
        )
    if body.end <= body.start:
        raise HTTPException(status_code=422, detail="end must be after start")

    duration = (body.end - body.start).total_seconds()
    if duration < 60:
        raise HTTPException(status_code=422, detail="Duration must be at least 1 minute")
    if duration > 7 * 24 * 3600:
        raise HTTPException(status_code=422, detail="Duration must be at most 7 days")

    now = datetime.now(timezone.utc)
    if body.start < now - timedelta(days=90):
        raise HTTPException(status_code=422, detail="start cannot be more than 90 days in the past")

    window = CorrectionWindow(
        id=str(ULID()),
        slo_id=slo_id,
        start=body.start,
        end=body.end,
        reason=body.reason,
        created_by=user.username,
    )
    # Checked and saved under one lock, so a double click can't save it twice.
    if not await storage.create_correction_window_if_free(window):
        raise HTTPException(status_code=422, detail="Overlaps with existing correction window")

    # Recalculate budget with the new correction window excluded
    await _measure_and_save(slo)

    # Audit
    await audit_logger.log_action(
        agent_id="user",
        action_type="correction_window_created",
        description=f"Correction window for SLO {slo.name}: {body.reason}",
        input_data={"slo_id": slo_id, "start": body.start.isoformat(), "end": body.end.isoformat(), "reason": body.reason},
        status="executed",
        person=user.username,
        service=slo.service_name,
        operation=slo.operation_name,
    )

    return {"data": window.model_dump(), "error": None}


@router.get(
    "/{slo_id}/correction-windows",
    summary="List correction windows",
    description="List correction windows for an SLO.",
)
async def list_correction_windows(
    slo_id: str,
    period: str = "30d",
) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    days = VALID_PERIODS.get(period, 30)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    windows = await storage.list_correction_windows(slo_id, ending_after=cutoff)
    return {"data": [w.model_dump() for w in windows], "error": None}


# ── T8: Composite SLO & Insights & Analyze Endpoints ──


class CompositeCreateBody(BaseModel):
    """Body for creating a composite SLO (id/created_at/created_by auto-generated)."""

    name: str = Field(..., min_length=3, max_length=200)
    service_name: str
    description: str = ""
    child_slis: list[dict] = Field(..., min_length=2, max_length=10)
    window_days: int = 30


# In-memory composite store
_composite_slos: list[CompositeSloDef] = []


@router.post(
    "/composite",
    status_code=201,
    summary="Create composite SLO",
    description="Create a composite SLO that aggregates multiple child SLOs. Operator or admin.",
    dependencies=[Depends(require_operator)],
)
async def create_composite_slo(body: CompositeCreateBody) -> dict:
    from agenttel_server.models.slo import CompositeChildSli

    # Parse children
    children: list[CompositeChildSli] = []
    seen_ids: set[str] = set()
    for child_data in body.child_slis:
        child = CompositeChildSli(**child_data)
        if child.slo_id in seen_ids:
            raise HTTPException(status_code=422, detail=f"Duplicate child slo_id: {child.slo_id}")
        seen_ids.add(child.slo_id)
        children.append(child)

    # Validate weights sum to 1.0
    weight_sum = sum(c.weight for c in children)
    if abs(weight_sum - 1.0) > 0.001:
        raise HTTPException(status_code=422, detail=f"Weights must sum to 1.0 (got {weight_sum:.4f})")

    # Validate window_days
    _check_window(body.window_days)

    # Validate all child SLOs exist and belong to same service
    services_found: set[str] = set()
    for child in children:
        slo = await storage.get_slo(child.slo_id)
        if slo is None:
            raise HTTPException(status_code=422, detail=f"Child SLO {child.slo_id} not found")
        services_found.add(slo.service_name)

    if len(services_found) > 1:
        raise HTTPException(status_code=422, detail="All child SLOs must belong to the same service")

    composite = CompositeSloDef(
        id=str(ULID()),
        name=body.name,
        service_name=body.service_name,
        description=body.description,
        child_slis=children,
        window_days=body.window_days,
    )
    _composite_slos.append(composite)

    # Compute initial composite budget
    child_budgets: dict[str, SloBudget] = {}
    for child in children:
        budget = await storage.get_slo_budget(child.slo_id)
        if budget and budget.has_data:  # a child with no traffic has no budget to weigh in
            child_budgets[child.slo_id] = budget

    comp_budget = compute_composite_budget(composite, child_budgets)

    return {
        "data": {
            "composite": composite.model_dump(),
            "budget": comp_budget.model_dump(),
        },
        "error": None,
    }
