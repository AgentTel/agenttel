"""One request rate limit per tenant: which bucket a request counts in, which limit applies, and the
admin route that gives one tenant its own.

Each request is sent with no tenant in the test's context, the way a server's request task starts:
the auth dependencies that set it run inside the route, after the rate limiter.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import socket
import uuid
from datetime import datetime, timezone

import httpx
import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from agenttel_server.auth.dependencies import tenant_of_token
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import APIKeyCreate, Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import Settings, settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.middleware import rate_limit_tenant
from agenttel_server.middleware.rate_limit import RateLimitMiddleware
from agenttel_server.middleware.rate_limit_tenant import tenant_limits, tenant_rpm
from agenttel_server.platform.context import clear_tenant_id


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture
async def api():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _tenant() -> str:
    """A tenant of this test's own: no test writes a limit on a tenant another test can see."""
    tenant_id = f"rl-{uuid.uuid4().hex[:10]}"
    await storage.save_tenant(tenant_id, tenant_id, tenant_id, datetime.now(timezone.utc).isoformat())
    return tenant_id


async def _user(tenant: str, role: Role = Role.VIEWER):
    name = f"u{uuid.uuid4().hex[:10]}"
    return await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))


async def _signed_in(tenant: str, role: Role = Role.VIEWER) -> dict[str, str]:
    user = await _user(tenant, role)
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, user.username, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def _platform_admin() -> dict[str, str]:
    return await _signed_in("default", Role.ADMIN)


def _limiter() -> RateLimitMiddleware:
    if app.middleware_stack is None:
        app.middleware_stack = app.build_middleware_stack()
    layer = app.middleware_stack
    while layer is not None:
        if isinstance(layer, RateLimitMiddleware):
            return layer
        layer = getattr(layer, "app", None)
    raise AssertionError("no rate limiter in the app")


async def _statuses(api: AsyncClient, n: int, headers: dict[str, str] | None = None, path: str = "/api/services"):
    statuses = []
    for _ in range(n):
        clear_tenant_id()
        statuses.append((await api.get(path, headers=headers or {})).status_code)
    return statuses


async def _patch(api: AsyncClient, tenant: str, body: object, headers: dict[str, str]) -> httpx.Response:
    clear_tenant_id()
    return await api.patch(f"/api/admin/tenants/{tenant}/rate-limit", json=body, headers=headers)


def _keys() -> set[str]:
    return set(_limiter()._buckets)


# --- who a request counts against --------------------------------------------------------


async def test_a_signed_in_request_counts_against_its_tenant(api, auth_on):
    tenant = await _tenant()
    headers = await _signed_in(tenant)

    assert await _statuses(api, 1, headers) == [200]

    assert _keys() == {f"tenant:{tenant}"}


async def test_a_request_to_a_real_server_counts_against_its_tenant(auth_on, monkeypatch):
    """The way production runs it: a uvicorn server, whose request tasks start with no tenant."""
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 3)
    tenant = await _tenant()
    headers = await _signed_in(tenant)
    _limiter()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    clear_tenant_id()
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        while not server.started:
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            statuses = [(await client.get("/api/services", headers=headers)).status_code for _ in range(4)]
    finally:
        server.should_exit = True
        await task

    assert statuses == [200, 200, 200, 429]
    assert _keys() == {f"tenant:{tenant}"}


async def test_tenants_are_limited_apart(api, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 2)
    a, b = await _tenant(), await _tenant()
    a_headers, b_headers = await _signed_in(a), await _signed_in(b)

    assert await _statuses(api, 3, a_headers) == [200, 200, 429]
    assert await _statuses(api, 1, b_headers) == [200]


async def test_a_token_this_server_didnt_sign_counts_per_client_ip(api, auth_on):
    victim = await _tenant()
    user = await _user(victim)
    forged = JWTManager("another-servers-secret-for-this-test-only").create_access_token(user.id, user.username, "viewer", victim)

    assert await _statuses(api, 1, {"Authorization": f"Bearer {forged}"}) == [401]

    assert _keys() == {"127.0.0.1"}


