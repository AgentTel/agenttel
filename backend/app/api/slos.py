"""SLO management endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from ulid import ULID

from app.api.schemas import (
    SloBudgetEnvelope,
    SloDetailEnvelope,
    SloListResponse,
    SloProposalListResponse,
)
from app.data.storage import storage
from app.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams
from app.models.slo import SloBudget, SloDefinition, SloType


class RejectProposalBody(BaseModel):
    """Optional reason for rejecting a proposal."""

    reason: str = Field("", description="Reason for rejection")


class UpdateProposalBody(BaseModel):
    """Fields that can be tweaked on a pending proposal."""

    proposed_target: float = Field(..., description="New proposed target value")

router = APIRouter()


@router.get(
    "",
    response_model=SloListResponse,
    summary="List SLO definitions",
    description="Return a paginated list of SLO definitions. "
    "Supports filtering by service name, SLO type, and free-text search.",
)
async def list_slos(
    service_name: str | None = None,
    slo_type: str | None = None,
    search: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
    total = await storage.count_slos(service_name=service_name, slo_type=slo_type)
    slos = await storage.list_slos(
        service_name,
        slo_type=slo_type,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )

    # Client-side search filter: match name, service_name, or description-like fields
    if search:
        search_lower = search.lower()
        filtered = []
        for s in slos:
            name = (s.name or "").lower()
            svc = (s.service_name or "").lower()
            op = (s.operation_name or "").lower()
            if search_lower in name or search_lower in svc or search_lower in op:
                filtered.append(s)
        slos = filtered
        total = len(slos)

    return PaginatedResponse(
        data=[s.model_dump() for s in slos],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()


@router.post(
    "",
    response_model=SloDetailEnvelope,
    summary="Create an SLO",
    description="Create a new SLO definition for a service or operation.",
)
async def create_slo(slo: SloDefinition) -> dict:
    await storage.save_slo(slo)
    return {"data": slo.model_dump(), "error": None}


@router.get(
    "/{slo_id}/budget",
    response_model=SloBudgetEnvelope,
    summary="Get SLO error budget",
    description="Return the SLO definition together with its current error budget state, "
    "including remaining budget and burn rate.",
)
async def get_budget(slo_id: str) -> dict:
    slo = await storage.get_slo(slo_id)
    if slo is None:
        raise HTTPException(status_code=404, detail=f"SLO {slo_id} not found")

    budget = await storage.get_slo_budget(slo_id)
    return {
        "data": {
            "slo": slo.model_dump(),
            "budget": budget.model_dump() if budget else None,
        },
        "error": None,
    }


@router.post(
    "/proposals/{proposal_id}/accept",
    response_model=SloDetailEnvelope,
    summary="Accept an SLO proposal",
    description="Convert a pending SLO proposal into an active SLO definition "
    "with an initial healthy error budget.",
)
async def accept_proposal(proposal_id: str) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(status_code=400, detail=f"Proposal is {proposal.status}")

    slo_id = str(ULID())
    slo = SloDefinition(
        id=slo_id,
        name=f"{proposal.service_name}-{proposal.slo_type}-{proposal.operation_name}",
        service_name=proposal.service_name,
        operation_name=proposal.operation_name,
        slo_type=SloType(proposal.slo_type),
        target=proposal.proposed_target,
        window_days=30,
        created_at=datetime.now(timezone.utc),
        created_by=proposal.agent_id,
    )
    await storage.save_slo(slo)

    budget = SloBudget(
        slo_id=slo_id,
        budget_remaining=1.0,
        burn_rate=0.0,
    )
    await storage.save_slo_budget(budget)

    proposal.status = "approved"
    await storage.save_slo_proposal(proposal)

    return {"data": slo.model_dump(), "error": None}


@router.post(
    "/proposals/{proposal_id}/reject",
    response_model=dict,
    summary="Reject an SLO proposal",
    description="Reject a pending SLO proposal with an optional reason.",
)
async def reject_proposal(
    proposal_id: str, body: RejectProposalBody | None = None
) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(status_code=400, detail=f"Proposal is {proposal.status}")

    proposal.status = "rejected"
    if body and body.reason:
        proposal.reasoning = f"{proposal.reasoning}\n\n[REJECTED] {body.reason}"
    await storage.save_slo_proposal(proposal)
    return {"data": {"status": "rejected", "proposal_id": proposal_id}, "error": None}


@router.patch(
    "/proposals/{proposal_id}",
    response_model=dict,
    summary="Update an SLO proposal",
    description="Modify the proposed target of a pending SLO proposal before accepting.",
)
async def update_proposal(proposal_id: str, body: UpdateProposalBody) -> dict:
    proposal = await storage.get_slo_proposal(proposal_id)
    if proposal is None:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(
            status_code=400, detail=f"Cannot edit {proposal.status} proposal"
        )

    proposal.proposed_target = body.proposed_target
    # Recalculate headroom
    if proposal.observed_baseline > 0:
        if proposal.slo_type == SloType.AVAILABILITY:
            proposal.headroom_pct = round(
                ((proposal.observed_baseline - body.proposed_target)
                 / proposal.observed_baseline) * 100,
                1,
            )
        else:
            proposal.headroom_pct = round(
                ((body.proposed_target - proposal.observed_baseline)
                 / proposal.observed_baseline) * 100,
                1,
            )
    await storage.save_slo_proposal(proposal)
    return {"data": proposal.model_dump(), "error": None}


@router.post(
    "/proposals/accept-all",
    response_model=dict,
    summary="Accept all pending proposals",
    description="Bulk-accept all pending SLO proposals, creating active SLOs "
    "with initial budgets. Skips duplicate (service, operation, type) combinations.",
)
async def accept_all_proposals() -> dict:
    proposals = await storage.list_slo_proposals("pending")
    created = 0
    skipped = 0
    seen: set[str] = set()

    for proposal in proposals:
        key = f"{proposal.service_name}/{proposal.operation_name}/{proposal.slo_type}"
        if key in seen:
            proposal.status = "approved"
            await storage.save_slo_proposal(proposal)
            skipped += 1
            continue
        seen.add(key)

        slo_id = str(ULID())
        slo = SloDefinition(
            id=slo_id,
            name=f"{proposal.service_name}-{proposal.slo_type}-{proposal.operation_name}",
            service_name=proposal.service_name,
            operation_name=proposal.operation_name,
            slo_type=SloType(proposal.slo_type),
            target=proposal.proposed_target,
            window_days=30,
            created_at=datetime.now(timezone.utc),
            created_by=proposal.agent_id,
        )
        await storage.save_slo(slo)

        budget = SloBudget(
            slo_id=slo_id,
            budget_remaining=1.0,
            burn_rate=0.0,
        )
        await storage.save_slo_budget(budget)

        proposal.status = "approved"
        await storage.save_slo_proposal(proposal)
        created += 1

    return {"data": {"created": created, "skipped_duplicates": skipped}, "error": None}


@router.get(
    "/proposals",
    response_model=SloProposalListResponse,
    summary="List SLO proposals",
    description="Return a paginated list of SLO proposals generated by agents, "
    "optionally filtered by approval status.",
)
async def list_proposals(
    status: str | None = None,
    pagination: PaginationParams = Depends(),
) -> dict:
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
