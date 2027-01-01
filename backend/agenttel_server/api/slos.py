"""SLO management endpoints."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from ulid import ULID

from agenttel_server.agents.memory import memory_for
from agenttel_server.agents.slo.budget import compute_composite_budget, compute_status_history
from agenttel_server.agents.slo.handlers import forget_removed_slos
from agenttel_server.agents.slo.recheck import recheck_cadence
from agenttel_server.api.schemas import (
    SloBadRequestsEnvelope,
    SloBreakdownEnvelope,
    SloBudgetEnvelope,
    SloBudgetHistoryEnvelope,
    SloBudgetStepEnvelope,
    SloDetailEnvelope,
    SloListResponse,
    SloPreviewEnvelope,
    SloProposalEnvelope,
    SloProposalListResponse,
    SloRemovedEnvelope,
    SloSeriesEnvelope,
)
from agenttel_server.api.telemetry_errors import STORE_NOT_ANSWERING
from agenttel_server.api.time_range import requested_range
from agenttel_server.auth.dependencies import require_operator
from agenttel_server.auth.models import UserResponse
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams
from agenttel_server.models.service import capped_name
from agenttel_server.models.slo import (
    CompositeSloDef,
    CorrectionWindow,
    CorrectionWindowCreate,
    RemovedSlo,
    SloBudget,
    SloDefinition,
    SloPreview,
    SloProposal,
    SloTargetUpdate,
    SloType,
)
from agenttel_server.models.telemetry_store import OperationKey, SpanOrder
from agenttel_server.platform.approval import FREEZE_CLOSED_SLO_CHANGED, close_freeze_requests
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.drill import REQUEST_PAGE, more_listed, parse_pin, parse_point
from agenttel_server.platform.slo.charts import (
    budget_history,
    budget_step,
    chart_series,
    chart_step,
)
from agenttel_server.platform.slo.definition import (
    SloDefinitionError,
    check_definition,
    check_editable,
    check_window,
    with_definition,
)
from agenttel_server.platform.slo.drill import slo_bad_requests, slo_breakdown
from agenttel_server.platform.slo.measure import SloStatus, measure_slos
from agenttel_server.platform.slo.proposals import (
    enough_to_judge,
    headroom_pct,
    met_pct,
    observed_share,
    risk_of,
    strip_floor_note,
    without_verdict,
)
from agenttel_server.platform.slo.reads import (
    BASELINE_DAYS,
    baseline_counts,
    baseline_histories,
    baseline_windows,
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
from agenttel_server.platform.time_range import (
    TimeRange,
    TimeRangeError,
    parse_time,
    parse_time_range,
)
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)


def _finite(value: float) -> float | None:
    """A saved number as JSON and agent memory can hold it: non-finite values are null."""
    return value if math.isfinite(value) else None


def proposal_data(proposal: SloProposal) -> dict:
    """A proposal as the API returns it, wherever it does: its fields, and how often the agent
    re-checks it while it waits (``recheck_every``), so a screen says it and works out nothing."""
    return {**proposal.model_dump(), "recheck_every": recheck_cadence(proposal).value}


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
DEFAULT_WINDOW_DAYS = 30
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
# (the type's range is checked against the proposal: _check_definition).
ProposalTarget = Annotated[float, Field(
    description="New proposed target, in the proposal's unit: a fraction from 0.9 to 0.99999 for "
    "availability (0.999), a positive number of milliseconds for latency (250)",
)]


# A latency proposal's objective; None keeps what it has. The range is checked with the target.
ProposalObjective = Annotated[float, Field(
    description="The share of requests to be under the threshold, a fraction from 0.9 to 0.999. "
    "Latency proposals only: on availability it's a 422",
)]


def _check_definition(slo_type: SloType, target: float, objective: float | None = None, **rest: object) -> None:
    """``check_definition``, the one set of rules POST, PATCH and a proposal's accept all use,
    with what it refuses as a 422."""
    try:
        check_definition(slo_type, target, objective, **rest)  # type: ignore[arg-type]
    except SloDefinitionError as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused


def _check_editable(slo: SloDefinition) -> None:
    try:
        check_editable(slo)
    except SloDefinitionError as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused


def _check_window(window_days: int) -> None:
    try:
        check_window(window_days)
    except SloDefinitionError as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused


class UpdateProposalBody(BaseModel):
    """Fields that can be tweaked on a pending proposal."""

    proposed_target: ProposalTarget
    objective: ProposalObjective | None = None


class AcceptProposalBody(BaseModel):
    """Optional: the target and objective to accept the proposal at, set in the same request."""

    # A misspelt field is a 422, not an accept at the agent's target.
    model_config = ConfigDict(extra="forbid")

    target: ProposalTarget | None = None
    objective: ProposalObjective | None = None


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


# Stripped first: a name of spaces is empty. An operation's name can be blank (the whole
# service); the lengths are well over any real name, and well under what a store can be
# asked for: a read with a 150,000-character name fails.
MAX_NAME_LENGTH = 512
_SloName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NAME_LENGTH)]
# The service and operation an SLO reads are cut as ingest cuts the names it stores (capped_name), so the
# SLO reads the data ingest keeps for them.
_ServiceName = Annotated[_SloName, AfterValidator(capped_name)]
_OperationName = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=MAX_NAME_LENGTH), AfterValidator(capped_name),
]


class CreateSloRequest(BaseModel):
    """Request body for POST /api/slos.

    `id` is intentionally absent — the server always assigns a ULID so all
    SLO ids share one format with the agent-accept path.
    Other fields mirror SloDefinition; created_at/updated_at/created_by are
    server-managed. The target and window are checked in the route (else 422).
    """
    name: _SloName
    service_name: _ServiceName
    operation_name: _OperationName | None = None
    slo_type: SloType
    target: float
    # A latency SLO's share of requests to be under the target; 99% unless given. A 422 on availability.
    objective: float | None = None
    window_days: int = Field(30, ge=1, le=MAX_WINDOW_DAYS)


class SloPreviewRequest(CreateSloRequest):
    """Request body for POST /api/slos/preview: a definition as POST /api/slos takes it, less its
    name, or a saved SLO's edit (``slo_id``), measured without saving anything."""

    name: _SloName = "preview"
    slo_id: str | None = None
    # Left out: the saved SLO's window, or 30 days for a new one.
    window_days: int | None = Field(None, ge=1, le=MAX_WINDOW_DAYS)


