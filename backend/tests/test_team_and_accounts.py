"""Accounts on a self-hosted install: sign-up off, admins add teammates, users
change their own password, and the operator can reset one.

Tenant and role boundaries: test_tenant_boundaries.py."""

from __future__ import annotations

import re
import uuid

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.cli import reset_password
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


async def _login(client, username: str, password: str):
    return await client.post("/api/auth/login", json={"username": username, "password": password})


# --- sign-up ---------------------------------------------------------------------


async def test_signup_is_off_by_default(client, auth_on):
    assert Settings_default("signup_enabled") is False
    assert (await client.post("/api/auth/signup", json={})).status_code == 403  # before validation
    status = (await client.get("/api/auth/status")).json()["data"]
    assert status == {"auth_enabled": True, "signup_enabled": False, "read_only_demo": False, "quickstart_url": None}


async def test_signup_works_when_turned_on(client, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "signup_enabled", True)
    company = f"Co {uuid.uuid4().hex[:6]}"
    resp = await client.post("/api/auth/signup", json={
        "name": "Hosted", "email": f"{uuid.uuid4().hex[:6]}@x.test",
        "password": "a-test-password-1", "company_name": company,
    })
    assert resp.status_code == 201, resp.text


def Settings_default(field: str):  # noqa: N802 — reads like the class it inspects
    from agenttel_server.config import Settings

    return Settings.model_fields[field].default


# --- Team ------------------------------------------------------------------------


async def test_team_list_is_the_admins_tenant_only(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    await _user(Role.VIEWER, "default")
    users = (await client.get("/api/team/users", headers=admin)).json()["data"]
    assert {u["tenant_id"] for u in users} == {tenant}


async def test_admin_adds_a_teammate_who_can_sign_in(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    name = f"m{uuid.uuid4().hex[:8]}"
    resp = await client.post("/api/team/users", headers=admin, json={
        "username": name, "email": f"{name}@t.test", "role": "operator",
    })
    assert resp.status_code == 201, resp.text
    data = resp.json()["data"]
    assert (data["user"]["tenant_id"], data["user"]["role"]) == (tenant, "operator")
    assert len(data["password"]) >= 16

    login = await _login(client, name, data["password"])
    assert login.status_code == 200


async def test_duplicate_teammate_is_a_conflict(client, auth_on):
    _, admin = await _user(Role.ADMIN)
    body = {"username": f"d{uuid.uuid4().hex[:8]}", "email": f"{uuid.uuid4().hex[:8]}@t.test"}
    assert (await client.post("/api/team/users", headers=admin, json=body)).status_code == 201
    assert (await client.post("/api/team/users", headers=admin, json=body)).status_code == 409


async def test_deactivated_teammate_is_locked_out(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    member, member_headers = await _user(Role.OPERATOR, tenant)
    assert (await client.get("/api/auth/me", headers=member_headers)).status_code == 200

    resp = await client.post(f"/api/team/users/{member.id}/deactivate", headers=admin)
    assert resp.status_code == 200
    assert (await client.get("/api/auth/me", headers=member_headers)).status_code == 401
    assert (await _login(client, member.username, "a-test-password-1")).status_code in (401, 403)


async def test_team_limits(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    admin_user, admin = await _user(Role.ADMIN, tenant)
    other_tenant_user, _ = await _user(Role.VIEWER, f"t-{uuid.uuid4().hex[:6]}")
    _, operator = await _user(Role.OPERATOR, tenant)

    assert (await client.post(f"/api/team/users/{admin_user.id}/deactivate", headers=admin)).status_code == 400
    assert (await client.post(f"/api/team/users/{other_tenant_user.id}/deactivate", headers=admin)).status_code == 404
    assert (await client.get("/api/team/users", headers=operator)).status_code == 403
    assert (await client.post("/api/team/users", headers=operator, json={
        "username": "nope-user", "email": "n@t.test"})).status_code == 403


# --- passwords -------------------------------------------------------------------


async def test_change_password(client, auth_on):
    user, headers = await _user(Role.VIEWER, password="old-password-123")
    wrong = await client.post("/api/auth/password", headers=headers, json={
        "current_password": "not-it-1234", "new_password": "new-password-456"})
    assert wrong.status_code == 400

    ok = await client.post("/api/auth/password", headers=headers, json={
        "current_password": "old-password-123", "new_password": "new-password-456"})
    assert ok.status_code == 200
    assert (await _login(client, user.username, "new-password-456")).status_code == 200
    assert (await _login(client, user.username, "old-password-123")).status_code == 401


async def test_reset_password_command(client, auth_on, capsys):
    user, _ = await _user(Role.ADMIN, password="forgotten-password-1")

    assert await reset_password(user.username) == 0
    new = re.search(rf"New password for {user.username}: (\S+)", capsys.readouterr().out).group(1)

    assert (await _login(client, user.username, new)).status_code == 200
    assert (await _login(client, user.username, "forgotten-password-1")).status_code == 401


async def test_reset_password_for_an_unknown_user(auth_on, capsys):
    assert await reset_password("nobody-by-this-name") == 1
    assert "No user called" in capsys.readouterr().err
