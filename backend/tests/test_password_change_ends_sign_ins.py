"""Changing or resetting a password ends every sign-in made before it.

A login token was accepted for as long as it was signed, unexpired and its user active, so one taken before a
password change kept working for its 60 minutes. Each user now has a token version (users.token_version), carried
in every login token as ``ver``; a change or reset raises it, and a token with another version is refused (401).
The person changing their own password gets a new token in the answer, so they stay signed in. User API keys are
a separate credential and keep working: they are revoked on their own, or by deactivating the user.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from jose import jwt

from agenttel_server import cli
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import APIKeyCreate, Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.context import clear_tenant_id
from agenttel_server.ws import endpoint as ws_endpoint

OLD, NEW = "the-old-password-1", "the-new-password-2"


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _user():
    name = f"u{uuid.uuid4().hex[:10]}"
    return await auth_storage.create_user(UserCreate(
        username=name, email=f"{name}@example.com", password=OLD, role=Role.OPERATOR,
        tenant_id=f"pw-{uuid.uuid4().hex[:8]}",
    ))


async def _sign_in(api: AsyncClient, username: str, password: str = OLD) -> dict[str, str]:
    clear_tenant_id()
    resp = await api.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _me(api: AsyncClient, headers: dict[str, str]) -> int:
    clear_tenant_id()
    return (await api.get("/api/auth/me", headers=headers)).status_code


async def _change(api: AsyncClient, headers: dict[str, str]):
    clear_tenant_id()
    return await api.post("/api/auth/password", json={"current_password": OLD, "new_password": NEW}, headers=headers)


async def test_changing_a_password_ends_the_sign_ins_made_before_it(auth_on, api):
    user = await _user()
    this_tab, other_device = await _sign_in(api, user.username), await _sign_in(api, user.username)
    assert await _me(api, other_device) == 200

    resp = await _change(api, this_tab)

    assert resp.status_code == 200, resp.text
    assert await _me(api, other_device) == 401
    assert await _me(api, this_tab) == 401


async def test_the_person_changing_it_stays_signed_in_with_the_new_token(auth_on, api):
    user = await _user()
    resp = await _change(api, await _sign_in(api, user.username))
    data = resp.json()["data"]
    assert data["changed"] is True and data["expires_in"] == settings.jwt_expire_minutes * 60
    assert await _me(api, {"Authorization": f"Bearer {data['access_token']}"}) == 200


async def test_the_new_token_has_the_version_this_change_set(auth_on, api, monkeypatch):
    """A reset landing between the change and its answer ends the change's sign-in too: the answer's token
    carries the version the change itself set, not whatever the user has by the time it is minted."""
    from agenttel_server.api import auth as auth_api

    user = await _user()
    headers = await _sign_in(api, user.username)
    forget = auth_api.login_failures.forget_account

    async def reset_meanwhile(user_id, redis=None):
        await auth_storage.set_password(user_id, "an-admins-reset-password")
        await forget(user_id, redis)

    monkeypatch.setattr(auth_api.login_failures, "forget_account", reset_meanwhile)
    resp = await _change(api, headers)
    assert resp.status_code == 200
    assert await _me(api, {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}) == 401


async def test_set_password_answers_the_version_it_set(auth_on):
    user = await _user()
    assert await auth_storage.set_password(user.id, NEW) == user.token_version + 1
    assert await auth_storage.set_password(user.id, OLD) == user.token_version + 2
    assert await auth_storage.set_password("no-such-user", NEW) is None


async def test_signing_in_with_the_new_password_works(auth_on, api):
    user = await _user()
    await _change(api, await _sign_in(api, user.username))
    assert await _me(api, await _sign_in(api, user.username, NEW)) == 200


async def test_resetting_a_password_from_the_command_line_ends_sign_ins(auth_on, api, capsys):
    user = await _user()
    before = await _sign_in(api, user.username)
    assert await cli.reset_password(user.username) == 0
    assert "Sign-ins made before now have ended." in capsys.readouterr().out
    assert await _me(api, before) == 401


async def test_a_token_from_before_versions_counts_as_version_0(auth_on, api):
    """Tokens signed before this change carry no ``ver``: they stay good until the first change."""
    user = await _user()
    now = datetime.now(timezone.utc)
    legacy = jwt.encode(
        {"sub": user.id, "username": user.username, "role": "operator", "tid": user.tenant_id,
         "exp": now + timedelta(minutes=5), "iat": now},
        settings.jwt_secret_key, algorithm="HS256",
    )
    assert "ver" not in JWTManager(settings.jwt_secret_key).verify_token(legacy)
    headers = {"Authorization": f"Bearer {legacy}"}
    assert await _me(api, headers) == 200
    await _change(api, await _sign_in(api, user.username))
    assert await _me(api, headers) == 401


async def test_api_keys_keep_working_after_a_change(auth_on, api):
    user = await _user()
    _, raw_key = await auth_storage.create_api_key(user.id, APIKeyCreate(name="script"))
    await _change(api, await _sign_in(api, user.username))
    assert await _me(api, {"X-API-Key": raw_key}) == 200


async def test_an_open_socket_loses_its_login_with_the_change(auth_on, api):
    user = await _user()
    headers = await _sign_in(api, user.username)
    clear_tenant_id()
    ticket = (await api.post("/api/auth/ws-ticket", headers=headers)).json()["data"]["ticket"]
    login = await ws_endpoint._redeemed(ticket)
    assert login is not None and await ws_endpoint._login_is_good(login)

    await _change(api, headers)

    assert not await ws_endpoint._login_is_good(login)


async def test_a_ticket_minted_before_the_change_opens_nothing(auth_on, api):
    user = await _user()
    headers = await _sign_in(api, user.username)
    clear_tenant_id()
    ticket = (await api.post("/api/auth/ws-ticket", headers=headers)).json()["data"]["ticket"]
    await _change(api, headers)
    assert await ws_endpoint._redeemed(ticket) is None


def test_the_token_carries_its_version():
    token = JWTManager("x" * 40).create_access_token("u1", "u1", "viewer", "t", token_version=3)
    assert JWTManager("x" * 40).verify_token(token)["ver"] == 3
    assert datetime.fromtimestamp(JWTManager("x" * 40).verify_token(token)["iat"], timezone.utc) <= datetime.now(timezone.utc)


def test_the_revision_and_the_bootstrap_add_the_same_column():
    from pathlib import Path

    from agenttel_server.platform.storage.postgres import _PG_SCHEMA

    added = "ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0"
    revision = (Path(__file__).parent.parent / "alembic" / "versions" / "022_users_token_version.py").read_text()
    assert added in revision and added in _PG_SCHEMA
    assert 'revision: str = "022"' in revision and 'down_revision: str | None = "021"' in revision