async def test_an_expired_token_counts_per_client_ip(api, auth_on):
    tenant = await _tenant()
    user = await _user(tenant)
    expired = JWTManager(settings.jwt_secret_key).create_expired_token(user.id, user.username, "viewer", tenant)

    assert await _statuses(api, 1, {"Authorization": f"Bearer {expired}"}) == [401]

    assert _keys() == {"127.0.0.1"}


async def _refused_login(tenant: str, how: str) -> dict[str, str]:
    """A token this server signed, unexpired, that the auth refuses inside the route (401)."""
    if how == "deleted":
        token = JWTManager(settings.jwt_secret_key).create_access_token("no-such-user", "gone", "viewer", tenant)
        return {"Authorization": f"Bearer {token}"}
    user = await _user(tenant)
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, user.username, "viewer", tenant)
    assert await auth_storage.deactivate_user(user.id, tenant)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("how", ["deactivated", "deleted"])
async def test_a_refused_login_counts_against_its_client_ip_never_its_tenant(api, auth_on, monkeypatch, how):
    """A former member's token can't spend the tenant's limit: it is throttled per client IP instead."""
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 3)
    monkeypatch.setattr(_limiter(), "ip_rpm", 2)
    tenant = await _tenant()
    refused = await _refused_login(tenant, how)

    # The first is given back to the tenant and taken from the IP; the next counts per IP from the start.
    assert await _statuses(api, 3, refused) == [401, 401, 429]

    assert await _statuses(api, 4, await _signed_in(tenant)) == [200, 200, 200, 429]


async def test_only_the_latest_refused_tokens_are_remembered(api, auth_on, monkeypatch):
    monkeypatch.setattr(rate_limit_tenant, "REFUSED_TOKENS_KEPT", 1)
    tenant = await _tenant()
    first, second = await _refused_login(tenant, "deactivated"), await _refused_login(tenant, "deactivated")
    assert await _statuses(api, 1, first) + await _statuses(api, 1, second) == [401, 401]
    _limiter()._buckets.clear()

    await _statuses(api, 1, second)
    assert _keys() == {"127.0.0.1"}
    await _statuses(api, 1, first)  # forgotten: its tenant's bucket again, and given back again
    assert _keys() == {"127.0.0.1", f"tenant:{tenant}"}
    assert _limiter()._buckets[f"tenant:{tenant}"][0] == settings.tenant_rate_limit_rpm


async def test_a_request_without_a_login_token_counts_per_client_ip(api, auth_on):
    assert await _statuses(api, 1, path="/api/auth/status") == [200]

    assert _keys() == {"127.0.0.1"}


async def test_a_user_api_key_counts_per_client_ip(api, auth_on):
    """Finding a user API key's tenant needs a database read, which the login token's claim avoids."""
    tenant = await _tenant()
    user = await _user(tenant)
    _, raw_key = await auth_storage.create_api_key(user.id, APIKeyCreate(name="k", role=Role.VIEWER))

    assert await _statuses(api, 1, {"X-API-Key": raw_key}) == [200]

    assert _keys() == {"127.0.0.1"}


async def test_with_auth_off_every_request_counts_per_client_ip(api):
    tenant = await _tenant()
    token = JWTManager(settings.jwt_secret_key).create_access_token("u1", "u1", "viewer", tenant)

    statuses = await _statuses(api, 1, {"X-Test-Tenant": tenant, "Authorization": f"Bearer {token}"})

    assert statuses == [200]
    assert _keys() == {"127.0.0.1"}


async def test_the_install_tenant_is_limited_like_any_other(api, auth_on, monkeypatch):
    """Through the install's limit only: no test writes a limit on the shared default tenant."""
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 1)
    headers = await _platform_admin()

    assert await _statuses(api, 2, headers, path="/api/admin/tenants") == [200, 429]
    assert _keys() == {"tenant:default"}


