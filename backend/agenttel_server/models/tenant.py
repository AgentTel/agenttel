"""Tenant model for multi-tenancy."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

# tenants.rate_limit_rpm is an INTEGER column.
MAX_RATE_LIMIT_RPM = 2**31 - 1


class Tenant(BaseModel):
    """Tenant record stored in the database."""

    id: str
    name: str
    slug: str
    # Requests a minute for the tenant's signed-in users together; 0 = no limit; None = TENANT_RATE_LIMIT_RPM.
    rate_limit_rpm: int | None = None
    is_active: bool = True
    created_at: str
    updated_at: str | None = None


class TenantCreate(BaseModel):
    """Request body for creating a tenant. Any other key is a 422: its rate limit has its own route."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=100)
    slug: str = Field(min_length=2, max_length=50, pattern=r"^[a-z0-9-]+$")


class TenantRateLimit(BaseModel):
    """Body of PATCH /api/admin/tenants/{tenant_id}/rate-limit."""

    model_config = ConfigDict(extra="forbid")

    rate_limit_rpm: int | None = Field(
        ...,
        strict=True,
        ge=0,
        le=MAX_RATE_LIMIT_RPM,
        description=(
            "Requests a minute for the tenant's signed-in users together; 0 = no limit; "
            "null = the install's TENANT_RATE_LIMIT_RPM."
        ),
    )
