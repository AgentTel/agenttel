"""The first-run ingest key (/api/onboarding/first-app-key), the OTLP endpoint it comes
with, and what ingest records about keys: last_used_at and the keys it turned away."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from agenttel_server.api.onboarding import otlp_endpoint, otlp_network
from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform import ingest_keys, ingest_rejections, secret_box
from agenttel_server.platform.ingest_keys import hash_ingest_key
from agenttel_server.platform.ingest_rejections import rejected_keys
from agenttel_server.platform.redis_client import redis_client

URL = "/api/onboarding/first-app-key"


@pytest.fixture
def ingest_auth_on():
    """Ingest needs a key; the rest of the app keeps auth off (the ``client`` fixture's admin)."""
    with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
        mock_settings.auth_enabled = True
        yield


async def _row(key_id: str) -> dict:
    async with storage.db.execute("SELECT * FROM ingest_keys WHERE id = ?", (key_id,)) as cur:
        return dict(await cur.fetchone())


async def _send_span(client: AsyncClient, raw_key: str) -> None:
    resp = await client.post(
        "/api/ingest/spans",
        json={"spans": [{"service_name": "checkout", "operation_name": "POST /pay", "duration_ms": 12.0}]},
        headers={"X-AgentTel-API-Key": raw_key},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["processed"] == 1


# --- creating it ----------------------------------------------------------------------


async def test_post_creates_the_key_once(client: AsyncClient):
    first = await client.post(URL)
    assert first.status_code == 200, first.text
    assert first.headers["Cache-Control"] == "no-store"
    made = first.json()["data"]
    assert made["created"] is True
    assert made["name"] == "first-app"
    assert made["raw_key"].startswith("at_") and made["key_prefix"] == made["raw_key"][:12]
    until = datetime.fromisoformat(made["revealable_until"])
    assert timedelta(hours=23, minutes=59) < until - datetime.now(timezone.utc) <= timedelta(hours=24)
    assert made["otlp_endpoint"] == "http://test:4318"

    again = (await client.post(URL)).json()["data"]
    assert again["created"] is False
    assert (again["id"], again["raw_key"]) == (made["id"], made["raw_key"])  # still shown: no span yet

    keys = (await client.get("/api/data-sources")).json()["data"]
    assert [k["id"] for k in keys if k["name"] == "first-app"] == [made["id"]]


async def test_posts_at_the_same_time_make_one_key(client: AsyncClient):
    results = [r.json()["data"] for r in await asyncio.gather(*(client.post(URL) for _ in range(5)))]
    assert sorted(r["created"] for r in results) == [False, False, False, False, True]
    assert len({r["id"] for r in results}) == 1
    assert len({r["raw_key"] for r in results}) == 1


async def test_get_is_404_before_the_key_exists(client: AsyncClient):
    resp = await client.get(URL)
    assert resp.status_code == 404


async def test_a_revoked_first_app_key_is_replaced(client: AsyncClient):
    made = (await client.post(URL)).json()["data"]
    assert (await client.delete(f"/api/data-sources/keys/{made['id']}")).status_code == 200
    row = await _row(made["id"])
    assert row["reveal_ciphertext"] is None and row["reveal_until"] is None  # a revoked key is never shown

    assert (await client.get(URL)).status_code == 404
    replaced = (await client.post(URL)).json()["data"]
    assert replaced["created"] is True and replaced["id"] != made["id"]


# --- showing it again -----------------------------------------------------------------


async def test_the_raw_key_is_shown_until_the_first_span_arrives(client: AsyncClient, ingest_auth_on):
    made = (await client.post(URL)).json()["data"]
    shown = (await client.get(URL)).json()["data"]
    assert shown["raw_key"] == made["raw_key"]
    assert shown["revealable_until"] == made["revealable_until"]

    # Metrics and logs aren't spans: the key stays shown.
    resp = await client.post(
        "/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": made["raw_key"]},
    )
    assert resp.status_code == 200
    assert (await client.get(URL)).json()["data"]["raw_key"] == made["raw_key"]

    await _send_span(client, made["raw_key"])
    after = (await client.get(URL)).json()["data"]
    assert after["id"] == made["id"]
    assert after["raw_key"] is None and after["revealable_until"] is None
    row = await _row(made["id"])
    assert row["reveal_ciphertext"] is None and row["reveal_until"] is None  # gone for good

    await _send_span(client, made["raw_key"])  # the key itself keeps working
    again = (await client.post(URL)).json()["data"]
    assert again["created"] is False and again["id"] == made["id"] and again["raw_key"] is None


async def test_the_first_span_discards_the_copy_with_one_update(client: AsyncClient, ingest_auth_on, monkeypatch):
    made = (await client.post(URL)).json()["data"]
    calls: list[str] = []
    real = storage.discard_ingest_key_reveal

    async def counting(key_id: str) -> bool:
        calls.append(key_id)
        return await real(key_id)

    monkeypatch.setattr(storage, "discard_ingest_key_reveal", counting)
    for _ in range(3):  # the cached key row still says a copy is waiting
        await _send_span(client, made["raw_key"])
    assert calls == [made["id"]]


async def test_the_raw_key_is_gone_after_24_hours(client: AsyncClient, monkeypatch):
    made = (await client.post(URL)).json()["data"]
    later = datetime.now(timezone.utc) + timedelta(hours=24, seconds=1)
    monkeypatch.setattr(ingest_keys, "_utcnow", lambda: later)

    shown = (await client.get(URL)).json()["data"]
    assert shown["id"] == made["id"]
    assert shown["raw_key"] is None and shown["revealable_until"] is None
    row = await _row(made["id"])
    assert row["reveal_ciphertext"] is None and row["reveal_until"] is None


async def test_the_worker_sweep_discards_copies_whose_time_is_up(client: AsyncClient):
    made = (await client.post(URL)).json()["data"]
    assert await storage.discard_expired_ingest_key_reveals(datetime.now(timezone.utc)) >= 0
    assert (await _row(made["id"]))["reveal_ciphertext"] is not None  # not yet

    assert await storage.discard_expired_ingest_key_reveals(datetime.now(timezone.utc) + timedelta(hours=25)) >= 1
    row = await _row(made["id"])
    assert row["reveal_ciphertext"] is None and row["reveal_until"] is None


async def test_the_raw_key_is_never_stored_in_plaintext(client: AsyncClient):
    made = (await client.post(URL)).json()["data"]
    row = await _row(made["id"])
    assert all(made["raw_key"] not in str(value) for value in row.values())
    assert row["key_hash"] == hash_ingest_key(made["raw_key"])
    # The copy is the server's settings encryption, under its own purpose.
    assert secret_box.decrypt(secret_box.INGEST_KEY_REVEAL, row["reveal_ciphertext"]) == made["raw_key"]
    with pytest.raises(secret_box.InvalidToken):
        secret_box.decrypt(secret_box.LLM_API_KEY, row["reveal_ciphertext"])


async def test_a_copy_that_no_longer_decrypts_is_discarded(client: AsyncClient, monkeypatch):
    made = (await client.post(URL)).json()["data"]
    monkeypatch.setattr(settings, "jwt_secret_key", "a-different-secret-after-a-change")
    shown = (await client.get(URL)).json()["data"]
    assert shown["raw_key"] is None
    assert (await _row(made["id"]))["reveal_ciphertext"] is None


# --- who sees it ----------------------------------------------------------------------


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_non_admins_get_403(client: AsyncClient, as_role, role):
    headers = await as_role(role)
    assert (await client.post(URL, headers=headers)).status_code == 403
    assert (await client.get(URL, headers=headers)).status_code == 403


async def test_admins_get_the_key(client: AsyncClient, as_role):
    headers = await as_role(Role.ADMIN)
    made = await client.post(URL, headers=headers)
    assert made.status_code == 200 and made.json()["data"]["raw_key"].startswith("at_")
    assert (await client.get(URL, headers=headers)).json()["data"]["raw_key"] == made.json()["data"]["raw_key"]


async def test_a_read_only_demo_never_returns_the_raw_key(client: AsyncClient, monkeypatch):
    kept_before = (await client.post(URL)).json()["data"]  # made before the demo mode was on
    monkeypatch.setattr(settings, "read_only_demo", True)
    shown = (await client.get(URL)).json()["data"]
    assert shown["id"] == kept_before["id"]
    assert shown["raw_key"] is None and shown["revealable_until"] is None
    # Making one is a change: the demo refuses it before the route runs.
    refused = await client.post(URL)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "read_only_demo"


async def test_a_read_only_demo_never_keeps_a_copy_of_a_key_it_makes(client: AsyncClient, monkeypatch):
    """The route alone, past the middleware that refuses the request: the key is made, never kept."""
    from starlette.responses import Response

    from agenttel_server.api.onboarding import create_first_app_key
    from agenttel_server.auth.models import UserResponse

    admin = UserResponse(id="a", username="a", email="a@test.local", role=Role.ADMIN, created_at="2026-10-29")
    monkeypatch.setattr(settings, "read_only_demo", True)
    made = (await create_first_app_key(_request(), Response(), admin))["data"]
    assert made["created"] is True
    assert made["raw_key"] is None and made["revealable_until"] is None
    assert (await _row(made["id"]))["reveal_ciphertext"] is None  # never kept at all


# --- otlp_endpoint ----------------------------------------------------------------------


def _request(host: str = "localhost:3000", **headers: str) -> Request:
    raw = [(b"host", host.encode())] + [
        (name.replace("_", "-").lower().encode(), value.encode()) for name, value in headers.items()
    ]
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": raw,
                    "scheme": "http", "server": ("backend", 8000)})


