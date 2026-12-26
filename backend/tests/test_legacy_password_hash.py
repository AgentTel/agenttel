"""A salted SHA-256 hash from before bcrypt (salt:hex) is compared in constant time, and replaced by bcrypt
at the first sign-in that matches it.

Hashes written since March 2026 are bcrypt; an account older than that can still hold one of these.
"""

from __future__ import annotations

import hashlib
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth import jwt as jwt_module
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.context import clear_tenant_id

LEGACY = "salt1:" + hashlib.sha256(b"salt1old-password").hexdigest()


def test_a_legacy_hash_still_checks():
    assert JWTManager.verify_password("old-password", LEGACY)
    assert not JWTManager.verify_password("wrong", LEGACY)


def test_a_legacy_hash_is_compared_in_constant_time(monkeypatch):
    compared: list[tuple[str, str]] = []
    real = jwt_module.hmac.compare_digest

    def spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(jwt_module.hmac, "compare_digest", spy)
    assert not JWTManager.verify_password("wrong", LEGACY)
    assert len(compared) == 1


@pytest.fixture
async def legacy_user(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, email=f"{name}@example.com", password="a-long-enough-password", role=Role.VIEWER,
        tenant_id=f"lh-{uuid.uuid4().hex[:8]}",
    ))
    await storage.db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (LEGACY, user.id))
    await storage.db.commit()
    return user


async def _hash_of(user_id: str) -> str:
    async with storage.db.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)) as cur:
        return (await cur.fetchone())[0]


async def _login(username: str, password: str) -> int:
    clear_tenant_id()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        return (await api.post("/api/auth/login", json={"username": username, "password": password})).status_code


async def test_signing_in_replaces_a_legacy_hash_with_bcrypt(legacy_user):
    assert await _login(legacy_user.username, "old-password") == 200
    stored = await _hash_of(legacy_user.id)
    assert stored.startswith("$2b$")
    assert JWTManager.verify_password("old-password", stored)
    assert await _login(legacy_user.username, "old-password") == 200


async def test_the_rehash_ends_no_sign_in(legacy_user):
    """Only the hash changes: the token version stays, so sessions already open stay open."""
    before = (await auth_storage.get_user_by_id(legacy_user.id)).token_version
    assert await _login(legacy_user.username, "old-password") == 200
    assert (await auth_storage.get_user_by_id(legacy_user.id)).token_version == before


async def test_a_wrong_password_leaves_the_legacy_hash(legacy_user):
    assert await _login(legacy_user.username, "wrong") == 401
    assert await _hash_of(legacy_user.id) == LEGACY


async def test_a_rehash_never_overwrites_a_password_changed_meanwhile(legacy_user):
    await auth_storage.set_password(legacy_user.id, "the-password-set-since")
    assert not await auth_storage.upgrade_password_hash(legacy_user.id, LEGACY, "old-password")
    assert JWTManager.verify_password("the-password-set-since", await _hash_of(legacy_user.id))


async def test_a_password_over_72_bytes_keeps_its_legacy_hash(legacy_user):
    """bcrypt refuses more than 72 bytes: such a password still signs in on its old hash, which stays."""
    long_password = "a-very-long-old-password-" * 4  # 100 bytes
    legacy = "salt2:" + hashlib.sha256(f"salt2{long_password}".encode()).hexdigest()
    await storage.db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (legacy, legacy_user.id))
    await storage.db.commit()
    assert await _login(legacy_user.username, long_password) == 200
    assert await _hash_of(legacy_user.id) == legacy
    assert not await auth_storage.upgrade_password_hash(legacy_user.id, legacy, long_password)
