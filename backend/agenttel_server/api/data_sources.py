"""Data source / ingestion key management endpoints.

Provides CRUD for ingestion API keys that authenticate OTLP push
endpoints.  The raw key is returned only at creation time; subsequent
list calls expose only the prefix for identification.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from ulid import ULID

from agenttel_server.api.response_models import (
    DataSourceCreateResponse,
    DataSourceListResponse,
    DataSourceRevokeResponse,
    DataSourceRotateResponse,
    DataSourceUsageResponse,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.ingest_key import IngestKeyCreate, IngestKeyResponse
from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/data-sources/keys", tags=["data-sources"], response_model=DataSourceCreateResponse)
async def create_ingest_key(body: IngestKeyCreate) -> dict:
    """Create a new ingestion API key.

    The raw key (``at_...``) is returned once in the response.  It is
    never stored -- only its SHA-256 hash is persisted.
    """
    raw_key = f"at_{secrets.token_hex(24)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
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
    """List all ingestion keys (without hashes)."""
    keys = await storage.list_ingest_keys()
    return {"data": keys, "error": None}


@router.get("/api/data-sources/keys/{key_id}/usage", tags=["data-sources"], response_model=DataSourceUsageResponse)
async def get_key_usage(key_id: str) -> dict:
    """Get usage statistics for an ingestion key.

    Returns span/metric/log counts for the last 24h, 7d, and 30d windows.
    """
    usage = await storage.get_ingest_key_usage(key_id)
    if usage is None:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"data": usage, "error": None}


@router.post("/api/data-sources/keys/{key_id}/rotate", tags=["data-sources"], response_model=DataSourceRotateResponse)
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

    # Generate new key
    new_raw = f"at_{secrets.token_hex(24)}"
    new_hash = hashlib.sha256(new_raw.encode()).hexdigest()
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

    # Mark old key as deprecated (soft delete with grace period)
    await storage.deprecate_ingest_key(key_id, grace_hours=24)

    return {
        "data": {
            "new_key_id": new_id,
            "raw_key": new_raw,
            "old_key_id": key_id,
            "old_key_deprecated": True,
            "grace_period_hours": 24,
        },
        "error": None,
    }


@router.delete("/api/data-sources/keys/{key_id}", tags=["data-sources"], response_model=DataSourceRevokeResponse)
async def revoke_ingest_key(key_id: str) -> dict:
    """Revoke an ingestion key."""
    success = await storage.revoke_ingest_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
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
)
async def rotate_ingest_key_alias(key_id: str) -> dict:
    """Alias for /api/data-sources/keys/{key_id}/rotate."""
    return await rotate_ingest_key(key_id)