def test_otlp_endpoint_prefers_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "public_otlp_endpoint", "https://otlp.example.com/")
    assert otlp_endpoint(_request(X_Forwarded_Proto="https", X_Forwarded_Host="app.example.com")) == (
        "https://otlp.example.com"
    )


def test_otlp_endpoint_behind_a_proxy_is_the_proxy_origin(monkeypatch):
    monkeypatch.setattr(settings, "public_otlp_endpoint", "")
    request = _request("backend:8000", X_Forwarded_Proto="https", X_Forwarded_Host="agenttel.example.com")
    assert otlp_endpoint(request) == "https://agenttel.example.com"  # no ingest port: /v1/* is proxied
    chained = _request(X_Forwarded_Proto="https, http", X_Forwarded_Host="agenttel.example.com:8443, inner")
    assert otlp_endpoint(chained) == "https://agenttel.example.com:8443"


def test_otlp_endpoint_otherwise_is_the_ingest_port_on_the_request_host(monkeypatch):
    monkeypatch.setattr(settings, "public_otlp_endpoint", "")
    assert otlp_endpoint(_request("localhost:3000")) == "http://localhost:4318"
    assert otlp_endpoint(_request("192.168.1.20")) == "http://192.168.1.20:4318"
    assert otlp_endpoint(_request("[::1]:3000")) == "http://[::1]:4318"
    # Only one of the two forwarded headers, or values that aren't a scheme and a host: ignored.
    assert otlp_endpoint(_request(X_Forwarded_Proto="https")) == "http://localhost:4318"
    assert otlp_endpoint(_request(X_Forwarded_Proto="javascript", X_Forwarded_Host="x.com")) == "http://localhost:4318"
    assert otlp_endpoint(_request(X_Forwarded_Proto="https", X_Forwarded_Host="x.com/evil")) == "http://localhost:4318"


