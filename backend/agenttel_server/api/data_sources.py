"""Data source / ingestion key management endpoints.

Provides CRUD for ingestion API keys that authenticate OTLP push
endpoints.  The raw key is returned only at creation time; subsequent
list calls expose only the prefix for identification.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from ulid import ULID

from agenttel_server.api.response_models import (
    DataSourceCreateResponse,
    DataSourceListResponse,
    DataSourceRevokeResponse,
    DataSourceRotateResponse,
    DataSourceUsageResponse,
)
from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.middleware.ingest_auth import ingest_key_cache
from agenttel_server.models.ingest_key import IngestKeyCreate, IngestKeyResponse
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_keys import is_quickstart_key, key_is_revoked, new_ingest_key

logger = logging.getLogger(__name__)

router = APIRouter()
# A key lets an app send telemetry into the tenant: admins only, as for the first-run key.
_admin = [Depends(require_role(Role.ADMIN))]

# A rotated key keeps working this long, so apps can switch to the new one.
ROTATION_GRACE_HOURS = 24


@router.post("/api/data-sources/keys", tags=["data-sources"], response_model=DataSourceCreateResponse, dependencies=_admin)
async def create_ingest_key(body: IngestKeyCreate) -> dict:
    """Create a new ingestion API key.

    The raw key (``at_...``) is returned once in the response.  It is
    never stored -- only its SHA-256 hash is persisted.
    """
    raw_key, key_hash = new_ingest_key()
    key_id = str(ULID())
    now = datetime.now(timezone.utc).isoformat()

    await storage.save_ingest_key(
        key_id=key_id,
        name=body.name,
        key_hash=key_hash,
        key_prefix=raw_key[:12],
        client_name=body.client_name,
        environment=body.environment,
        rate_limit_rpm=body.rate_limit_rpm,
        created_at=now,
        tenant_id=get_tenant_id(),
    )

    response = IngestKeyResponse(
        id=key_id,
        name=body.name,
        key_prefix=raw_key[:12],
        client_name=body.client_name,
        environment=body.environment,
        rate_limit_rpm=body.rate_limit_rpm,
        created_at=now,
    )

    return {"data": {"key": response.model_dump(), "raw_key": raw_key}, "error": None}


@router.get("/api/data-sources", tags=["data-sources"], response_model=DataSourceListResponse)
async def list_data_sources() -> dict:
    """List all ingestion keys (without hashes).

    ``is_active`` is False once ``revoked_at`` has passed; a rotated key in its
    grace period is still active, with ``revoked_at`` in the future.
    ``for_demo`` marks the key made for the demo's traffic generator at every start.
    """
    keys = await storage.list_ingest_keys()
    return {"data": [{**k, "is_active": not key_is_revoked(k), "for_demo": is_quickstart_key(k)} for k in keys], "error": None}


@router.get("/api/data-sources/keys/{key_id}/usage", tags=["data-sources"], response_model=DataSourceUsageResponse)
async def get_key_usage(key_id: str) -> dict:
    """Usage per ingestion key isn't tracked: ingest counts usage per tenant
    (``ingest_usage``). Answer that plainly rather than invent numbers."""
    raise HTTPException(status_code=501, detail="Per-key usage isn't tracked yet; usage is counted per tenant")


@router.post("/api/data-sources/keys/{key_id}/rotate", tags=["data-sources"], response_model=DataSourceRotateResponse, dependencies=_admin)
async def rotate_ingest_key(key_id: str) -> dict:
    """Rotate an ingestion key.

    Generates a new key, marks the old one as deprecated with a grace period.
    The new raw key is returned once — it is never stored.
    """
    # Verify key exists
    keys = await storage.list_ingest_keys()
    existing = next(
        (k for k in keys if (k.get("id") or k.get("key_id")) == key_id), None
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Key not found")
    if existing.get("revoked_at"):
        raise HTTPException(status_code=409, detail="Key is already revoked or being retired")

    # Generate new key
    new_raw, new_hash = new_ingest_key()
    new_id = str(ULID())
    now = datetime.now(timezone.utc).isoformat()

    await storage.save_ingest_key(
        key_id=new_id,
        name=existing.get("name", "rotated"),
        key_hash=new_hash,
        key_prefix=new_raw[:12],
        client_name=existing.get("client_name", ""),
        environment=existing.get("environment", ""),
        rate_limit_rpm=existing.get("rate_limit_rpm", 600),
        created_at=now,
        tenant_id=get_tenant_id(),
    )

    # The old key keeps working until the grace period ends.
    await storage.deprecate_ingest_key(key_id, grace_hours=ROTATION_GRACE_HOURS)
    ingest_key_cache.clear()

    return {
        "data": {
            "new_key_id": new_id,
            "raw_key": new_raw,
            "old_key_id": key_id,
            "old_key_deprecated": True,
            "grace_period_hours": ROTATION_GRACE_HOURS,
        },
        "error": None,
    }


@router.delete("/api/data-sources/keys/{key_id}", tags=["data-sources"], response_model=DataSourceRevokeResponse, dependencies=_admin)
async def revoke_ingest_key(key_id: str) -> dict:
    """Revoke an ingestion key."""
    success = await storage.revoke_ingest_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
    ingest_key_cache.clear()  # this process at once; other ingest processes within KEY_CACHE_TTL_SEC
    return {"data": {"revoked": True}, "error": None}


# ---------------------------------------------------------------------------
# Alias routes — the frontend calls /api/data-sources/{keyId}/usage and
# /api/data-sources/{keyId}/rotate (without /keys/ prefix).
# ---------------------------------------------------------------------------


@router.get(
    "/api/data-sources/{key_id}/usage",
    tags=["data-sources"],
    response_model=DataSourceUsageResponse,
    summary="Get key usage (alias)",
)
async def get_key_usage_alias(key_id: str) -> dict:
    """Alias for /api/data-sources/keys/{key_id}/usage."""
    return await get_key_usage(key_id)


@router.post(
    "/api/data-sources/{key_id}/rotate",
    tags=["data-sources"],
    response_model=DataSourceRotateResponse,
    summary="Rotate key (alias)",
    dependencies=_admin,
)
async def rotate_ingest_key_alias(key_id: str) -> dict:
    """Alias for /api/data-sources/keys/{key_id}/rotate."""
    return await rotate_ingest_key(key_id)
