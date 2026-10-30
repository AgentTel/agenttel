"""Ingestion API key model for client authentication."""

from __future__ import annotations

from pydantic import BaseModel, Field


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
    last_used_at: str | None = None  # written by ingest at most once a minute


class IngestKeyCreate(BaseModel):
    """Request body when creating a new ingestion API key."""

    name: str
    client_name: str = ""
    environment: str = ""
    rate_limit_rpm: int = Field(10000, ge=0, le=2**31 - 1)  # an INTEGER column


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
    last_used_at: str | None = None


class FirstAppKey(BaseModel):
    """The ingest key a new install hands out on the first run (``/api/onboarding/first-app-key``).

    ``raw_key`` is shown only to admins, and only until the key's first span arrives
    or 24 hours after it was made, whichever comes first (``revealable_until``).
    Never in a read-only demo.
    """

    id: str
    name: str
    key_prefix: str
    raw_key: str | None = None
    revealable_until: str | None = None
    last_used_at: str | None = None
    otlp_endpoint: str = ""