def test_otlp_endpoint_follows_the_port_the_install_chose(monkeypatch):
    monkeypatch.setattr(settings, "public_otlp_endpoint", "")
    monkeypatch.setattr(settings, "otlp_port", 14318)
    assert otlp_endpoint(_request("localhost:13000")) == "http://localhost:14318"


@pytest.mark.parametrize("endpoint,needed", [
    ("http://localhost:4318", True),
    ("http://127.0.0.1:14318", True),
    ("http://[::1]:4318", True),
    ("http://192.168.1.20:4318", False),  # reached from a container as from anywhere else
    ("https://agenttel.example.com", False),
])
def test_a_container_needs_the_network_only_where_the_endpoint_is_loopback(monkeypatch, endpoint, needed):
    monkeypatch.setattr(settings, "otlp_network", "agenttel-otlp")
    assert otlp_network(endpoint) == ("agenttel-otlp" if needed else None)


def test_an_install_without_the_network_names_none(monkeypatch):
    monkeypatch.setattr(settings, "otlp_network", "")
    assert otlp_network("http://localhost:4318") is None


# --- last_used_at -----------------------------------------------------------------------


async def test_last_used_at_is_written_at_most_once_a_minute(client: AsyncClient, ingest_auth_on, monkeypatch):
    created = (await client.post("/api/data-sources/keys", json={"name": "app"})).json()["data"]
    key_id, raw_key = created["key"]["id"], created["raw_key"]
    clock = [5000.0]
    monkeypatch.setattr(ingest_keys, "_monotonic", lambda: clock[0])
    writes: list[str] = []
    real = storage.touch_ingest_key

    async def counting(kid: str, used_at: datetime) -> None:
        writes.append(kid)
        await real(kid, used_at)

    monkeypatch.setattr(storage, "touch_ingest_key", counting)

    def listed() -> dict:
        return next(k for k in keys if k["id"] == key_id)

    keys = (await client.get("/api/data-sources")).json()["data"]
    assert listed()["last_used_at"] is None

    for _ in range(3):
        await _send_span(client, raw_key)
    assert writes == [key_id]
    keys = (await client.get("/api/data-sources")).json()["data"]
    first_use = datetime.fromisoformat(listed()["last_used_at"])
    assert datetime.now(timezone.utc) - first_use < timedelta(minutes=1)

    clock[0] += 59
    await _send_span(client, raw_key)
    assert writes == [key_id]
    clock[0] += 2
    await _send_span(client, raw_key)
    assert writes == [key_id, key_id]
    keys = (await client.get("/api/data-sources")).json()["data"]
    assert datetime.fromisoformat(listed()["last_used_at"]) >= first_use


