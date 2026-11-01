"""Authentication and authorization models."""

from __future__ import annotations

from enum import Enum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field

MAX_PASSWORD_BYTES = 72  # all bcrypt reads, and it refuses more


def _fits_bcrypt(password: str) -> str:
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError(f"a password can be at most {MAX_PASSWORD_BYTES} bytes")
    return password


# A password someone sets. One presented to log in isn't held to this: it is just wrong.
NewPassword = Annotated[str, Field(min_length=8), AfterValidator(_fits_bcrypt)]


class Role(str, Enum):
    ADMIN = "admin"  # Full access: manage users, agents, policies
    OPERATOR = "operator"  # Manage agents, approve actions, resolve incidents
    VIEWER = "viewer"  # Read-only access to dashboards and data


# A higher role can do everything a lower one can.
ROLE_RANK: dict[Role, int] = {Role.VIEWER: 0, Role.OPERATOR: 1, Role.ADMIN: 2}


class UserCreate(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    password: NewPassword
    email: str
    role: Role = Role.VIEWER
    tenant_id: str = "default"


class UserResponse(BaseModel):
    id: str
    username: str
    email: str
    role: Role
    tenant_id: str = "default"
    created_at: str
    is_active: bool = True


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int  # seconds


class LoginRequest(BaseModel):
    username: str
    password: str


class SignupRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    email: str
    password: NewPassword
    company_name: str = Field(min_length=2, max_length=100)
    org_slug: str | None = None


class APIKeyCreate(BaseModel):
    name: str
    role: Role = Role.VIEWER


class APIKeyResponse(BaseModel):
    id: str
    name: str
    key_prefix: str  # First 8 chars for identification
    role: Role
    created_at: str
    last_used: str | None = None
