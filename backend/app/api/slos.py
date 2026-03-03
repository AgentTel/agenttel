"""SLO management endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.data.storage import storage
from app.models.slo import SloDefinition

router = APIRouter()


@router.get("", response_model=dict)
async def list_slos(service_name: str | None = None) -> dict:
    slos = await storage.list_slos(service_name)
    return {"data": [s.model_dump() for s in slos], "error": None}


@router.post("", response_model=dict)
async def create_slo(slo: SloDefinition) -> dict:
    await storage.save_slo(slo)
    return {"data": slo.model_dump(), "error": None}


@router.get("/{slo_id}/budget", response_model=dict)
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


@router.get("/proposals", response_model=dict)
async def list_proposals(status: str | None = None) -> dict:
    proposals = await storage.list_slo_proposals(status)
    return {"data": [p.model_dump() for p in proposals], "error": None}
