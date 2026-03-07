"""Ingestion API key model for client authentication."""

from __future__ import annotations

from pydantic import BaseModel


class IngestKey(BaseModel):
    """Full ingestion key record (stored in DB)."""

    id: str
    name: str
    tenant_id: str = "default"
    key_hash: str
    key_prefix: str
    client_name: str = ""
    environment: str = ""
    rate_limit_rpm: int = 10000
    created_at: str
    revoked_at: str | None = None


class IngestKeyCreate(BaseModel):
    """Request body when creating a new ingestion API key."""

    name: str
    client_name: str = ""
    environment: str = ""
    rate_limit_rpm: int = 10000


class IngestKeyResponse(BaseModel):
    """Public-facing key info returned by list/create (no hash)."""

    id: str
    name: str
    tenant_id: str = "default"
    key_prefix: str
    client_name: str
    environment: str
    rate_limit_rpm: int
    created_at: str
    revoked_at: str | None = None
