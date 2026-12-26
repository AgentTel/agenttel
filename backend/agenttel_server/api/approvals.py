"""Approval workflow endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from agenttel_server.api.schemas import ApprovalDetailEnvelope, ApprovalListResponse
from agenttel_server.api.shown_to import approval_shown_to
from agenttel_server.auth.dependencies import ensure_can_approve, get_current_user, require_operator
from agenttel_server.auth.models import UserResponse
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.pagination import PaginatedResponse, PaginationMeta, PaginationParams

router = APIRouter()


@router.get(
    "",
    response_model=ApprovalListResponse,
    summary="List approval requests",
    description="Return a paginated list of approval requests. By default only "
    "pending approvals are shown. Supports filtering by status and risk level. A call to an external "
    "MCP server's tool shows its argument values, redacted, to the person who asked, operators and "
    "admins; anyone else sees only the arguments' names.",
)
async def list_approvals(
    status: str | None = None,
    risk_level: str | None = None,
    pending_only: bool = True,
    pagination: PaginationParams = Depends(),
    user: UserResponse = Depends(get_current_user),
) -> dict:
    # Backward compat: if no explicit status filter and pending_only is True,
    # default to showing only pending approvals.
    from agenttel_server.platform.approval import close_external_calls

    await close_external_calls()  # a call to an external tool that waited too long is listed as expired
    effective_status = status
    if effective_status is None and pending_only:
        effective_status = "pending"

    total = await storage.count_approvals(status=effective_status, risk_level=risk_level)
    approvals = await storage.list_approvals(
        effective_status,
        risk_level=risk_level,
        limit=pagination.limit,
        offset=pagination.offset,
        sort_by=pagination.sort_by,
        sort_order=pagination.sort_order,
    )
    return PaginatedResponse(
        data=[approval_shown_to(a.model_dump(), user) for a in approvals],
        meta=PaginationMeta(
            total=total,
            limit=pagination.limit,
            offset=pagination.offset,
            has_more=(pagination.offset + pagination.limit) < total,
        ),
    ).model_dump()


@router.post(
    "/{request_id}",
    response_model=ApprovalDetailEnvelope,
    summary="Resolve an approval request",
    description="Approve or reject a pending approval request. Approving runs the "
    "action once; the response's execution_status says whether it ran. A request "
    "that was already resolved returns 409. Operator or admin, and an action with "
    "approver_role admin takes an admin to approve, and an operator to reject.",
)
async def resolve_approval(
    request_id: str, decision: ApprovalDecision, user: UserResponse = Depends(require_operator),
) -> dict:
    from agenttel_server.core.approval import approval_workflow
    from agenttel_server.platform.approval import ApprovalAlreadyResolvedError

    # Who decided is the signed-in user, not whatever the request body says.
    decision = decision.model_copy(update={"decided_by": user.username})
    if decision.approved:
        request = await storage.get_approval(request_id)
        if request is not None:
            ensure_can_approve(user, request.approver_role)
    try:
        result = await approval_workflow.resolve(request_id, decision)
    except ApprovalAlreadyResolvedError as exc:
        raise HTTPException(status_code=409, detail=f"Already {exc.request.status.value}") from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"Approval {request_id} not found")
    return {"data": approval_shown_to(result.model_dump(), user), "error": None}