async def test_with_no_secret_loaded_a_token_counts_per_client_ip(api, auth_on, monkeypatch):
    tenant = await _tenant()
    headers = await _signed_in(tenant)
    monkeypatch.setattr(settings, "jwt_secret_key", "")

    assert tenant_of_token(headers["Authorization"].split()[1]) is None
    await _statuses(api, 1, headers)
    assert _keys() == {"127.0.0.1"}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _signed(payload: bytes) -> str:
    """A token with a valid signature over any payload, even one that isn't a JSON object."""
    signing_input = f"{_b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{_b64(payload)}"
    signature = hmac.new(settings.jwt_secret_key.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


@pytest.mark.parametrize("token", [
    "not-a-token",
    "a.b.c.d",
    "!!!.@@@.###",
    "éé.é.é",
    "a" * 10_000,
    "signed-list",
    "signed-tid-number",
    "signed-tid-empty",
])
async def test_an_odd_token_counts_per_client_ip_and_never_500s(api, auth_on, token):
    token = {
        "signed-list": _signed(b"[1, 2]"),
        "signed-tid-number": _signed(json.dumps({"sub": "x", "tid": 7, "exp": 9_999_999_999}).encode()),
        "signed-tid-empty": _signed(json.dumps({"sub": "x", "tid": "", "exp": 9_999_999_999}).encode()),
    }.get(token, token)

    assert tenant_of_token(token) is None
    clear_tenant_id()
    # As bytes: a header can carry what isn't ASCII, which the server reads as Latin-1.
    response = await api.get("/api/services", headers={"Authorization": f"Bearer {token}".encode()})

    assert response.status_code < 500
    assert _keys() == {"127.0.0.1"}


# --- which limit -------------------------------------------------------------------------


async def test_a_tenant_without_its_own_limit_gets_the_install_default(api, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 2)
    headers = await _signed_in(await _tenant())

    assert await _statuses(api, 3, headers) == [200, 200, 429]


async def test_a_tenants_own_limit_replaces_the_default(api, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 100)
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 1)
    headers = await _signed_in(tenant)

    assert await _statuses(api, 2, headers) == [200, 429]


@pytest.mark.parametrize(("install", "own"), [(0, None), (1, 0)])
async def test_zero_means_no_limit(api, auth_on, monkeypatch, install, own):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", install)
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, own)
    headers = await _signed_in(tenant)

    assert await _statuses(api, 20, headers) == [200] * 20


async def test_null_goes_back_to_the_default(monkeypatch):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 42)
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 7)
    assert await tenant_rpm(tenant) == 7

    await storage.set_tenant_rate_limit(tenant, None)
    tenant_limits.forget(tenant)

    assert await tenant_rpm(tenant) == 42


def test_a_negative_setting_stops_startup():
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        Settings(_env_file=None, tenant_rate_limit_rpm=-1)


def test_the_install_default_is_600_a_minute():
    """What every tenant got before: each client IP's 600 a minute."""
    assert Settings.model_fields["tenant_rate_limit_rpm"].default == 600


# --- the cache ---------------------------------------------------------------------------


async def test_a_change_through_the_admin_api_applies_at_once(api, auth_on):
    tenant = await _tenant()
    headers, admin = await _signed_in(tenant), await _platform_admin()
    assert await _statuses(api, 3, headers) == [200, 200, 200]

    assert (await _patch(api, tenant, {"rate_limit_rpm": 1}, admin)).status_code == 200

    # The bucket is capped to the new limit at the next request: one left, then none.
    assert await _statuses(api, 2, headers) == [200, 429]


async def test_a_change_made_elsewhere_applies_within_the_ttl(api, auth_on, monkeypatch):
    """Another process's change: this one keeps what it read until the cache entry is old enough."""
    tenant = await _tenant()
    headers = await _signed_in(tenant)
    assert await _statuses(api, 1, headers) == [200]

    await storage.set_tenant_rate_limit(tenant, 1)
    assert await _statuses(api, 3, headers) == [200, 200, 200]

    monkeypatch.setattr(rate_limit_tenant, "TENANT_LIMIT_TTL_SEC", 0)
    assert await _statuses(api, 2, headers) == [200, 429]


