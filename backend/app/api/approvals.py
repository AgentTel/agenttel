"""Approval workflow endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.core.approval import approval_workflow
from app.models.approval import ApprovalDecision

router = APIRouter()


@router.get("", response_model=dict)
async def list_approvals(pending_only: bool = True) -> dict:
    if pending_only:
        approvals = await approval_workflow.list_pending()
    else:
        approvals = await approval_workflow.list_all()
    return {"data": [a.model_dump() for a in approvals], "error": None}


@router.post("/{request_id}", response_model=dict)
async def resolve_approval(request_id: str, decision: ApprovalDecision) -> dict:
    result = await approval_workflow.resolve(request_id, decision)
    if result is None:
        raise HTTPException(status_code=404, detail=f"Approval {request_id} not found")
    return {"data": result.model_dump(), "error": None}
