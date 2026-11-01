"""bcrypt reads 72 bytes and refuses more: a longer password gets a plain answer, never a false one or a 500."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app

LONG = "correct horse battery staple " * 4  # 116 bytes
LONG_IN_BYTES_ONLY = "é" * 40  # 40 characters, 80 bytes
FITS = "x" * 72


@pytest.fixture
async def auth_on(monkeypatch):
    await auth_storage.initialize(storage.db)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "signup_enabled", True, raising=False)


@pytest.fixture
async def anonymous(auth_on):
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
        yield client


async def _user(tenant: str, role: Role = Role.ADMIN, password: str = "a-test-password-1") -> tuple[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    await auth_storage.create_user(UserCreate(username=name, password=password, email=f"{name}@test.local", role=role, tenant_id=tenant))
    return name, password


@pytest.mark.parametrize("password", [LONG, LONG_IN_BYTES_ONLY], ids=["ascii", "bytes"])
async def test_signup_says_the_password_is_too_long(anonymous, password):
    answer = await anonymous.post("/api/auth/signup", json={
        "name": "Some One", "email": f"{uuid.uuid4().hex[:10]}@example.com", "password": password, "company_name": "A Company",
    })
    assert answer.status_code == 422, answer.text
    assert "72" in answer.text
    assert password not in answer.text


async def test_register_says_the_password_is_too_long(anonymous, isolated_test_tenant):
    name, password = await _user(isolated_test_tenant)
    token = (await anonymous.post("/api/auth/login", json={"username": name, "password": password})).json()["access_token"]

    answer = await anonymous.post(
        "/api/auth/register",
        json={"username": f"u{uuid.uuid4().hex[:10]}", "password": LONG, "email": f"{uuid.uuid4().hex[:8]}@test.local", "role": "viewer"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert answer.status_code == 422, answer.text
    assert LONG not in answer.text


async def test_changing_to_a_long_password_says_so(anonymous, isolated_test_tenant):
    name, password = await _user(isolated_test_tenant)
    token = (await anonymous.post("/api/auth/login", json={"username": name, "password": password})).json()["access_token"]

    answer = await anonymous.post(
        "/api/auth/password", json={"current_password": password, "new_password": LONG}, headers={"Authorization": f"Bearer {token}"},
    )

    assert answer.status_code == 422, answer.text


async def test_a_long_current_password_is_just_wrong(anonymous, isolated_test_tenant):
    name, password = await _user(isolated_test_tenant)
    token = (await anonymous.post("/api/auth/login", json={"username": name, "password": password})).json()["access_token"]

    answer = await anonymous.post(
        "/api/auth/password", json={"current_password": LONG, "new_password": "a-new-password-1"}, headers={"Authorization": f"Bearer {token}"},
    )

    assert answer.status_code == 400, answer.text


async def test_a_long_password_at_login_is_a_failed_login(anonymous, isolated_test_tenant):
    name, _ = await _user(isolated_test_tenant)
    answer = await anonymous.post("/api/auth/login", json={"username": name, "password": LONG})
    assert answer.status_code == 401, answer.text


async def test_a_password_of_exactly_72_bytes_works(anonymous, isolated_test_tenant):
    name, password = await _user(isolated_test_tenant, password=FITS)
    answer = await anonymous.post("/api/auth/login", json={"username": name, "password": password})
    assert answer.status_code == 200, answer.text


def test_verify_password_answers_false_for_a_long_password():
    assert JWTManager.verify_password(LONG, JWTManager.hash_password("a-test-password-1")) is False