async def test_a_change_made_while_a_read_is_in_flight_still_applies_at_once(api, auth_on, monkeypatch):
    """A read that started before the change can't put the old value back in the cache."""
    tenant = await _tenant()
    headers, admin = await _signed_in(tenant), await _platform_admin()
    read, release = asyncio.Event(), asyncio.Event()

    class _SlowFirstRead:
        def __init__(self) -> None:
            self.held = False

        async def get_tenant(self, tenant_id: str) -> dict | None:
            row = await storage.get_tenant(tenant_id)
            if tenant_id == tenant and not self.held:
                self.held = True
                read.set()
                await release.wait()
            return row

    monkeypatch.setattr(rate_limit_tenant, "storage", _SlowFirstRead())
    in_flight = asyncio.create_task(tenant_limits.own(tenant))
    await read.wait()

    assert (await _patch(api, tenant, {"rate_limit_rpm": 1}, admin)).status_code == 200
    release.set()
    assert await in_flight is None  # what it read, before the change

    assert await _statuses(api, 2, headers) == [200, 429]


class _Unreachable:
    def __init__(self) -> None:
        self.reads = 0

    async def get_tenant(self, tenant_id: str) -> dict | None:
        self.reads += 1
        raise ConnectionError("database unreachable")


async def test_a_failed_read_keeps_the_last_limit_read(monkeypatch, caplog):
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 5)
    assert await tenant_rpm(tenant) == 5

    monkeypatch.setattr(rate_limit_tenant, "storage", _Unreachable())
    monkeypatch.setattr(rate_limit_tenant, "TENANT_LIMIT_TTL_SEC", 0)
    with caplog.at_level(logging.WARNING, logger=rate_limit_tenant.__name__):
        assert await tenant_rpm(tenant) == 5

    assert any(tenant in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


async def test_a_failed_read_with_none_before_uses_the_default(monkeypatch, caplog):
    monkeypatch.setattr(settings, "tenant_rate_limit_rpm", 42)
    unreachable = _Unreachable()
    monkeypatch.setattr(rate_limit_tenant, "storage", unreachable)
    tenant = f"rl-{uuid.uuid4().hex[:10]}"

    with caplog.at_level(logging.WARNING, logger=rate_limit_tenant.__name__):
        assert await tenant_rpm(tenant) == 42
        assert await tenant_rpm(tenant) == 42  # tried again only after FAILED_READ_TTL_SEC

    assert unreachable.reads == 1
    assert any(r.levelno == logging.WARNING for r in caplog.records)


# --- the admin route ---------------------------------------------------------------------


async def test_the_platform_admin_sets_a_tenants_limit(api, auth_on, caplog):
    tenant = await _tenant()

    with caplog.at_level(logging.INFO, logger="agenttel_server.api.admin"):
        response = await _patch(api, tenant, {"rate_limit_rpm": 1200}, await _platform_admin())

    assert response.status_code == 200
    body = response.json()
    assert body["error"] is None
    assert body["data"]["id"] == tenant
    assert body["data"]["rate_limit_rpm"] == 1200
    assert (await storage.get_tenant(tenant))["rate_limit_rpm"] == 1200
    assert any(tenant in r.getMessage() and "1200" in r.getMessage() for r in caplog.records)


async def test_null_clears_it(api, auth_on):
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 1200)

    response = await _patch(api, tenant, {"rate_limit_rpm": None}, await _platform_admin())

    assert response.status_code == 200
    assert response.json()["data"]["rate_limit_rpm"] is None
    assert (await storage.get_tenant(tenant))["rate_limit_rpm"] is None


async def test_zero_is_accepted(api, auth_on):
    tenant = await _tenant()

    response = await _patch(api, tenant, {"rate_limit_rpm": 0}, await _platform_admin())

    assert response.status_code == 200
    assert response.json()["data"]["rate_limit_rpm"] == 0


