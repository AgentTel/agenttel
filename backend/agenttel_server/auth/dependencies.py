"""FastAPI authentication dependencies.

Provides ``get_current_user`` and ``require_role`` for use as route
dependencies.  Supports three modes:

1. **JWT Bearer token** — ``Authorization: Bearer <token>``
2. **API key** — ``X-API-Key: at_...``
3. **Auth disabled** — when ``settings.auth_enabled`` is ``False``, every
   request is treated as the default admin user (convenient for local dev).

In a read-only demo (``settings.read_only_demo``), a request without credentials
is the demo viewer: a viewer of the install's own tenant, never an admin.

A user whose role can't do something gets ``ForbiddenRole``: 403 forbidden_role.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agenttel_server.auth.errors import ForbiddenRole
from agenttel_server.auth.jwt import JWTError, JWTManager
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.platform import tenant_status
from agenttel_server.platform.context import PLATFORM_TENANT, set_tenant_id

logger = logging.getLogger(__name__)

security = HTTPBearer(auto_error=False)

DEMO_VIEWER_ID = "demo-viewer"

# Requests this process may have in hand that hash or check a password, the ones whose hash is running included.
# At four hashes at once on two cores the last of fifty waits about five seconds.
MAX_PASSWORD_REQUESTS = 50
PASSWORDS_BUSY = "The server is busy. Try again in a few seconds."
_password_requests = 0


@contextlib.asynccontextmanager
async def password_place() -> AsyncIterator[None]:
    """A place to hash or check a password in: 503 when MAX_PASSWORD_REQUESTS are in hand already.

    Each takes a quarter of a second or more of CPU and stays in memory while it waits, and anyone can send
    them, so without an end to the queue a flood of sign-ins fills the memory. Whether there's a place
    doesn't depend on who is signing in, so the answer is the same whether or not the user exists. Sign-in
    takes one only for the password check, once its client has a check slot and the attempt is counted
    and let through (auth/login_failures.py); an attempt refused for want of a place is taken back.
    """
    global _password_requests
    if _password_requests >= MAX_PASSWORD_REQUESTS:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=PASSWORDS_BUSY, headers={"Retry-After": "5"},
        )
    _password_requests += 1
    try:
        yield
    finally:
        _password_requests -= 1


async def password_turn() -> AsyncIterator[None]:
    """``password_place`` as a route dependency, held until the route is done. The body has been read by
    then: one still arriving doesn't take a place."""
    async with password_place():
        yield


def demo_viewer() -> UserResponse:
    """A read-only demo's visitor without credentials. Not a row in ``users``."""
    return UserResponse(
        id=DEMO_VIEWER_ID,
        username=DEMO_VIEWER_ID,
        email="demo-viewer@localhost",
        role=Role.VIEWER,
        tenant_id=PLATFORM_TENANT,
        created_at=datetime.now(timezone.utc).isoformat(),
    )


def _get_jwt_manager() -> JWTManager:
    """Lazy-build the JWTManager from current settings."""
    from agenttel_server.config import settings

    return JWTManager(
        secret_key=settings.jwt_secret_key,
        access_token_expire_minutes=settings.jwt_expire_minutes,
    )


def tenant_of_token(token: str) -> str | None:
    """The tenant of a login token this server signed and that hasn't expired; None for any other.

    Only for which tenant's rate limit counts a request (middleware/rate_limit_tenant.py): it reads
    no user, so it never decides who may do what.
    """
    from agenttel_server.config import settings

    if not settings.jwt_secret_key:  # before startup loads or generates it, this server signed nothing
        return None
    try:
        tid = _get_jwt_manager().verify_token(token).get("tid")
    except Exception:
        logger.debug("Not a login token this server signed", exc_info=True)
        return None
    return tid if isinstance(tid, str) and tid else None


TENANT_SUSPENDED = "This tenant is suspended. Ask the install's admin to resume it."


