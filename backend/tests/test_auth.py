"""Comprehensive tests for JWT authentication and RBAC.

Covers:
- User registration (admin-only)
- Login with JWT token issuance
- Token verification (valid, expired, invalid)
- API key authentication (X-API-Key header)
- Role-based access control (admin, operator, viewer)
- API key CRUD
- Auth-disabled mode (dev convenience)
- Default admin user bootstrap
- Password hashing roundtrip
- JWT create/verify roundtrip
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.api.auth import router as auth_router
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app

# Register the auth router on the shared app instance (main.py doesn't
# include it yet — the integrator will wire it later).  We guard against
# double-registration so importing this module multiple times is safe.
_AUTH_PREFIX = "/api/auth"
# FastAPI's `app.routes` mixes APIRoute entries (have `.path`) with
# `_IncludedRouter` entries (don't) once sub-routers are mounted. Newer
# FastAPI releases surface the latter, breaking this import-time guard.
# Tolerate both so the check works across versions.
if not any(getattr(r, "path", "").startswith(_AUTH_PREFIX) for r in app.routes):
    app.include_router(auth_router, prefix=_AUTH_PREFIX, tags=["auth"])


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def enable_auth():
    """Temporarily enable authentication for a test."""
    from agenttel_server.config import settings

    original = settings.auth_enabled
    settings.auth_enabled = True
    yield
    settings.auth_enabled = original


@pytest.fixture
def jwt_manager() -> JWTManager:
    from agenttel_server.config import settings

    return JWTManager(
        secret_key=settings.jwt_secret_key,
        access_token_expire_minutes=settings.jwt_expire_minutes,
    )


@pytest.fixture
async def auth_client(setup_storage):
    """Async client with auth storage initialized on the same in-memory DB."""
    await auth_storage.initialize(storage.db)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac


@pytest.fixture
async def admin_token(auth_client: AsyncClient, enable_auth) -> str:
    """Login as the default admin and return a valid JWT token."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": settings.default_admin_password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def viewer_token(auth_client: AsyncClient, admin_token: str, enable_auth) -> str:
    """Register a viewer user and return their JWT token."""
    # Admin creates a viewer
    await auth_client.post(
        "/api/auth/register",
        json={
            "username": "viewer1",
            "password": "viewerpass123",
            "email": "viewer@test.com",
            "role": "viewer",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    # Login as viewer
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "viewer1", "password": "viewerpass123"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest.fixture
async def operator_token(auth_client: AsyncClient, admin_token: str, enable_auth) -> str:
    """Register an operator user and return their JWT token."""
    await auth_client.post(
        "/api/auth/register",
        json={
            "username": "operator1",
            "password": "operatorpass123",
            "email": "operator@test.com",
            "role": "operator",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "operator1", "password": "operatorpass123"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


# ---------------------------------------------------------------------------
# Unit tests — password hashing
# ---------------------------------------------------------------------------


class TestPasswordHashing:
    def test_hash_and_verify_roundtrip(self):
        password = "my-secure-password-123"
        hashed = JWTManager.hash_password(password)
        assert JWTManager.verify_password(password, hashed)

    def test_wrong_password_rejected(self):
        hashed = JWTManager.hash_password("correct-password")
        assert not JWTManager.verify_password("wrong-password", hashed)

    def test_different_hashes_for_same_password(self):
        """Salt ensures different hashes each time."""
        h1 = JWTManager.hash_password("same-password")
        h2 = JWTManager.hash_password("same-password")
        assert h1 != h2

    def test_hash_format(self):
        hashed = JWTManager.hash_password("test1234")
        assert hashed.startswith("$2b$12$")  # bcrypt with cost factor 12

    def test_legacy_sha256_migration(self):
        """Verify legacy SHA-256 hashes still verify correctly."""
        import hashlib
        salt = "a" * 32
        legacy_hash = f"{salt}:{hashlib.sha256(f'{salt}mypassword'.encode()).hexdigest()}"
        assert JWTManager.verify_password("mypassword", legacy_hash)
        assert not JWTManager.verify_password("wrong", legacy_hash)


# ---------------------------------------------------------------------------
# Unit tests — JWT token
# ---------------------------------------------------------------------------


class TestJWTToken:
    def test_create_and_verify_roundtrip(self, jwt_manager: JWTManager):
        token = jwt_manager.create_access_token("user-123", "testuser", "admin")
        payload = jwt_manager.verify_token(token)
        assert payload["sub"] == "user-123"
        assert payload["username"] == "testuser"
        assert payload["role"] == "admin"

    def test_expired_token_rejected(self, jwt_manager: JWTManager):
        from agenttel_server.auth.jwt import JWTError

        token = jwt_manager.create_expired_token("user-123", "testuser", "admin")
        with pytest.raises(JWTError):
            jwt_manager.verify_token(token)

    def test_invalid_token_rejected(self, jwt_manager: JWTManager):
        from agenttel_server.auth.jwt import JWTError

        with pytest.raises(JWTError):
            jwt_manager.verify_token("not-a-valid-token")

    def test_wrong_secret_rejected(self, jwt_manager: JWTManager):
        from agenttel_server.auth.jwt import JWTError

        token = jwt_manager.create_access_token("user-123", "testuser", "admin")
        other_mgr = JWTManager(secret_key="a-different-secret-for-this-test-only-0000")
        with pytest.raises(JWTError):
            other_mgr.verify_token(token)


# ---------------------------------------------------------------------------
# Unit tests — API key generation
# ---------------------------------------------------------------------------


class TestAPIKey:
    def test_generate_api_key_format(self):
        key = JWTManager.generate_api_key()
        assert key.startswith("at_")
        assert len(key) > 20

    def test_hash_api_key_deterministic(self):
        key = "at_test_key_12345"
        h1 = JWTManager.hash_api_key(key)
        h2 = JWTManager.hash_api_key(key)
        assert h1 == h2

    def test_hash_api_key_different_keys(self):
        h1 = JWTManager.hash_api_key("at_key1")
        h2 = JWTManager.hash_api_key("at_key2")
        assert h1 != h2


# ---------------------------------------------------------------------------
# Integration tests — default admin bootstrap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_admin_created_on_startup(auth_client: AsyncClient, enable_auth):
    """The default admin user should be auto-created when auth storage initializes."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": settings.default_admin_password},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["token_type"] == "bearer"
    assert data["access_token"]
    assert data["expires_in"] > 0


# ---------------------------------------------------------------------------
# Integration tests — registration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_user_as_admin(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Admin can register new users."""
    resp = await auth_client.post(
        "/api/auth/register",
        json={
            "username": "newuser",
            "password": "newuserpass123",
            "email": "new@test.com",
            "role": "viewer",
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["username"] == "newuser"
    assert data["role"] == "viewer"
    assert data["is_active"] is True


@pytest.mark.asyncio
async def test_register_duplicate_username_409(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Registering a duplicate username returns 409 Conflict."""
    payload = {
        "username": "dupuser",
        "password": "password1234",
        "email": "dup1@test.com",
        "role": "viewer",
    }
    resp1 = await auth_client.post(
        "/api/auth/register",
        json=payload,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp1.status_code == 201

    payload["email"] = "dup2@test.com"  # different email, same username
    resp2 = await auth_client.post(
        "/api/auth/register",
        json=payload,
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp2.status_code == 409


# ---------------------------------------------------------------------------
# Integration tests — login
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_valid_credentials(auth_client: AsyncClient, enable_auth):
    """Valid credentials produce a JWT token."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": settings.default_admin_password},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_login_wrong_password_401(auth_client: AsyncClient, enable_auth):
    """Wrong password returns 401."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "wrongpassword"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_login_nonexistent_user_401(auth_client: AsyncClient, enable_auth):
    """Non-existent user returns 401."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "nosuchuser", "password": "whatever123"},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Integration tests — /me endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_me_with_valid_token(auth_client: AsyncClient, admin_token: str, enable_auth):
    """GET /me with a valid JWT token returns the user."""
    resp = await auth_client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["username"] == "admin"
    assert data["role"] == "admin"


@pytest.mark.asyncio
async def test_get_me_with_expired_token_401(auth_client: AsyncClient, jwt_manager: JWTManager, enable_auth):
    """GET /me with an expired token returns 401."""
    expired_token = jwt_manager.create_expired_token("fake-id", "admin", "admin")
    resp = await auth_client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {expired_token}"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_me_with_invalid_token_401(auth_client: AsyncClient, enable_auth):
    """GET /me with a garbage token returns 401."""
    resp = await auth_client.get(
        "/api/auth/me",
        headers={"Authorization": "Bearer not-a-real-token"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_me_no_auth_401(auth_client: AsyncClient, enable_auth):
    """GET /me with no auth header returns 401."""
    resp = await auth_client.get("/api/auth/me")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_get_me_with_api_key(auth_client: AsyncClient, admin_token: str, enable_auth):
    """GET /me using X-API-Key header works."""
    # First create an API key
    key_resp = await auth_client.post(
        "/api/auth/api-keys",
        json={"name": "test-key", "role": "viewer"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert key_resp.status_code == 201
    raw_key = key_resp.json()["key"]

    # Use the API key to authenticate
    resp = await auth_client.get(
        "/api/auth/me",
        headers={"X-API-Key": raw_key},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["username"] == "admin"
    # API key has viewer role
    assert data["role"] == "viewer"


@pytest.mark.asyncio
async def test_get_me_with_invalid_api_key_401(auth_client: AsyncClient, enable_auth):
    """GET /me with an invalid API key returns 401."""
    resp = await auth_client.get(
        "/api/auth/me",
        headers={"X-API-Key": "at_fake_invalid_12345"},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Integration tests — RBAC
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_cannot_register_users_403(
    auth_client: AsyncClient, viewer_token: str, enable_auth
):
    """Viewer role cannot register new users (403 Forbidden)."""
    resp = await auth_client.post(
        "/api/auth/register",
        json={
            "username": "attempt",
            "password": "attempt12345",
            "email": "attempt@test.com",
        },
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_operator_cannot_register_users_403(
    auth_client: AsyncClient, operator_token: str, enable_auth
):
    """Operator role cannot register new users (403 Forbidden)."""
    resp = await auth_client.post(
        "/api/auth/register",
        json={
            "username": "attempt2",
            "password": "attempt12345",
            "email": "attempt2@test.com",
        },
        headers={"Authorization": f"Bearer {operator_token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_list_users(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Admin can list all users."""
    resp = await auth_client.get(
        "/api/auth/users",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    users = resp.json()
    assert isinstance(users, list)
    assert len(users) >= 1  # at least the default admin
    assert users[0]["username"] == "admin"


@pytest.mark.asyncio
async def test_viewer_cannot_list_users_403(
    auth_client: AsyncClient, viewer_token: str, enable_auth
):
    """Viewer cannot list users."""
    resp = await auth_client.get(
        "/api/auth/users",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_viewer_can_read_services(auth_client: AsyncClient, viewer_token: str, enable_auth):
    """Viewer can access read-only service data with valid token."""
    resp = await auth_client.get(
        "/api/services",
        headers={"Authorization": f"Bearer {viewer_token}"},
    )
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Integration tests — API Key CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_key_create(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Create an API key and verify the response."""
    resp = await auth_client.post(
        "/api/auth/api-keys",
        json={"name": "my-ci-key", "role": "operator"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["key"].startswith("at_")
    assert data["details"]["name"] == "my-ci-key"
    assert data["details"]["role"] == "operator"


@pytest.mark.asyncio
async def test_api_key_list(auth_client: AsyncClient, admin_token: str, enable_auth):
    """List API keys for the current user."""
    # Create two keys
    for name in ["key-a", "key-b"]:
        await auth_client.post(
            "/api/auth/api-keys",
            json={"name": name},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

    resp = await auth_client.get(
        "/api/auth/api-keys",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200
    keys = resp.json()
    assert len(keys) >= 2
    names = {k["name"] for k in keys}
    assert "key-a" in names
    assert "key-b" in names


@pytest.mark.asyncio
async def test_api_key_delete(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Delete an API key."""
    # Create
    create_resp = await auth_client.post(
        "/api/auth/api-keys",
        json={"name": "to-delete"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    key_id = create_resp.json()["details"]["id"]

    # Delete
    del_resp = await auth_client.delete(
        f"/api/auth/api-keys/{key_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert del_resp.status_code == 204

    # Verify it's gone
    list_resp = await auth_client.get(
        "/api/auth/api-keys",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    ids = {k["id"] for k in list_resp.json()}
    assert key_id not in ids


@pytest.mark.asyncio
async def test_api_key_delete_nonexistent_404(auth_client: AsyncClient, admin_token: str, enable_auth):
    """Deleting a non-existent API key returns 404."""
    resp = await auth_client.delete(
        "/api/auth/api-keys/nonexistent-id",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Integration tests — auth disabled mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_disabled_mode_returns_admin(auth_client: AsyncClient):
    """When auth_enabled=False (default), /me returns the synthetic admin."""
    from agenttel_server.config import settings

    assert settings.auth_enabled is False  # default

    resp = await auth_client.get("/api/auth/me")
    assert resp.status_code == 200
    data = resp.json()
    assert data["username"] == "admin"
    assert data["role"] == "admin"
    assert data["id"] == "system"


@pytest.mark.asyncio
async def test_auth_disabled_mode_register_works(auth_client: AsyncClient):
    """When auth_enabled=False, admin-only endpoints are accessible without token."""
    resp = await auth_client.post(
        "/api/auth/register",
        json={
            "username": "noauthuser",
            "password": "password1234",
            "email": "noauth@test.com",
            "role": "viewer",
        },
    )
    assert resp.status_code == 201


# ---------------------------------------------------------------------------
# Integration tests — token in response format
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_response_format(auth_client: AsyncClient, enable_auth):
    """Verify the complete login response structure."""
    resp = await auth_client.post(
        "/api/auth/login",
        json={"username": "admin", "password": settings.default_admin_password},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"
    assert data["expires_in"] == 3600  # 60 minutes * 60 seconds
