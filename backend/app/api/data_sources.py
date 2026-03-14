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

from app.data.storage import storage
from app.models.ingest_key import IngestKeyCreate, IngestKeyResponse
from app.platform.context import get_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/api/data-sources/keys", tags=["data-sources"])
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


@router.get("/api/data-sources", tags=["data-sources"])
async def list_data_sources() -> dict:
    """List all ingestion keys (without hashes)."""
    keys = await storage.list_ingest_keys()
    return {"data": keys, "error": None}


@router.delete("/api/data-sources/keys/{key_id}", tags=["data-sources"])
async def revoke_ingest_key(key_id: str) -> dict:
    """Revoke an ingestion key."""
    success = await storage.revoke_ingest_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="Key not found")
    return {"data": {"revoked": True}, "error": None}
