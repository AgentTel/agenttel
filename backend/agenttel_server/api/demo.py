"""Demo API routes — seed data, inject and clear failures, reset."""

from __future__ import annotations

import logging

from fastapi import APIRouter
from pydantic import BaseModel

from agenttel_server.demo.seed import (
    PAYFLOW_OPERATIONS,
    PAYFLOW_SERVICES,
    clear_failure,
    inject_failure,
    reset_demo,
    seed_demo_data,
)

logger = logging.getLogger(__name__)

router = APIRouter()

class InjectRequest(BaseModel):
    failure_type: str


@router.post("/seed", response_model=dict)
async def seed() -> dict:
    """Seed the PayFlow FinTech topology with 24h of AgentTel telemetry."""
    result = await seed_demo_data()
    return {"data": result, "error": None}


@router.post("/inject", response_model=dict)
async def inject(req: InjectRequest) -> dict:
    """Inject a failure scenario into the demo environment.

    Supported types: stripe_timeout, dependency_degradation,
    budget_burn, traffic_spike.
    """
    result = await inject_failure(req.failure_type)
    if "error" in result:
        return {"data": None, "error": result["error"]}
    return {"data": result, "error": None}


@router.post("/clear", response_model=dict)
async def clear() -> dict:
    """Reset all operations to healthy baselines."""
    result = await clear_failure()
    return {"data": result, "error": None}


@router.post("/reset", response_model=dict)
async def reset() -> dict:
    """Full reset — wipe all demo data and return to clean state."""
    result = await reset_demo()
    return {"data": result, "error": None}


@router.get("/topology", response_model=dict)
async def topology() -> dict:
    """Return the PayFlow topology definition for visualization."""
    return {
        "data": {
            "services": {
                name: {"tier": cfg["tier"], "metadata": cfg["metadata"]}
                for name, cfg in PAYFLOW_SERVICES.items()
            },
            "operations": {
                svc: [op["name"] for op in ops]
                for svc, ops in PAYFLOW_OPERATIONS.items()
            },
            "dependencies": {
                svc_name: list(svc_cfg.get("dependencies", {}).keys())
                for svc_name, svc_cfg in PAYFLOW_SERVICES.items()
            },
        },
        "error": None,
    }
