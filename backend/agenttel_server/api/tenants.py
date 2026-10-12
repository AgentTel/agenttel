"""Tenant management endpoints."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from ulid import ULID

from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.data.storage import storage
from agenttel_server.models.tenant import TenantCreate

router = APIRouter()


@router.post("", status_code=201, summary="Create a new tenant")
async def create_tenant(
    body: TenantCreate,
    _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    # Check slug uniqueness
    existing = await storage.list_tenants()
    for t in existing:
        if t.get("slug") == body.slug:
            raise HTTPException(status_code=409, detail=f"Tenant slug '{body.slug}' already exists")

    tenant_id = str(ULID())
    now = datetime.now(timezone.utc).isoformat()
    await storage.save_tenant(
        tenant_id=tenant_id,
        name=body.name,
        slug=body.slug,
        plan=body.plan.value,
        created_at=now,
    )
    return {
        "data": {
            "id": tenant_id,
            "name": body.name,
            "slug": body.slug,
            "plan": body.plan.value,
            "is_active": True,
            "created_at": now,
        },
        "error": None,
    }


@router.get("", summary="List all tenants")
async def list_tenants(
    _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    tenants = await storage.list_tenants()
    return {"data": tenants, "error": None}


@router.get("/{tenant_id}", summary="Get tenant details")
async def get_tenant(
    tenant_id: str,
    _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    tenant = await storage.get_tenant(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return {"data": tenant, "error": None}


@router.patch("/{tenant_id}", summary="Update tenant")
async def update_tenant(
    tenant_id: str,
    body: dict,
    _user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    tenant = await storage.get_tenant(tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")

    await storage.save_tenant(
        tenant_id=tenant_id,
        name=body.get("name", tenant["name"]),
        slug=body.get("slug", tenant["slug"]),
        plan=body.get("plan", tenant["plan"]),
        created_at=tenant["created_at"],
    )
    updated = await storage.get_tenant(tenant_id)
    return {"data": updated, "error": None}
