"""Accounts on a self-hosted install: sign-up off, admins add teammates, users
change their own password, and the operator can reset one.

Tenant and role boundaries: test_tenant_boundaries.py."""

from __future__ import annotations

import re
import uuid
from unittest.mock import ANY

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.cli import reset_password
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app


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
    assert status == {
        "auth_enabled": True, "signup_enabled": False, "read_only_demo": False, "quickstart_url": None,
        "first_run": ANY,
    }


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


ADMIN_FIELDS = {"id", "username", "email", "role", "tenant_id", "created_at", "is_active"}
SUMMARY_FIELDS = {"id", "username", "email", "role", "is_active"}


async def test_team_list_is_the_admins_tenant_only(client, auth_on):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    await _user(Role.VIEWER, "default")
    users = (await client.get("/api/team/users", headers=admin)).json()["data"]
    assert {u["tenant_id"] for u in users} == {tenant}
    assert all(set(u) == ADMIN_FIELDS for u in users)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_viewers_and_operators_see_their_team_without_the_admin_fields(client, auth_on, role):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    admin_user, admin = await _user(Role.ADMIN, tenant)
    gone, _ = await _user(Role.OPERATOR, tenant)
    assert (await client.post(f"/api/team/users/{gone.id}/deactivate", headers=admin)).status_code == 200
    caller, headers = await _user(role, tenant)
    stranger, _ = await _user(Role.VIEWER, f"t-{uuid.uuid4().hex[:6]}")

    resp = await client.get("/api/team/users", headers=headers)

    assert resp.status_code == 200, resp.text
    users = {u["id"]: u for u in resp.json()["data"]}
    assert set(users) == {admin_user.id, gone.id, caller.id}  # never another tenant's
    assert stranger.id not in users
    assert all(set(u) == SUMMARY_FIELDS for u in users.values())
    assert users[admin_user.id] == {
        "id": admin_user.id, "username": admin_user.username, "email": admin_user.email,
        "role": "admin", "is_active": True,
    }
    assert (users[gone.id]["role"], users[gone.id]["is_active"]) == ("operator", False)


def _team_writes() -> list[tuple[str, str]]:
    """Every route under /api/team that changes something, as (method, path)."""
    return sorted(
        (method.upper(), path)
        for path, ops in app.openapi()["paths"].items()
        if path.startswith("/api/team/")
        for method in ops
        if method not in ("get", "head")
    )


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_every_team_write_is_admin_only(client, auth_on, role):
    writes = _team_writes()
    assert ("POST", "/api/team/users") in writes
    assert ("POST", "/api/team/users/{user_id}/deactivate") in writes

    tenant = f"t-{uuid.uuid4().hex[:6]}"
    _, admin = await _user(Role.ADMIN, tenant)
    teammate, _ = await _user(Role.VIEWER, tenant)
    _, headers = await _user(role, tenant)
    before = (await client.get("/api/team/users", headers=admin)).json()["data"]

    name = f"n{uuid.uuid4().hex[:8]}"
    body = {"username": name, "email": f"{name}@t.test", "role": "admin"}  # a valid body, so only the role refuses it
    for method, path in writes:
        resp = await client.request(method, path.replace("{user_id}", teammate.id), headers=headers, json=body)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json()["detail"] == "Requires role: admin"

    assert (await client.get("/api/team/users", headers=admin)).json()["data"] == before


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


@pytest.mark.parametrize(("local", "kept"), [("o1", "o1-"), ("o", "o-"), ("a" * 120, "a" * 40)])
async def test_signup_derives_a_valid_username_from_any_email(client, auth_on, monkeypatch, local, kept):
    from agenttel_server.api import auth as auth_api

    monkeypatch.setattr(settings, "signup_enabled", True)
    auth_api._signup_attempts.clear()
    email = f"{local}@{uuid.uuid4().hex[:8]}.example.com"

    answer = await client.post("/api/auth/signup", json={
        "name": "A Person", "email": email, "password": "a-long-enough-password", "company_name": f"Co {uuid.uuid4().hex[:8]}",
    })

    assert answer.status_code == 201, answer.text
    username = JWTManager(settings.jwt_secret_key).verify_token(answer.json()["access_token"])["username"]
    assert username.startswith(kept)
    assert 3 <= len(username) <= 50