@router.post(
    "",
    response_model=SloDetailEnvelope,
    summary="Create an SLO",
    description="Create a new SLO definition for a service or operation and measure its budget. "
    "`target` is a fraction from 0.9 to 0.99999 for availability, at least 0.001 ms for "
    "latency; `objective` is latency's share of requests to be under the target, from 0.9 to 0.999, "
    "99% unless given, and a 422 on availability; `window_days` is 7, 28, 30 or 90; `name` and `service_name` are stripped and can't "
    "be empty (else 422); `operation_name` is stripped, and blank means the whole service, which "
    "a new latency SLO can't be (else 422); each is at most 512 characters (else 422), and a service or "
    "operation name over 256 characters is cut to 256, as ingest cuts it. "
    "The server assigns a ULID; any client-supplied `id` is ignored so all "
    "SLO ids share one format. `created_by` is set to the authenticated "
    "user, not whatever the client sent. If measuring fails the budget starts as "
    "\"No data\" and the SLO agent's next run measures it. Operator or admin.",
)
async def create_slo(
    body: CreateSloRequest,
    user: UserResponse = Depends(require_operator),
) -> dict:
    slo = _new_definition(body, slo_id=str(ULID()), created_by=user.username)
    await storage.save_slo(slo)
    await _first_budget(slo)
    return {"data": slo.model_dump(), "error": None}


def _new_definition(body: CreateSloRequest, *, slo_id: str, created_by: str = "manual") -> SloDefinition:
    """The SLO a create body describes, if it may be one (else a 422)."""
    _check_definition(
        body.slo_type, body.target, body.objective,
        window_days=body.window_days, new=True, operation_name=body.operation_name,
    )
    return with_definition(SloDefinition(
        id=slo_id,
        name=body.name,
        service_name=body.service_name,
        operation_name=body.operation_name or None,
        slo_type=body.slo_type,
        target=body.target,
        window_days=body.window_days if body.window_days is not None else DEFAULT_WINDOW_DAYS,
        created_by=created_by,
    ), objective=body.objective)


async def _edited_definition(body: SloPreviewRequest) -> SloDefinition:
    """A saved SLO with a preview's edit: it keeps its id, so its correction windows count."""
    saved = await storage.get_slo(body.slo_id or "")
    if saved is None:
        raise HTTPException(status_code=404, detail=f"SLO {body.slo_id} not found")
    if (
        (saved.service_name, saved.operation_name or None, saved.slo_type)
        != (body.service_name, body.operation_name or None, body.slo_type)
    ):
        raise HTTPException(status_code=422, detail=f"That service, operation and type aren't those of SLO {body.slo_id}")
    _check_editable(saved)
    _check_definition(saved.slo_type, body.target, body.objective, window_days=body.window_days)
    edited = with_definition(saved, body.target, body.objective)
    return edited if body.window_days is None else edited.model_copy(update={"window_days": body.window_days})


def _preview_of(slo: SloDefinition, status: SloStatus) -> SloPreview:
    budget = status.budget
    return SloPreview(
        objective=slo.objective,
        threshold_ms=slo.threshold_ms,
        statement=slo.statement,
        statement_short=slo.statement_short,
        has_data=budget.has_data,
        budget_remaining=budget.budget_remaining if budget.has_data else None,
        status=budget.status,
        status_reason=budget.status_reason,
        warming_up=budget.warming_up,
        warming_up_until=budget.warming_up_until,
        low_traffic=budget.low_traffic,
        sli=budget.sli,
        bad=budget.bad,
        total=budget.total,
        allowed_bad=budget.allowed_bad,
        burn_rate=budget.burn_rate,
        exhaustion_hours=budget.exhaustion_hours,
        covered_from=budget.covered_from,
        firing_rows=[row for row in budget.burn_windows or [] if row.firing],
    )


