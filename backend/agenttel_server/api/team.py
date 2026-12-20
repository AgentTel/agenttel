"""Team: who can sign in to a tenant, and an admin managing them.

This is how teammates join an install, where public sign-up is off by default
(SIGNUP_ENABLED): the admin adds them here and hands over a one-time password.
Everyone signed in sees their own tenant's team, as Settings shows every
section; only an admin adds or deactivates a teammate. No route reaches outside
the caller's tenant.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from agenttel_server.auth.dependencies import (
    DEMO_VIEWER_ID,
    caller_is_a_key,
    get_current_user,
    password_turn,
    require_role,
    security,
)
from agenttel_server.auth.errors import ForbiddenRole
from agenttel_server.auth.models import Email, Role, UserCreate, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.platform.secrets_bootstrap import generate_password
from agenttel_server.ws.events import event_bus

# No router-wide role: the list is for every role, and each write asks for an admin.
router = APIRouter()


class TeammateCreate(BaseModel):
    username: str = Field(min_length=3, max_length=50)
    email: Email
    role: Role = Role.VIEWER


class TeammateSummary(BaseModel):
    """A teammate as a viewer or operator sees them: what the Team table shows.

    A list of fields to show, not of fields to hide, so a field added to
    UserResponse later reaches non-admins only when it is added here too.
    """

    id: str
    username: str
    email: str
    role: Role
    is_active: bool


@router.get("/users")
async def list_teammates(user: UserResponse = Depends(get_current_user)) -> dict:
    """The caller's tenant's users. Admins get each whole; other roles a summary.

    A read-only demo's anonymous visitor isn't a teammate: the team's names and
    emails stay private (the demo hides Team).
    """
    if user.id == DEMO_VIEWER_ID:
        raise ForbiddenRole("Requires a signed-in account")
    users = await auth_storage.list_users(user.tenant_id)
    if user.role == Role.ADMIN:
        data = [u.model_dump() for u in users]
    else:
        data = [TeammateSummary.model_validate(u, from_attributes=True).model_dump() for u in users]
    return {"data": data, "error": None}


@router.post(
    "/users", status_code=status.HTTP_201_CREATED, dependencies=[Depends(password_turn, scope="function")],
)
async def add_teammate(
    body: TeammateCreate,
    admin: UserResponse = Depends(require_role(Role.ADMIN)),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
) -> dict:
    """Add a user to the admin's tenant with a generated password, returned once.

    Only a person signed in can: someone a leaked key added could sign in and make a key that
    outlives the one that added them.
    """
    if caller_is_a_key(credentials, x_api_key):
        raise ForbiddenRole("Sign in to add a user: a key can't")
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
    """Stop a user signing in. Their tokens and API keys stop working at once, and an open socket closes: this doesn't wait for their client to answer."""
    if user_id == admin.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can't deactivate yourself")
    if not await auth_storage.deactivate_user(user_id, admin.tenant_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    event_bus.close_user(user_id)
    return {"data": {"deactivated": True}, "error": None}