@pytest.mark.parametrize(("body", "where"), [
    ({}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": -1}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": 2_147_483_648}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": "600"}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": True}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": 1.5}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": 1.0}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": {"value": 1}}, ["body", "rate_limit_rpm"]),
    ({"rate_limit_rpm": 600, "name": "x"}, ["body", "name"]),
    ([600], ["body"]),
])
async def test_an_odd_body_is_a_422(api, auth_on, body, where):
    tenant = await _tenant()

    response = await _patch(api, tenant, body, await _platform_admin())

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert errors[0]["loc"][:len(where)] == where
    assert all("input" not in error for error in errors)
    assert (await storage.get_tenant(tenant))["rate_limit_rpm"] is None


async def test_an_unknown_tenant_is_a_404(api, auth_on):
    response = await _patch(api, f"none-{uuid.uuid4().hex[:8]}", {"rate_limit_rpm": 5}, await _platform_admin())

    assert response.status_code == 404
    assert response.json()["detail"] == "Tenant not found"


@pytest.mark.parametrize("role", [Role.ADMIN, Role.VIEWER])
async def test_only_the_platform_admin_sets_it(api, auth_on, role):
    tenant = await _tenant()

    response = await _patch(api, tenant, {"rate_limit_rpm": 1_000_000}, await _signed_in(tenant, role))

    assert response.status_code == 403
    assert response.json()["error"] == {"code": "forbidden_role", "message": "Requires role: platform admin"}
    assert (await storage.get_tenant(tenant))["rate_limit_rpm"] is None


async def test_the_tenant_list_shows_each_limit(api, auth_on):
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 1200)
    clear_tenant_id()

    rows = (await api.get("/api/admin/tenants", headers=await _platform_admin())).json()["data"]

    row = next(r for r in rows if r["id"] == tenant)
    assert set(row) == {"id", "name", "slug", "rate_limit_rpm", "is_active", "user_count", "service_count"}
    assert row["rate_limit_rpm"] == 1200


# --- storage -----------------------------------------------------------------------------


async def test_renaming_a_tenant_keeps_its_limit(api, auth_on):
    tenant = await _tenant()
    await storage.set_tenant_rate_limit(tenant, 1200)

    row = await storage.get_tenant(tenant)
    await storage.save_tenant(tenant, "Renamed", row["slug"], row["created_at"])
    assert (await storage.get_tenant(tenant))["rate_limit_rpm"] == 1200

    clear_tenant_id()
    response = await api.patch(f"/api/tenants/{tenant}", json={"name": "Again"}, headers=await _platform_admin())
    assert response.status_code == 200
    assert response.json()["data"]["name"] == "Again"
    assert response.json()["data"]["rate_limit_rpm"] == 1200


async def test_setting_the_limit_of_no_tenant_returns_false():
    assert await storage.set_tenant_rate_limit(f"none-{uuid.uuid4().hex[:8]}", 5) is False


async def test_a_new_tenant_has_no_limit_of_its_own(api, auth_on):
    slug = f"rl-{uuid.uuid4().hex[:10]}"
    clear_tenant_id()

    response = await api.post("/api/tenants", json={"name": "New", "slug": slug}, headers=await _platform_admin())

    assert response.status_code == 201
    created = response.json()["data"]
    assert created["rate_limit_rpm"] is None
    assert (await storage.get_tenant(created["id"]))["rate_limit_rpm"] is None


async def test_creating_a_tenant_refuses_a_limit_or_any_other_key(api, auth_on):
    """Only the admin route sets a limit: a key the create body doesn't take is a 422, never ignored."""
    slug = f"rl-{uuid.uuid4().hex[:10]}"
    clear_tenant_id()

    response = await api.post(
        "/api/tenants", json={"name": "New", "slug": slug, "rate_limit_rpm": 5}, headers=await _platform_admin(),
    )

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "rate_limit_rpm"]
    assert not [t for t in await storage.list_tenants() if t["slug"] == slug]
