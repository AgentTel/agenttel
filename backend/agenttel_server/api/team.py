"""Team: an admin manages the users of their own tenant.

This is how teammates join a self-hosted install, where public sign-up is off
(SIGNUP_ENABLED): the admin adds them here and hands over a one-time password.
Every route is admin-only and never reaches outside the admin's tenant.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role, UserCreate, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.platform.secrets_bootstrap import generate_password

router = APIRouter(dependencies=[Depends(require_role(Role.ADMIN))])


class TeammateCreate(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    email: str = Field(min_length=3, max_length=254)
    role: Role = Role.VIEWER


@router.get("/users")
async def list_teammates(admin: UserResponse = Depends(require_role(Role.ADMIN))) -> dict:
    users = await auth_storage.list_users(admin.tenant_id)
    return {"data": [u.model_dump() for u in users], "error": None}


@router.post("/users", status_code=status.HTTP_201_CREATED)
async def add_teammate(
    body: TeammateCreate,
    admin: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    """Add a user to the admin's tenant with a generated password, returned once."""
    password = generate_password()
    try:
        user = await auth_storage.create_user(UserCreate(
            username=body.username, email=body.email, role=body.role,
            password=password, tenant_id=admin.tenant_id,
        ))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Username '{body.username}' or email '{body.email}' is already taken",
        ) from exc
    return {"data": {"user": user.model_dump(), "password": password}, "error": None}


@router.post("/users/{user_id}/deactivate")
async def deactivate_teammate(
    user_id: str,
    admin: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    """Stop a user signing in. Their tokens and API keys stop working at once."""
    if user_id == admin.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can't deactivate yourself")
    if not await auth_storage.deactivate_user(user_id, admin.tenant_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return {"data": {"deactivated": True}, "error": None}
