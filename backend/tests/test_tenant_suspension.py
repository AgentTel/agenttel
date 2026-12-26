"""A suspended tenant's people and keys are refused, as SECURITY.md and the suspend route say.

Suspending a tenant set tenants.is_active = 0, which only the scheduler read: its users still signed in,
their login tokens and API keys still worked, and its ingest keys still sent telemetry. Each is now refused
with 403 while the tenant is suspended, and works again once it's resumed. The install's own tenant can't be
suspended, as that would lock its platform admins out.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from ulid import ULID

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import APIKeyCreate, Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.middleware.ingest_auth import STORE_RETRY_AFTER_SEC
from agenttel_server.platform import tenant_status
from agenttel_server.platform.context import PLATFORM_TENANT, clear_tenant_id, set_tenant_id
from agenttel_server.platform.ingest_keys import new_ingest_key
from agenttel_server.ws import endpoint as ws_endpoint

PASSWORD = "a-long-enough-password"


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    tenant_status.clear()
    yield
    tenant_status.clear()


@pytest.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _tenant() -> str:
    tenant_id = f"ts-{uuid.uuid4().hex[:10]}"
    await storage.save_tenant(tenant_id, tenant_id, tenant_id, datetime.now(timezone.utc).isoformat())
    return tenant_id


async def _user(tenant: str, role: Role = Role.VIEWER):
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, email=f"{name}@example.com", password=PASSWORD, role=role, tenant_id=tenant,
    ))
    return user, {"Authorization": f"Bearer {JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)}"}


async def _platform_admin() -> dict[str, str]:
    _, headers = await _user(PLATFORM_TENANT, Role.ADMIN)
    return headers


async def _ingest_key(tenant: str) -> str:
    raw_key, key_hash = new_ingest_key()
    await storage.save_ingest_key(
        key_id=str(ULID()), name="suspension", key_hash=key_hash, key_prefix=raw_key[:12], client_name="t",
        environment="test", rate_limit_rpm=1000, created_at=datetime.now(timezone.utc).isoformat(), tenant_id=tenant,
    )
    return raw_key


async def _suspend(api: AsyncClient, tenant: str, admin: dict[str, str], action: str = "suspend") -> int:
    clear_tenant_id()
    return (await api.post(f"/api/admin/tenants/{tenant}/{action}", headers=admin)).status_code


async def _get(api: AsyncClient, path: str, headers: dict[str, str]) -> int:
    clear_tenant_id()
    return (await api.get(path, headers=headers)).status_code


async def _login(api: AsyncClient, username: str) -> int:
    clear_tenant_id()
    return (await api.post("/api/auth/login", json={"username": username, "password": PASSWORD})).status_code


async def _send_span(api: AsyncClient, key: str) -> int:
    clear_tenant_id()
    body = {"resourceSpans": []}
    return (await api.post("/v1/traces", json=body, headers={"X-AgentTel-API-Key": key})).status_code


async def test_a_suspended_tenants_users_cant_sign_in(auth_on, api):
    tenant, admin = await _tenant(), await _platform_admin()
    user, _ = await _user(tenant)
    assert await _login(api, user.username) == 200
    assert await _suspend(api, tenant, admin) == 200
    assert await _login(api, user.username) == 403
    assert await _suspend(api, tenant, admin, "resume") == 200
    assert await _login(api, user.username) == 200


async def test_a_suspended_tenants_login_tokens_are_refused(auth_on, api):
    tenant, admin = await _tenant(), await _platform_admin()
    _, headers = await _user(tenant)
    assert await _get(api, "/api/services", headers) == 200
    await _suspend(api, tenant, admin)
    assert await _get(api, "/api/services", headers) == 403
    assert await _get(api, "/api/auth/me", headers) == 403
    await _suspend(api, tenant, admin, "resume")
    assert await _get(api, "/api/services", headers) == 200


async def test_a_suspended_tenants_api_keys_are_refused(auth_on, api):
    tenant, admin = await _tenant(), await _platform_admin()
    user, _ = await _user(tenant)
    _, raw_key = await auth_storage.create_api_key(user.id, APIKeyCreate(name="script"))
    assert await _get(api, "/api/services", {"X-API-Key": raw_key}) == 200
    await _suspend(api, tenant, admin)
    assert await _get(api, "/api/services", {"X-API-Key": raw_key}) == 403


async def test_a_suspended_tenants_ingest_keys_are_refused(auth_on, api):
    tenant, admin = await _tenant(), await _platform_admin()
    key = await _ingest_key(tenant)
    assert await _send_span(api, key) == 200
    await _suspend(api, tenant, admin)
    assert await _send_span(api, key) == 403
    await _suspend(api, tenant, admin, "resume")
    assert await _send_span(api, key) == 200


async def test_ingest_asks_again_later_when_it_cant_read_whether_the_tenant_is_suspended(auth_on, api, monkeypatch):
    """A failed read is the store's, not the sender's: 503 with Retry-After, which exporters retry, not a 500."""
    key = await _ingest_key(await _tenant())

    async def unreadable(_tenant_id: str):
        raise ConnectionError("the database went away")

    monkeypatch.setattr(storage, "get_tenant", unreadable)
    clear_tenant_id()
    resp = await api.post("/v1/traces", json={"resourceSpans": []}, headers={"X-AgentTel-API-Key": key})
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == STORE_RETRY_AFTER_SEC


async def test_a_suspended_tenants_open_sockets_lose_their_login(auth_on, api):
    tenant, admin = await _tenant(), await _platform_admin()
    user, _ = await _user(tenant)
    login = ws_endpoint._SocketLogin(tenant, user.id, datetime.now(timezone.utc).timestamp() + 600)
    assert await ws_endpoint._login_is_good(login)
    await _suspend(api, tenant, admin)
    assert not await ws_endpoint._login_is_good(login)


async def test_other_tenants_are_unaffected(auth_on, api):
    suspended, other, admin = await _tenant(), await _tenant(), await _platform_admin()
    _, headers = await _user(other)
    await _suspend(api, suspended, admin)
    assert await _get(api, "/api/services", headers) == 200


async def test_the_installs_own_tenant_cant_be_suspended(auth_on, api):
    admin = await _platform_admin()
    assert await _suspend(api, PLATFORM_TENANT, admin) == 400
    assert await _get(api, "/api/admin/tenants", admin) == 200


async def test_a_suspension_made_elsewhere_applies_once_the_cache_ends(auth_on, api, monkeypatch):
    tenant = await _tenant()
    _, headers = await _user(tenant)
    assert await _get(api, "/api/services", headers) == 200  # read and cached: active
    set_tenant_id(PLATFORM_TENANT)
    await storage.db.execute("UPDATE tenants SET is_active = 0 WHERE id = ?", (tenant,))  # another process's change
    await storage.db.commit()
    clear_tenant_id()
    monkeypatch.setattr(tenant_status, "TTL_SECONDS", 0.0)
    assert await _get(api, "/api/services", headers) == 403