async def refuse_a_suspended_tenant(tenant_id: str) -> None:
    """403 while the tenant is suspended (platform/tenant_status.py)."""
    if await tenant_status.is_suspended(tenant_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=TENANT_SUSPENDED)


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    x_api_key: str | None = Header(None),
) -> UserResponse:
    """Extract the authenticated user from a JWT token or API key.

    Resolution order:
    1. Bearer token (JWT)
    2. ``X-API-Key`` header
    3. If ``auth_enabled`` is ``False``, return a synthetic admin user.
    4. Neither, in a read-only demo: the demo viewer.
    """
    from agenttel_server.config import settings

    # ------------------------------------------------------------------
    # Auth disabled — dev/test convenience
    # ------------------------------------------------------------------
    if not settings.auth_enabled:
        # If a tenant_id is already set by upstream middleware
        # (TenantContextMiddleware reads X-Test-Tenant when auth is
        # disabled), respect it. Otherwise default to "default".
        from agenttel_server.platform.context import _tenant_id_var
        existing = _tenant_id_var.get()
        tenant_id = existing if existing else "default"
        if not existing:
            set_tenant_id(tenant_id)
        return UserResponse(
            id="system",
            username="admin",
            email="admin@localhost",
            role=Role.ADMIN,
            tenant_id=tenant_id,
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    # ------------------------------------------------------------------
    # JWT Bearer token
    # ------------------------------------------------------------------
    if credentials:
        jwt_mgr = _get_jwt_manager()
        try:
            payload = jwt_mgr.verify_token(credentials.credentials)
            user_id = payload.get("sub")
            if not isinstance(user_id, str) or not user_id:  # signed with this key, yet names no user
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired token",
                )
            user = await auth_storage.get_user_by_id(user_id)
            if not user:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User not found",
                )
            if not user.is_active:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="User account is deactivated",
                )
            if payload.get("ver", 0) != user.token_version:  # signed before a password change or reset
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="This sign-in ended when the password changed: sign in again",
                )
            await refuse_a_suspended_tenant(user.tenant_id)
            set_tenant_id(user.tenant_id)
            return user
        except JWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
            ) from exc

    # ------------------------------------------------------------------
    # API Key
    # ------------------------------------------------------------------
    if x_api_key:
        key_hash = JWTManager.hash_api_key(x_api_key)
        user = await auth_storage.get_user_by_api_key_hash(key_hash)
        if not user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid API key",
            )
        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="User account is deactivated",
            )
        await refuse_a_suspended_tenant(user.tenant_id)
        set_tenant_id(user.tenant_id)
        return user

    # ------------------------------------------------------------------
    # No credentials supplied
    # ------------------------------------------------------------------
    if settings.read_only_demo:
        set_tenant_id(PLATFORM_TENANT)
        return demo_viewer()
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required",
    )


def caller_is_a_key(credentials: HTTPAuthorizationCredentials | None, x_api_key: str | None) -> bool:
    """get_current_user reads a bearer token first, so only without one is the caller a key.
    With auth off it reads neither, so nobody is."""
    from agenttel_server.config import settings

    return settings.auth_enabled and bool(x_api_key) and not credentials


def require_role(*roles: Role):
    """Dependency factory that enforces role-based access control.

    Usage::

        @router.get("/admin-only")
        async def admin_only(user=Depends(require_role(Role.ADMIN))):
            ...
    """

    async def check_role(
        user: UserResponse = Depends(get_current_user),
    ) -> UserResponse:
        if user.role not in roles:
            raise ForbiddenRole(f"Requires role: {', '.join(r.value for r in roles)}")
        return user

    return check_role


def ensure_can_approve(user: UserResponse, approver_role: str) -> None:
    """Approving takes the role the action needs directly. An admin can approve what they asked for: an install can be one person."""
    if approver_role == Role.ADMIN.value and user.role != Role.ADMIN:
        raise ForbiddenRole("Only an admin can approve this action")


# Agent controls (start, stop, settings, dry runs, freezes): operators and admins.
require_operator = require_role(Role.OPERATOR, Role.ADMIN)


def is_platform_admin(user: UserResponse) -> bool:
    """An admin of the install's own tenant: the operator, not a tenant's admin."""
    return user.role == Role.ADMIN and user.tenant_id == PLATFORM_TENANT


async def require_platform_admin(
    user: UserResponse = Depends(get_current_user),
) -> UserResponse:
    """An admin of the install's own tenant: the operator, not a tenant's admin.

    Listing tenants, suspending them and setting their rate limits affects everyone on the server.
    On a single-tenant install the one admin qualifies; tenants created by sign-up never do.
    """
    if not is_platform_admin(user):
        raise ForbiddenRole("Requires role: platform admin")
    return user
