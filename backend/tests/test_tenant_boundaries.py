"""Tenant admins stay inside their tenant, keys never outrank their owner, and a role
that can't do something gets 403 forbidden_role."""

from __future__ import annotations

import uuid

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _user(role: Role, tenant: str = "default", password: str = "a-test-password-1"):
    """A real user and a bearer header for them."""
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password=password, email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return user, {"Authorization": f"Bearer {token}"}


async def test_register_stays_in_the_admins_tenant(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    name = f"r{uuid.uuid4().hex[:8]}"
    resp = await client.post("/api/auth/register", headers=admin, json={
        "username": name, "password": "a-test-password-1", "email": f"{name}@t.test",
        "role": "admin", "tenant_id": "default",
    })
    assert resp.status_code == 201, resp.text
    assert resp.json()["tenant_id"] == tenant


async def test_users_list_is_the_admins_tenant_only(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    await _user(Role.VIEWER, "default")
    users = (await client.get("/api/auth/users", headers=admin)).json()
    assert {u["tenant_id"] for u in users} == {tenant}


@pytest.mark.parametrize(("user_role", "key_role", "allowed"), [
    (Role.VIEWER, Role.ADMIN, False),
    (Role.OPERATOR, Role.ADMIN, False),
    (Role.OPERATOR, Role.VIEWER, True),
    (Role.ADMIN, Role.ADMIN, True),
])
async def test_api_keys_cant_outrank_their_owner(client, auth_on, user_role, key_role, allowed):
    _, headers = await _user(user_role)
    resp = await client.post("/api/auth/api-keys", headers=headers, json={"name": "k", "role": key_role.value})
    assert (resp.status_code == 201) is allowed, resp.text


async def test_a_key_loses_power_when_its_owner_is_demoted(client, auth_on):
    user, headers = await _user(Role.ADMIN)
    raw = (await client.post("/api/auth/api-keys", headers=headers, json={"name": "k", "role": "admin"})).json()["key"]
    await auth_storage.update_user_role(user.id, Role.VIEWER)
    resp = await client.get("/api/auth/users", headers={"X-API-Key": raw})
    assert resp.status_code == 403


async def test_tenant_administration_is_for_the_platform_admin(client, auth_on):
    _, tenant_admin = await _user(Role.ADMIN, f"t-{uuid.uuid4().hex[:6]}")
    _, platform_admin = await _user(Role.ADMIN, "default")
    for path in ("/api/admin/tenants", "/api/admin/stats", "/api/tenants"):
        assert (await client.get(path, headers=tenant_admin)).status_code == 403, path
        assert (await client.get(path, headers=platform_admin)).status_code == 200, path


# --- the 403 a role gets ------------------------------------------------------------------


def _forbidden(message: str) -> dict:
    return {"data": None, "error": {"code": "forbidden_role", "message": message}, "detail": message}


async def test_a_role_that_cant_gets_forbidden_role_naming_the_roles(client, auth_on):
    _, viewer = await _user(Role.VIEWER)
    resp = await client.post("/api/agents/slo-agent/start", headers=viewer)
    assert resp.status_code == 403
    assert resp.json() == _forbidden("Requires role: operator, admin")

    _, operator = await _user(Role.OPERATOR)
    resp = await client.get("/api/auth/users", headers=operator)
    assert resp.status_code == 403
    assert resp.json() == _forbidden("Requires role: admin")


async def test_a_tenants_admin_gets_forbidden_role_for_tenant_administration(client, auth_on):
    _, tenant_admin = await _user(Role.ADMIN, f"t-{uuid.uuid4().hex[:6]}")
    resp = await client.get("/api/tenants", headers=tenant_admin)
    assert resp.status_code == 403
    assert resp.json() == _forbidden("Requires role: platform admin")


async def test_a_viewer_recording_a_deploy_gets_forbidden_role(client, auth_on):
    _, viewer = await _user(Role.VIEWER)
    resp = await client.post("/api/deployments", json={"service": "checkout", "version": "v2"}, headers=viewer)
    assert resp.status_code == 403
    assert resp.json() == _forbidden("Requires role: operator, admin")


# --- a tenant's ingest usage --------------------------------------------------------------


USAGE_PATHS = (
    "/api/ingest/stats/tenant/{tenant}",
    "/api/ingest/stats/tenant/{tenant}/monthly?month=2026-10",
    "/api/ingest/stats/tenant/{tenant}/history",
)


@pytest.mark.parametrize("path", USAGE_PATHS)
async def test_a_tenants_ingest_usage_is_for_its_own_users_and_the_platform_admin(client, auth_on, path):
    tenant, other = f"t-{uuid.uuid4().hex[:6]}", f"t-{uuid.uuid4().hex[:6]}"
    _, viewer = await _user(Role.VIEWER, tenant)
    _, tenant_admin = await _user(Role.ADMIN, tenant)
    _, platform_admin = await _user(Role.ADMIN, "default")

    own = await client.get(path.format(tenant=tenant), headers=viewer)
    assert own.status_code == 200, own.text
    assert own.json()["data"]["tenant_id"] == tenant
    for headers in (viewer, tenant_admin):
        resp = await client.get(path.format(tenant=other), headers=headers)
        assert resp.status_code == 403
        assert resp.json() == _forbidden("Requires role: platform admin")
    resp = await client.get(path.format(tenant=other), headers=platform_admin)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["tenant_id"] == other


async def test_the_platform_admin_reads_another_tenants_ingest_history(client, auth_on):
    other = f"t-{uuid.uuid4().hex[:6]}"
    await storage.record_ingest_usage(other, "spans", 7)
    _, platform_admin = await _user(Role.ADMIN, "default")
    _, outsider = await _user(Role.ADMIN, f"t-{uuid.uuid4().hex[:6]}")

    history = await client.get(f"/api/ingest/stats/tenant/{other}/history", headers=platform_admin)
    assert history.json()["data"]["totals"]["spans"] == 7
    refused = await client.get(f"/api/ingest/stats/tenant/{other}/history", headers=outsider)
    assert refused.status_code == 403 and "spans" not in refused.text


async def test_an_app_without_the_handler_gets_a_plain_403():
    """register_auth_error_handlers is what adds the code; without it, FastAPI's own body."""
    bare = FastAPI()

    @bare.get("/x", dependencies=[Depends(require_role(Role.OPERATOR))])
    async def x() -> dict:
        return {}

    async with AsyncClient(transport=ASGITransport(app=bare), base_url="http://test") as c:
        resp = await c.get("/x")  # auth off: the synthetic admin, who isn't an operator
    assert resp.status_code == 403 and resp.json() == {"detail": "Requires role: operator"}
