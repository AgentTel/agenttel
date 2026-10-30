"""A websocket's login is checked as a request's is: the user is looked up when it connects."""

from __future__ import annotations

import uuid

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.ws.endpoint import _verify_ws_token


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _user(tenant: str):
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=tenant,
    ))
    return user, JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, tenant)


async def test_an_active_users_token_gets_their_tenant(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    _, token = await _user(tenant)
    assert await _verify_ws_token(token) == tenant


async def test_a_deactivated_users_token_is_refused(auth_on):
    user, token = await _user(f"t-{uuid.uuid4().hex[:8]}")
    await auth_storage.deactivate_user(user.id, user.tenant_id)
    assert await _verify_ws_token(token) is None


async def test_a_token_for_a_user_who_doesnt_exist_is_refused(auth_on):
    token = JWTManager(settings.jwt_secret_key).create_access_token("nobody", "nobody", "admin", "someone-elses-tenant")
    assert await _verify_ws_token(token) is None


async def test_the_tenant_is_the_users_not_the_tokens(auth_on):
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user, _ = await _user(tenant)
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, user.username, "viewer", "another-tenant")
    assert await _verify_ws_token(token) == tenant


async def test_a_bad_token_is_refused(auth_on):
    assert await _verify_ws_token("not-a-token") is None