@router.post(
    "/preview",
    response_model=SloPreviewEnvelope,
    summary="Preview an SLO definition",
    description="What this definition would measure now: its budget, status and the burn-table rows "
    "that would fire, on the same rules and reads as a saved SLO. It saves nothing and asks for no "
    "approval. The body is POST /api/slos's, without `name`, and takes the same ranges (else 422). "
    "With `slo_id` it's an edit of that saved SLO, so its correction windows count and `window_days` "
    "left out keeps its own window (30 days for a new one), and a service, "
    "operation or type that isn't that SLO's is a 422 (an unknown id, 404). `budget_remaining` is "
    "null when `has_data` is false: no requests in the window, or fewer than 5 requests in the window, "
    "no budget, never a full one. 503 when "
    "the telemetry store can't answer, 422 when it refuses the read as too costly.",
    responses={
        404: {"description": "No SLO with that `slo_id`"},
        422: {"description": "The definition is out of range, or the read too costly"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def preview_slo(body: SloPreviewRequest) -> dict:
    slo = await _edited_definition(body) if body.slo_id else _new_definition(body, slo_id="preview")
    try:
        status = (await measure_slos(get_tenant_id(), [slo])).get(slo.id)
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None
    if status is None:  # logged by measure_slos: the store answered, but this SLO couldn't be read
        raise HTTPException(status_code=503, detail="This SLO couldn't be measured just now")
    return {"data": _preview_of(slo, status).model_dump(), "error": None}


async def _missing(slo_id: str) -> JSONResponse:
    """The 404 for an SLO id that isn't live. A removed SLO says when and by whom beside ``detail``,
    so an old link can say so; an unknown id, another tenant's included, is a plain 404."""
    removed = await storage.get_removed_slo(slo_id)
    if removed is not None:
        return JSONResponse(status_code=404, content={
            "detail": f"SLO {removed.name} was removed",
            "removed_at": removed.removed_at.isoformat(),
            "removed_by": removed.removed_by,
            "name": removed.name,
            "statement": removed.statement,
        })
    raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")


@router.get(
    "/{slo_id}/budget",
    response_model=SloBudgetEnvelope,
    summary="Get SLO error budget",
    description="Return the SLO definition together with its current error budget state, "
    "including remaining budget and burn rate. Both kinds follow one rule: `bad` of `total` requests "
    "over the window (failed ones for availability, those over the threshold for latency) against "
    "`allowed_bad`, which is total x (1 - objective). `sli` is the share of good requests. `p99_ms` is "
    "a latency SLO's last-hour p99, to read: it decides nothing. `status_reason` is `low_traffic` "
    "when too few bad requests spent the budget to act on: it reads at_risk, not breached. "
    "`exhaustion_hours` is null at a burn of 1 or under, which never gets there. `budget.burn_windows` "
    "has the four rows of the multiwindow burn table, measured with "
    "`firing_alert`, so a row's `firing` always agrees with it; a window without requests has a "
    "null burn rate and can't fire, nor can a row with too few bad requests (`enough_traffic` "
    "false, under 5 in the long window or 2 in the short), whose long window isn't fully held by "
    "the store and the SLO's own traffic (`covered` false), or whose threshold no traffic can reach "
    "at this objective (`can_fire` false). The fastest row alone can fire with "
    "`covered` false, on a real outage: 15 minutes held, 100 requests, its share of the budget "
    "already spent. Rates and `firing` have correction windows removed. "
    "`budget` is null until measured, or with no requests in the window, or fewer than 5 requests in "
    "the window (\"No data\"); `status_reason` says why beside it. A read touches no telemetry: these are the figures "
    "saved by the last measurement, as of `computed_at`; `stale_since` is set while the last "
    "measurement failed, and a healthy or warming_up status then reads `stale`. `service_frozen` "
    "says the service has an active deployment freeze. A removed SLO answers 404 with `removed_at`, "
    "`removed_by`, `name` and `statement` beside `detail`, so an old link can say so; an unknown id "
    "is a plain 404.",
)
async def get_budget(slo_id: str) -> dict | JSONResponse:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        return await _missing(slo_id)

    budget = await storage.get_slo_budget(slo_id)
    return {
        "data": {
            "slo": slo.model_dump(),
            # None until measured, or while the window has fewer than 5 requests ("No data")
            "budget": budget.model_dump() if budget and budget.has_data else None,
            # Why, also while the budget is null: the saved budget's
            "status_reason": budget.status_reason if budget else None,
            "service_frozen": await storage.get_active_deploy_freeze(slo.service_name) is not None,
        },
        "error": None,
    }


@router.delete(
    "/{slo_id}",
    response_model=SloRemovedEnvelope,
    summary="Remove an SLO",
    description="Stop measuring an SLO and take it out of every list. Its row, budget and history "
    "stay, and the audit log and past Reports keep reading it (a Report counts it up to the last "
    "whole hour before its removal). In one transaction with the removal, "
    "and audited: pending approvals on it and pending or snoozed proposals for the same service, "
    "operation and type close with status `expired` and `closed_reason` \"SLO removed\", as does a "
    "pending freeze request on its service that rests on a budget (the agent asks again if its "
    "other SLOs still hold the budget low; one a person asked for with their own reason stays). Firing alerts on it close. An active freeze on the service stays until a person "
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
            "slo_type": slo.slo_type.value, "statement": slo.statement, "target": _finite(slo.target), "window_days": slo.window_days,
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
    "budget. An optional body `{\"target\": number, \"objective\": number}` (a fraction from 0.9 to "
    "0.99999 for availability, at least 0.001 ms for latency; latency's objective a fraction from 0.9 "
    "to 0.999, a 422 on availability; else 422) sets them first, as PATCH /api/slos/proposals/{id} "
    "does; the target accepted is checked either way. The approval, the target, the SLO and the audit "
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
    objective = body.objective if body else None
    if target is not None or objective is not None:
        _check_definition(proposal.slo_type, target if target is not None else proposal.proposed_target, objective)
    if proposal.status != "pending":
        raise HTTPException(status_code=400, detail=f"Proposal is {proposal.status}")

    if (target is not None and target != proposal.proposed_target) or (
        objective is not None and objective != proposal.latency_objective
    ):
        # Only in memory: _accept saves it with the approval, so a failed accept
        # leaves the proposal as it was.
        await _set_target(proposal, target if target is not None else proposal.proposed_target, objective)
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
    _check_definition(proposal.slo_type, proposal.proposed_target, new=True, operation_name=proposal.operation_name)
    slo = SloDefinition(
        id=str(ULID()),
        name=f"{proposal.service_name}-{proposal.slo_type.value}-{proposal.operation_name}",
        service_name=proposal.service_name,
        operation_name=proposal.operation_name,
        slo_type=SloType(proposal.slo_type),
        target=proposal.proposed_target,
        latency_objective=proposal.latency_objective,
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
    return {"data": proposal_data(proposal), "error": None}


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
    return {"data": proposal_data(proposal), "error": None}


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
    return {"data": proposal_data(proposal), "error": None}


@router.patch(
    "/proposals/{proposal_id}",
    response_model=dict,
    summary="Update an SLO proposal",
    description="Modify the proposed target of a pending SLO proposal before accepting: a "
    "fraction from 0.9 to 0.99999 for availability, at least 0.001 ms for latency (else 422). "
    "`objective` sets a latency proposal's share of requests to be under the target, from 0.9 to "
    "0.999; on availability it's a 422. Operator or admin.",
    dependencies=[Depends(require_operator)],
)
async def update_proposal(proposal_id: str, body: UpdateProposalBody) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    _check_definition(proposal.slo_type, body.proposed_target, body.objective)
    if proposal.status != "pending":
        raise HTTPException(
            status_code=400, detail=f"Cannot edit {proposal.status} proposal"
        )

    await _set_target(proposal, body.proposed_target, body.objective)
    await storage.save_slo_proposal(proposal)
    return {"data": proposal_data(proposal), "error": None}


async def _set_target(proposal: SloProposal, target: float, objective: float | None = None) -> None:
    """A person's target, and a latency proposal's objective if given, on a pending proposal
    (PATCH, or accept with one), not saved: the headroom, backtest and share follow, and the
    agent's re-checks keep them."""
    proposal.proposed_target = target
    if objective is not None:
        proposal.latency_objective = objective
    proposal.target_edited = True
    proposal.reasoning = without_verdict(strip_floor_note(proposal.reasoning))  # it was about the threshold the agent had
    if proposal.observed_baseline > 0:
        proposal.headroom_pct = headroom_pct(proposal.slo_type, proposal.observed_baseline, target)
    await _reassess(proposal)


async def _reassess(proposal: SloProposal) -> None:
    """The backtest, share and risk for the proposal's (new) target, from the same readings the
    SLO agent uses. Without the telemetry store there's no backtest: met_pct is None and the risk
    says so (risky, or provisional on under 24 h of data unless 10% of the budget or less is left),
    rather than the old target's."""
    key = OperationKey(proposal.service_name, proposal.operation_name or None)
    now = datetime.now(timezone.utc)
    try:
        history = (await baseline_histories(get_tenant_id(), [key], now)).get(key, [])
        read = baseline_counts if proposal.slo_type == SloType.AVAILABILITY else baseline_windows
        window = (await read(get_tenant_id(), [key], now)).get(key)
    except TelemetryStoreUnavailableError:
        logger.warning("Telemetry store unavailable: proposal %s not backtested", proposal.id)
        history, window = [], None
    proposal.met_pct = met_pct(history, proposal.slo_type, proposal.proposed_target)
    share = observed_share(proposal.slo_type, proposal.proposed_target, window)
    proposal.observed_share = share
    proposal.observed_share_from = window.start if window is not None and share is not None else None
    proposal.observed_share_days = BASELINE_DAYS if share is not None else None
    proposal.risk = risk_of(
        proposal.slo_type, proposal.objective, proposal.observed_baseline, share, proposal.met_pct, proposal.data_hours,
        enough_requests=enough_to_judge(window, proposal.objective),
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
        data=[proposal_data(p) for p in proposals],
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
    description="Requests, failed requests (`errors`), what counted against the SLO (`bad`), SLI, burn rate and p99 per bucket over the range (from/to or "
    "window; the last hour by default, `to` alone gives the hour before it; [from, to) in UTC, at "
    "most 90 days, else 422). Steps: 1h is 1m, 6h is 5m, 24h is 15m, 7d is 1h, 30d is 6h, 90d is "
    "1d; any other range gets the finest of those keeping it to about 400 buckets, and a range "
    "starting over 7 days ago has whole hours: `step_seconds` is the step used. The response's "
    "`from` and `to` are what was counted, which can be wider than asked: `from` is the asked "
    "start rounded down, `to` the asked end rounded up, to the store's resolution (a minute, or an "
    "hour for a range starting over 7 days ago), never past now. Every bucket is there, oldest "
    "first. The first one's `start` can be before `from`: it counts only from `from` on, so the "
    "buckets add up to what a budget over the same range counts. The last is still filling up when "
    "`to` is now. A bucket with no requests has null "
    "sli, burn_rate and p99_ms. `covered_from` is set when the store's retention starts inside "
    "the range: buckets before it are deleted history, not hours without requests. `sli` is the "
    "share of good requests and `burn_rate` the bad ratio over the allowed ratio, for both kinds; "
    "`p99_ms` is there to read and decides nothing. Correction windows "
    "stay in: this is what the service did. `as_of`, `step_seconds` and `resolution_seconds` "
    "are the plan the read made (the now it planned against, and 60 or 3600 for the store's "
    "resolution): a drill-down sends them back with the selected buckets' from and to (the series' "
    "own `from` when the first bucket is one of them), and counts what these buckets counted. "
    "`settle_seconds` is how long a closed bucket can still take late spans (300): one that closed less than that before `as_of` is settling, as a "
    "drill-down on it says. `slo_updated_at` is when the SLO was last saved, as "
    "this read saw it. One telemetry read. 503 when the telemetry store "
    "can't answer, 422 when it refuses the read as too costly.",
    responses={
        422: {"description": "The range is bad, or too costly for the telemetry store"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_slo_series(slo_id: str, time_range: TimeRange = Depends(requested_range)) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")
    try:
        series = await chart_series(get_tenant_id(), slo, time_range)
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None
    return {"data": series.model_dump(by_alias=True), "error": None}


@router.get(
    "/{slo_id}/budget-history",
    response_model=SloBudgetHistoryEnvelope,
    summary="Get an SLO's budget over its window",
    description="The budget remaining as of each step over the SLO's window, oldest first, the "
    "last point as of now with the same reads and rule as GET /api/slos/{id}/budget. Steps are "
    "the series' (7d is 1h, 30d is 6h, 90d is 1d); `step_seconds` is the step used. Each point "
    "is the rolling window ending at it, against the SLO's current target, correction windows "
    "removed. A point whose window has no requests left to "
    "count is null (\"No data\"), never a full budget. `covered_from` is set when the store holds "
    "less than some point needs: such a point has `partial` true and is computed over what's "
    "held, as the last point is; a null with `partial` true is history running out, not a quiet "
    "window. Under an hour missing isn't cut short: a store starts at a whole hour. When today's "
    "window is cut short `covered_from` is that budget's own. Points read the telemetry whenever "
    "the SLO was created, as the budget does. `as_of` is the now the points were read against "
    "(the last point's `at`) and `resolution_seconds` the store's resolution: a drill-down on the "
    "point at `at` sends them back with from `at` − step and to `at`. 422 for a saved SLO whose window_days can't be read "
    "(PATCH can repair it), or when the telemetry store refuses the read as too costly. 503 when "
    "it can't answer.",
    responses={
        422: {"description": "The SLO's saved window_days can't be read, or the read is too costly"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_slo_budget_history(slo_id: str) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")
    _check_readable_window(slo)
    try:
        history = await budget_history(get_tenant_id(), slo, datetime.now(timezone.utc))
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None
    return {"data": history.model_dump(), "error": None}


def _check_readable_window(slo: SloDefinition) -> None:
    """422 for a saved SLO whose window_days no budget can be read over."""
    if slo_window(slo) is None:
        raise HTTPException(
            status_code=422,
            detail=f"This SLO's window_days ({slo.window_days}) can't be read: set one of 7, 28, 30, 90 with PATCH",
        )


# ── Drill-down: a selection of a chart's bars ──


@router.get(
    "/{slo_id}/breakdown",
    response_model=SloBreakdownEnvelope,
    summary="Break down a selection of an SLO chart's bars",
    description="What the selected bars of an SLO chart counted, and how it splits, from one read of the "
    "chart's rollups planned as the chart's was. The query is the pin, taken from the chart's response: "
    "`from` (the first selected bucket's start, or the chart's `from` for its first bucket), `to` (the "
    "last one's end, never past the chart's `to`), "
    "`step` and `resolution` (the chart's `step_seconds` and `resolution_seconds`) and `as_of`. "
    "`figures` are the selected bars added up: for one bucket every field of that bucket, `p99_ms` from "
    "the merged histogram. `by_time` has at most 60 bars that add up to them, `bar_seconds` wide: a "
    "minute, 5 or 15 minutes, an hour, 6 hours, a day or whole days, the smallest no finer than the "
    "chart's resolution that keeps them to 60, or on a step that isn't one of those a wider one where a "
    "breakdown couldn't read the cells finer bars need. `anchored` is `epoch` when that width divides "
    "the chart's step, one bar a cell, and `from` otherwise (a drag of more than 60 buckets, or such a "
    "step), whose bars start at the first selected bucket's start, the last one shorter; on such a step a "
    "bar can "
    "cut through the chart's buckets. `group_by` says how the bad requests are grouped: `operation` for a whole "
    "service's availability SLO (`operations`: the top 50 by bad, the rest in `others`, adding up to "
    "the figures; an operation the SLO doesn't count is 0), `duration` for a latency SLO (`durations`: "
    "the slow requests by band, round labels, counts cut at the histogram edges above them), `status` "
    "for an operation's availability SLO, which GET /bad-requests gives from the stored traces. With "
    "nothing bad, `operations.rows` and `durations` are empty. `in_progress`: the last bucket was still "
    "filling at `as_of`, so the figures are so far: the cell holding `as_of` is counted from the stored "
    "traces that ended in it by then, by the list's rule, in the figures and `by_time` alike, while "
    "`operations` and `durations` are the rollups' as read, which can count past it; `settling`: it "
    "closed under 5 minutes before. `traces` says which stored traces a request list can still read (from `held_from`) "
    "and, in `cut_by`, why it starts after where the bars began: `kept`, raw retention (`kept_days`, null "
    "while no spans are deleted), or `reach`, the `reach_days` (7) one list reads back; null when neither. "
    "`activity_from` is where the audit log starts when that's after `from`. `slo_updated_at`: when the "
    "SLO was last saved, as this read saw it. 404 for an unknown SLO (a removed one adds `removed_at`); "
    "422 for a pin no chart sent or one planned over an hour ago (\"the chart is out of date\": load it "
    "again), or when the telemetry store refuses the read as too costly; 429 with Retry-After, on a bucket "
    "still filling, when the tenant's reads of stored traces are all taken; 503 when it can't answer.",
    responses={
        404: {"description": "No such SLO"},
        422: {"description": "A pin no chart sent, a chart out of date, or a read too costly for the telemetry store"},
        429: {"description": "A bucket still filling, with the tenant's reads of stored traces all taken; try again after Retry-After"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_slo_breakdown(
    slo_id: str,
    from_: str = Query(
        ..., alias="from",
        description="The first selected bucket's start, or the chart's from for its first bucket, as the chart gave it",
    ),
    to: str = Query(..., description="The last selected bucket's end: its start + step, never past the chart's to"),
    step: int = Query(..., description="The chart's step_seconds"),
    resolution: int = Query(..., description="The chart's resolution_seconds: 60 or 3600"),
    as_of: str = Query(..., description="The chart's as_of, as it gave it"),
) -> dict | JSONResponse:
    now = datetime.now(timezone.utc)
    slo = await storage.get_slo(slo_id)
    if slo is None:
        return await _missing(slo_id)
    pin = parse_pin(from_, to, step, resolution, as_of, now=now, from_inside=True)
    breakdown = await slo_breakdown(get_tenant_id(), slo, pin, now=now)
    return {
        "data": breakdown.model_dump(by_alias=True),
        "error": None,
        "meta": {"timestamp": datetime.now(timezone.utc).isoformat()},
    }


@router.get(
    "/{slo_id}/bad-requests",
    response_model=SloBadRequestsEnvelope,
    summary="List the stored requests behind a selection of an SLO chart's bars",
    description="The requests the selected bars count against the SLO, from the stored traces: failed ones "
    "newest first on an availability SLO, slow ones slowest first on a latency SLO (`order` to choose), "
    "`limit` of them, 20, 40, 60, 80 or 100. The query is the pin, as GET /breakdown takes it. Spans are "
    "chosen by the bars' own rule: entry spans where the SLI counts only those, a latency SLO's slow ones "
    "over the top of its threshold's histogram bucket, from where the bars began counting, and in a "
    "bucket still filling only those that ended by `as_of`. `matched` is "
    "what the bars count of them, read again for the coverage check, the cell holding `as_of` of a bucket "
    "still filling counted to `as_of` as the breakdown counts it: the panel's \"of N\" is the "
    "breakdown's `figures.bad`. `stored` says how many stored spans the list chooses from and their "
    "weight (null when counting them ran out of its 3 s), `capped` at 10,000. `limited_by` lists why "
    "the stored spans can't cover `matched`, in order: `expired` (none of the selection's traces are "
    "kept), `expired_before` (part of it), `uncounted`, `capped`, `sampled` (a kept span stands for "
    "more than one request), `not_kept`; empty, every request the bars count is in the list's "
    "population. `group=status` adds By status from the same scan as the count: its rows and "
    "`unattributed` (the rest, under the first reason) add up to `matched`. `operation` lists one "
    "named row of a whole service's SLO's By operation; empty is the SLO's own key. `traces_link` "
    "holds the Traces page's parameters for the same population, from where the list reads to where it "
    "stops, never past `as_of`; "
    "`min_duration` is a latency SLO's own threshold, as its user set it, though the list counts above the "
    "top of that threshold's histogram bucket. "
    "`meta.has_more`: a longer list would show more. 404 for an unknown SLO (a removed one adds "
    "`removed_at`); 422 for a pin no chart sent or one out of date, a `limit`, `order` or `group` "
    "it doesn't take, an `operation` the breakdown doesn't name, or a read too costly for the "
    "telemetry store; 429 with Retry-After when the tenant's reads of stored traces are all taken; "
    "503 when the telemetry store can't answer.",
    responses={
        404: {"description": "No such SLO"},
        422: {"description": "A pin no chart sent, a page or operation the list doesn't have, or a read too costly"},
        429: {"description": "Too many reads of stored traces at once for this tenant; try again after Retry-After"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_slo_bad_requests(
    slo_id: str,
    from_: str = Query(
        ..., alias="from",
        description="The first selected bucket's start, or the chart's from for its first bucket, as the chart gave it",
    ),
    to: str = Query(..., description="The last selected bucket's end: its start + step, never past the chart's to"),
    step: int = Query(..., description="The chart's step_seconds"),
    resolution: int = Query(..., description="The chart's resolution_seconds: 60 or 3600"),
    as_of: str = Query(..., description="The chart's as_of, as it gave it"),
    order: SpanOrder | None = Query(None, description="newest or slowest; the SLO's own by default"),
    limit: int = Query(REQUEST_PAGE, description="20, 40, 60, 80 or 100: Show 20 more adds 20"),
    operation: str | None = Query(
        None, max_length=MAX_NAME_LENGTH,
        description="A named row of a whole service's SLO's By operation; empty is the SLO's own key, as none",
    ),
    group: Literal["status"] | None = Query(None, description="status: By status too, from the same scan"),
) -> dict | JSONResponse:
    now = datetime.now(timezone.utc)
    slo = await storage.get_slo(slo_id)
    if slo is None:
        return await _missing(slo_id)
    pin = parse_pin(from_, to, step, resolution, as_of, now=now, from_inside=True)
    page = await slo_bad_requests(
        get_tenant_id(), slo, pin, now=now, order=order, limit=limit, operation=operation or None,
        by_status=group == "status",
    )
    return {
        "data": page.model_dump(by_alias=True),
        "error": None,
        "meta": {
            "limit": limit,
            "has_more": more_listed(page.stored, len(page.spans), limit),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    }


@router.get(
    "/{slo_id}/budget-step",
    response_model=SloBudgetStepEnvelope,
    summary="Explain how an SLO's budget burndown came to one of its points",
    description="How the budget left came to the burndown's point at `at`, from GET /budget-history's own "
    "reads made again as of its `as_of`: send the clicked point's `at` and the history's `as_of`, each as "
    "it gave them. `after` is that point exactly, with its window's `total` and `bad` (correction windows "
    "removed) and `allowed_bad`, total x (1 - objective); `before` is the point a step earlier, null for "
    "the first. `step` is what [at - step, at) brought into the window, correction windows kept, and "
    "`corrected_out` how much of it they take out; `leaving` is what left the window's start over "
    "[at - step - window, at - window), correction windows removed, clipped to what the store holds as the "
    "points are. For a past point, total and bad alike: after = before + (step - corrected_out) - leaving. "
    "The last point (`last` true, `at` equal to `as_of`) is GET /budget's figure, from another read: its "
    "step runs from the point before it to `as_of`, and `leaving` is null. The same click drills the "
    "breakdown with the history's plan over [at - step, at) (the last point's from the point before it), "
    "whose figures are `step`. 404 for an unknown SLO (a removed one adds `removed_at`); 422 for an `at` "
    "that is none of the points, an `as_of` over an hour old (\"the chart is out of date\": load it again), "
    "a saved window_days that can't be read, or a read too costly for the telemetry store; 503 when it "
    "can't answer.",
    responses={
        404: {"description": "No such SLO"},
        422: {"description": "A point the history doesn't have, a history out of date, or a read too costly"},
        503: {"description": STORE_NOT_ANSWERING},
    },
)
async def get_slo_budget_step(
    slo_id: str,
    at: str = Query(..., description="The clicked point's at, as the budget history gave it"),
    as_of: str = Query(..., description="The budget history's as_of, as it gave it"),
) -> dict | JSONResponse:
    now = datetime.now(timezone.utc)
    slo = await storage.get_slo(slo_id)
    if slo is None:
        return await _missing(slo_id)
    _check_readable_window(slo)
    point, planned = parse_point(at, as_of, now=now)
    explained = await budget_step(get_tenant_id(), slo, point, planned)
    return {
        "data": explained.model_dump(),
        "error": None,
        "meta": {"timestamp": datetime.now(timezone.utc).isoformat()},
    }


# ── Status History Endpoint ──


VALID_PERIODS = {"7d": 7, "28d": 28, "30d": 30, "90d": 90}
DEFAULT_PERIOD = "30d"


def _check_period(period: str | None) -> None:
    if period is not None and period not in VALID_PERIODS:
        raise HTTPException(status_code=400, detail=f"Invalid period: {period}. Valid: {list(VALID_PERIODS.keys())}")


@router.get(
    "/{slo_id}/status-history",
    summary="Get SLO status history",
    description="Return status segments and summary for an SLO over a period (7d, 28d, 30d or "
    "90d; 30d by default) or a range (from/to or window, at most 90 days; `to` alone gives the 7 "
    "days before it; a bad range is a 422, and asking for both a period and a range too). Slices are "
    "hourly, or the series' step for a range under 7 days, merged while the status holds. "
    "`period_start` and `period_end` are what was counted, rounded out: "
    "a range starting over 7 days ago counts whole hours at both ends, never past now. "
    "A merged segment's `avg_sli` is good requests over all its requests, for both kinds. Time without requests is in no segment "
    "and counts as no data. `covered_from` is set when the store holds only part of the range: "
    "time before it is in no segment either and counts as `summary.not_held_pct`, not as no data. "
    "Correction windows stay in: this is what the service did, so it can read breached over an "
    "outage the budget has corrected out. `as_of`, `step_seconds` and `resolution_seconds` are "
    "the plan the slices were read with. 503 when the telemetry store can't answer, 422 when it "
    "refuses the read as too costly.",
)
async def get_status_history(
    slo_id: str,
    period: str | None = Query(None, description="7d, 28d, 30d or 90d. Not with from, to or window."),
    from_: str | None = Query(None, alias="from", description="Start: ISO 8601, or now-<n><m|h|d>."),
    to: str | None = Query(None, description="End (exclusive): ISO 8601, now or now-<n><m|h|d>. Default now."),
    window: str | None = Query(None, description="Shorthand for from=now-<window>&to=now."),
) -> dict:
    _check_period(period)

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
        sli_data, step, resolution, (start, end) = await sli_points(get_tenant_id(), slo, start, end, step, now)
        held_from = await covered_from(start, now)
    except TelemetryStoreUnavailableError:  # a query limit is its own 422 (api/telemetry_errors.py)
        raise HTTPException(status_code=503, detail=STORE_NOT_ANSWERING) from None

    result = compute_status_history(slo, sli_data, start, end, step, held_from, as_of=now, resolution=resolution)
    return {"data": result.model_dump(), "error": None, "meta": {"timestamp": datetime.now(timezone.utc).isoformat()}}


# ── PATCH SLO Target Endpoint ──


@router.patch(
    "/{slo_id}",
    summary="Update SLO target",
    description="Update an SLO's target, and a latency SLO's objective, with an audit trail. The "
    "ranges are POST's: a fraction from 0.9 to 0.99999 for availability, at least 0.001 ms for "
    "latency, a latency objective from 0.9 to 0.999 (else 422). `objective` left out keeps what's "
    "saved, and on availability it's a 422. `previous_target` is null when the saved one wasn't a "
    "finite number. POST /api/slos/preview shows what an edit would do before saving it. "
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

    _check_editable(slo)
    _check_definition(slo.slo_type, body.target, body.objective, window_days=body.window_days)

    # A saved row can hold a target JSON and agent memory can't: this PATCH may be its repair.
    previous_target = _finite(slo.target)
    previous_objective = _finite(slo.objective)
    previous_statement = slo.statement
    previous_window_days = slo.window_days

    # Apply update
    slo = with_definition(slo, body.target, body.objective)
    if body.window_days is not None:
        slo.window_days = body.window_days
    await storage.save_slo(slo)

    # Recalculate budget against the new target
    await _measure_and_save(slo)
    await close_freeze_requests([slo.service_name], FREEZE_CLOSED_SLO_CHANGED, person=user.username)

    # Audit (a window change too: the Report's window_changed note reads it)
    edit: dict[str, object] = {
        "slo_id": slo_id, "previous_target": previous_target, "new_target": body.target, "reason": body.reason,
    }
    if slo.window_days != previous_window_days:
        edit.update(previous_window_days=previous_window_days, new_window_days=slo.window_days)
    objective_changed = body.objective is not None and body.objective != previous_objective
    if objective_changed:
        edit.update(previous_objective=previous_objective, new_objective=body.objective)
    edit.update(previous_statement=previous_statement, new_statement=slo.statement)
    await audit_logger.log_action(
        agent_id="user",
        action_type="slo_target_edited",
        description=(
            f"SLO {slo.name} changed from {previous_statement} to {slo.statement}: {body.reason}"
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
        **({"previous_objective": previous_objective, "new_objective": body.objective} if objective_changed else {}),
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
                **({"previous_objective": previous_objective, "new_objective": body.objective} if objective_changed else {}),
                "reason": body.reason or "Target updated via API",
            },
        ))
    except Exception:
        logger.warning("Failed to publish SLO_TARGET_CHANGED event", exc_info=True)

    return {
        "data": {
            "slo": slo.model_dump(),
            "previous_target": previous_target,
            "previous_objective": previous_objective,
        },
        "error": None,
    }


# ── Correction Window Endpoints ──


@router.post(
    "/{slo_id}/correction-windows",
    status_code=201,
    summary="Create correction window",
    description="Create a correction window for an SLO, excluding a time range from its budget, "
    "burn rates and alerts. Whole minutes inside the range are removed; `/series` and "
    "`/status-history` keep the traffic. A window overlapping one of the SLO's is a 422, however close "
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
    if body.end <= body.start:
        raise HTTPException(status_code=422, detail="The end must be after the start.")

    duration = (body.end - body.start).total_seconds()
    if duration < 60:
        raise HTTPException(status_code=422, detail="A correction must be at least 1 minute long.")
    if duration > 7 * 24 * 3600:
        raise HTTPException(status_code=422, detail="A correction can be at most 7 days long.")

    now = datetime.now(timezone.utc)
    if body.start < now - timedelta(days=90):
        raise HTTPException(status_code=422, detail="A correction can't start more than 90 days ago.")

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
        raise HTTPException(status_code=422, detail="This overlaps a correction already on this SLO.")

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


@router.delete(
    "/{slo_id}/correction-windows/{window_id}",
    summary="Remove correction window",
    description="Delete a correction window for good: that time goes back in the SLO's budget, burn "
    "rates and alerts, and the budget is measured again, so the service can turn red and the Error "
    "Budget agent can ask for a freeze. The audit log keeps the window's start, end and reason. "
    "404 for an unknown window, another SLO's or another tenant's. Operator or admin.",
)
async def remove_correction_window(
    slo_id: str,
    window_id: str,
    user: UserResponse = Depends(require_operator),
) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    window = next((w for w in await storage.list_correction_windows(slo_id) if w.id == window_id), None)
    if window is None:
        raise HTTPException(status_code=404, detail=f"Correction window {window_id} not found")
    audit = audit_logger.entry(
        agent_id="user",
        action_type="correction_window_removed",
        description=f"Removed the correction window for SLO {slo.name}: {window.reason}",
        input_data={
            "slo_id": slo_id, "window_id": window_id, "start": window.start.isoformat(), "end": window.end.isoformat(),
            "reason": window.reason, "created_by": window.created_by,
        },
        status="executed",
        person=user.username,
        service=slo.service_name,
        operation=slo.operation_name,
    )
    if await storage.delete_correction_window(slo_id, window_id, audit) is None:  # another request removed it first
        raise HTTPException(status_code=404, detail=f"Correction window {window_id} not found")

    # That time counts again
    await _measure_and_save(slo)

    return {"data": window.model_dump(), "error": None}


def _overlap_range(from_: str | None, to: str | None, period: str | None) -> tuple[datetime, datetime] | None:
    """The [from, to) a correction list asks about, in the grammar of every time range; None when it names
    none. Raises 422 for one it can't read. Unlike a telemetry range it has no 90-day cap: a drill-down
    reaches back 90 days and a step, and the hour before that, and an SLO has few corrections to read."""
    if from_ is None and to is None:
        return None
    if period is not None:
        raise HTTPException(status_code=422, detail="give either period or from and to, not both")
    if from_ is None or to is None:
        raise HTTPException(status_code=422, detail="give from and to together")
    now = datetime.now(timezone.utc)
    try:
        start, end = parse_time(from_, now), parse_time(to, now)
    except TimeRangeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if start >= end:
        raise HTTPException(status_code=422, detail="from must be before to")
    return start, end


@router.get(
    "/{slo_id}/correction-windows",
    summary="List correction windows",
    description="The SLO's correction windows that ended inside `period`, oldest first. With no period, "
    "inside the SLO's own window, or 30 days if that's shorter: every one that still counts in its budget, "
    "so every one that can still be removed by a screen reading this list. A bad period is a 400. "
    "With `from` and `to` instead, those overlapping [from, to), however long ago they ended: each starts "
    "before `to` and ends after `from`, as a drill-down's What changed lists them. `from` and `to` go "
    "together and can't be combined with `period`; a range it can't read is a 422.",
)
async def list_correction_windows(
    slo_id: str,
    period: str | None = Query(None, description="7d, 28d, 30d or 90d. Default: the SLO's window, or 30 days if that's shorter."),
    from_: str | None = Query(
        None, alias="from", description="With `to`: the start of a range to list the windows overlapping. "
        "ISO 8601 or now-<n><m|h|d>.",
    ),
    to: str | None = Query(None, description="With `from`: the range's end (exclusive). ISO 8601, now or now-<n><m|h|d>."),
) -> dict:
    _check_period(period)
    overlapping = _overlap_range(from_, to, period)
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    if overlapping is not None:
        windows = await storage.list_correction_windows_overlapping(slo_id, *overlapping)
    else:
        shortest = timedelta(days=VALID_PERIODS[DEFAULT_PERIOD])
        back = timedelta(days=VALID_PERIODS[period]) if period else max(slo_window(slo) or shortest, shortest)
        windows = await storage.list_correction_windows(slo_id, ending_after=datetime.now(timezone.utc) - back)
    return {"data": [w.model_dump() for w in windows], "error": None}


# ── Composite SLO & Insights & Analyze Endpoints ──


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
