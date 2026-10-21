"""Task queue API endpoints for submitting and monitoring background tasks."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from agenttel_server.auth.dependencies import require_operator
from agenttel_server.core.task_queue import task_queue

router = APIRouter()


# ------------------------------------------------------------------
# Request / response bodies
# ------------------------------------------------------------------


class SubmitTaskBody(BaseModel):
    task_type: str
    params: dict = Field(default_factory=dict)


# ------------------------------------------------------------------
# Endpoints
# ------------------------------------------------------------------


@router.post(
    "",
    response_model=dict,
    dependencies=[Depends(require_operator)],
    summary="Submit a background task",
    description="Submit a new background task for asynchronous processing. "
    "Returns immediately with the task record including its ID for polling.",
)
async def submit_task(body: SubmitTaskBody) -> dict:
    """Submit a new background task. Returns immediately with the task record."""
    record = await task_queue.submit(task_type=body.task_type, params=body.params)
    return {"data": record.model_dump()}


@router.get(
    "",
    response_model=dict,
    summary="List background tasks",
    description="List background tasks with optional filtering by status and task type.",
)
async def list_tasks(
    status: str | None = Query(default=None),
    task_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict:
    """List tasks with optional status and task_type filters."""
    tasks = await task_queue.list_tasks(status=status, task_type=task_type, limit=limit)
    return {"data": [t.model_dump() for t in tasks]}


@router.get(
    "/{task_id}",
    response_model=dict,
    summary="Get task details",
    description="Get details and progress for a single background task.",
)
async def get_task(task_id: str) -> dict:
    """Get details and progress for a single task."""
    record = await task_queue.get_task(task_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
    return {"data": record.model_dump()}


@router.delete(
    "/{task_id}",
    response_model=dict,
    dependencies=[Depends(require_operator)],
    summary="Cancel a background task",
    description="Cancel a pending or running task. Returns 409 if the task "
    "cannot be cancelled due to its current status.",
)
async def cancel_task(task_id: str) -> dict:
    """Cancel a pending or running task."""
    cancelled = await task_queue.cancel_task(task_id)
    if not cancelled:
        record = await task_queue.get_task(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found")
        raise HTTPException(
            status_code=409,
            detail=f"Task {task_id} cannot be cancelled (status={record.status.value})",
        )
    return {"data": {"cancelled": task_id}}
