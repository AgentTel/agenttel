"""Demo API routes — seed data, inject and clear failures, reset."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.demo.seed import (
    PAYFLOW_OPERATIONS,
    PAYFLOW_SERVICES,
    clear_failure,
    inject_failure,
    reset_demo,
    seed_demo_data,
)
from agenttel_server.platform.audit import audit_logger

logger = logging.getLogger(__name__)

router = APIRouter()
# Seeding, injecting failures and wiping data change the tenant's data: admins only, and each is audited
_admin = require_role(Role.ADMIN)


async def _audit(user: UserResponse, action_type: str, description: str, data: dict | None = None) -> None:
    await audit_logger.log_action(
        agent_id="demo", action_type=action_type, description=f"{description} by {user.username}",
        input_data=data or {}, person=user.username,
    )

class InjectRequest(BaseModel):
    failure_type: str


@router.post("/seed", response_model=dict)
async def seed(user: UserResponse = Depends(_admin)) -> dict:
    """Seed the PayFlow FinTech topology with 24h of AgentTel telemetry."""
    result = await seed_demo_data()
    await _audit(user, "demo_seed", "Demo data seeded")
    return {"data": result, "error": None}


@router.post("/inject", response_model=dict)
async def inject(req: InjectRequest, user: UserResponse = Depends(_admin)) -> dict:
    """Inject a failure scenario into the demo environment.

    Supported types: stripe_timeout, dependency_degradation,
    budget_burn, traffic_spike.
    """
    result = await inject_failure(req.failure_type)
    if "error" in result:
        return {"data": None, "error": result["error"]}
    await _audit(user, "demo_inject_failure", f"Demo failure {req.failure_type} injected", {"failure_type": req.failure_type})
    return {"data": result, "error": None}


@router.post("/clear", response_model=dict)
async def clear(user: UserResponse = Depends(_admin)) -> dict:
    """Reset all operations to healthy baselines."""
    result = await clear_failure()
    await _audit(user, "demo_clear_failure", "Demo failures cleared")
    return {"data": result, "error": None}


@router.post("/reset", response_model=dict)
async def reset(user: UserResponse = Depends(_admin)) -> dict:
    """Full reset: wipe the tenant's demo data, its audit log kept, and record who did it there."""
    result = await reset_demo()
    await _audit(user, "demo_reset", "Demo data reset", {"tables_cleared": result["tables_cleared"]})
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