# --- rejected_recent ----------------------------------------------------------------------


@pytest.fixture
async def no_rejections():
    await rejected_keys.clear()
    yield
    await rejected_keys.clear()


@pytest.fixture
async def with_redis():
    """Redis connected, as in compose (the test app's lifespan doesn't run); closed again after."""
    initialized_here = False
    if not redis_client.configured:
        await redis_client.initialize(settings.redis_url)
        initialized_here = True
    assert redis_client.configured
    await rejected_keys.clear()
    yield
    await rejected_keys.clear()
    if initialized_here:
        with contextlib.suppress(Exception):
            await redis_client.close()
        redis_client._client = None


@pytest.fixture
async def platform_admin_client():
    """No X-Test-Tenant: the auth-off admin is in the platform tenant ("default")."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def _rejected(client: AsyncClient) -> dict | None:
    resp = await client.get("/api/onboarding/verify-telemetry")
    assert resp.status_code == 200
    return resp.json()["data"]["rejected_recent"]


async def test_rejected_keys_show_8_character_prefixes_and_never_the_key(
    client: AsyncClient, platform_admin_client: AsyncClient, ingest_auth_on, with_redis,
):
    bad_key = f"at_{secrets.token_hex(24)}"
    resp = await client.post("/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": bad_key})
    assert resp.status_code == 401
    short = await client.post("/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": "at_x"})
    assert short.status_code == 401

    body = (await platform_admin_client.get("/api/onboarding/verify-telemetry")).text
    rejected = await _rejected(platform_admin_client)
    assert rejected == {"count": 2, "window_minutes": 5, "key_prefixes": [bad_key[:8]]}
    assert bad_key not in body and bad_key[:9] not in body
    assert "at_x" not in rejected["key_prefixes"]  # 8 characters or fewer: no prefix at all

    # Redis holds the prefix only.
    stored = [await redis_client.hgetall(k) async for k in redis_client.client.scan_iter("agenttel:ingest:rejected:*")]
    assert stored and all(bad_key[:9] not in f"{fields}" for fields in stored)


async def test_the_api_process_sees_what_an_ingest_process_turned_away(with_redis):
    ingest_process, api_process = ingest_rejections.RejectedKeys(), ingest_rejections.RejectedKeys()
    bad_key = f"at_{secrets.token_hex(24)}"
    await ingest_process.record(bad_key)
    assert await api_process.recent() == {"count": 1, "window_minutes": 5, "key_prefixes": [bad_key[:8]]}


async def test_rejected_keys_keep_at_most_10_prefixes(
    client: AsyncClient, platform_admin_client: AsyncClient, ingest_auth_on, no_rejections,
):
    for i in range(12):
        bad_key = f"at_{i:02d}{secrets.token_hex(20)}"
        await client.post("/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": bad_key})
    rejected = await _rejected(platform_admin_client)
    assert rejected["count"] == 12
    assert len(rejected["key_prefixes"]) == 10
    assert all(len(p) == 8 for p in rejected["key_prefixes"])


async def test_revoked_keys_count_as_rejected(
    client: AsyncClient, platform_admin_client: AsyncClient, ingest_auth_on, no_rejections,
):
    created = (await client.post("/api/data-sources/keys", json={"name": "old"})).json()["data"]
    await client.delete(f"/api/data-sources/keys/{created['key']['id']}")
    resp = await client.post(
        "/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": created["raw_key"]},
    )
    assert resp.status_code == 401
    assert (await _rejected(platform_admin_client))["key_prefixes"] == [created["raw_key"][:8]]


async def test_rejected_keys_are_for_platform_admins_only(
    client: AsyncClient, platform_admin_client: AsyncClient, no_rejections,
):
    await rejected_keys.record(f"at_{secrets.token_hex(24)}")
    assert (await _rejected(platform_admin_client))["count"] == 1
    assert await _rejected(client) is None  # the admin of another tenant: server-wide data isn't theirs


async def _token(role: Role, tenant_id: str) -> dict[str, str]:
    import uuid

    from agenttel_server.auth.jwt import JWTManager
    from agenttel_server.auth.models import UserCreate
    from agenttel_server.auth.storage import auth_storage

    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant_id,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant_id)
    return {"Authorization": f"Bearer {token}"}


async def test_signed_in_only_the_platform_admin_sees_rejected_keys(
    client: AsyncClient, as_role, isolated_test_tenant, no_rejections,
):
    await as_role(Role.ADMIN)  # turns auth on
    await rejected_keys.record(f"at_{secrets.token_hex(24)}")
    for headers in (await _token(Role.VIEWER, "default"), await _token(Role.ADMIN, isolated_test_tenant)):
        resp = await client.get("/api/onboarding/verify-telemetry", headers=headers)
        assert resp.status_code == 200
        assert resp.json()["data"]["rejected_recent"] is None
    resp = await client.get("/api/onboarding/verify-telemetry", headers=await _token(Role.ADMIN, "default"))
    assert resp.json()["data"]["rejected_recent"]["count"] == 1


async def test_without_redis_this_process_keeps_the_last_minutes(monkeypatch):
    class NoRedis:
        configured = False

    monkeypatch.setattr(ingest_rejections, "redis_client", NoRedis())
    keys = ingest_rejections.RejectedKeys()
    clock = [1_800_000_000.0]
    monkeypatch.setattr(keys, "_now", lambda: clock[0])
    await keys.record("at_aaaaa" + "0" * 40)
    clock[0] += 60
    await keys.record("at_bbbbb" + "0" * 40)
    assert await keys.recent() == {"count": 2, "window_minutes": 5, "key_prefixes": ["at_bbbbb", "at_aaaaa"]}
    clock[0] += 5 * 60
    assert (await keys.recent())["key_prefixes"] == ["at_bbbbb"]  # the first one's minute has left the window
    clock[0] += 60
    assert await keys.recent() == {"count": 0, "window_minutes": 5, "key_prefixes": []}
