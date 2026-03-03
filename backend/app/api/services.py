"""Service discovery and health endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.data.query import query_engine
from app.data.storage import storage

router = APIRouter()


@router.get("", response_model=dict)
async def list_services() -> dict:
    services = await storage.list_services()
    return {"data": [s.model_dump() for s in services], "error": None}


@router.get("/{service_name}", response_model=dict)
async def get_service(service_name: str) -> dict:
    service = await storage.get_service(service_name)
    if service is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    health = await query_engine.get_service_health(service_name)
    operations = await storage.get_operations(service_name)

    return {
        "data": {
            **service.model_dump(),
            "health": health,
            "operations": [op.model_dump() for op in operations],
        },
        "error": None,
    }
