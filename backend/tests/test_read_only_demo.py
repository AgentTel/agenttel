"""READ_ONLY_DEMO: every change refused in one place, visitors signed in as a
viewer of the install's own tenant, sign-in and ingest still working.

The forbidden_role 403 outside a demo: test_tenant_boundaries.py."""

from __future__ import annotations

import re
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import ANY

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agenttel_server.auth import dependencies
from agenttel_server.auth.dependencies import DEMO_VIEWER_ID, PLATFORM_TENANT
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import Settings, settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.middleware.rate_limit import RateLimitMiddleware
from agenttel_server.middleware.read_only_demo import demo_allows
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.ingest_keys import ensure_first_app_key, new_ingest_key
from agenttel_server.ws.events import event_bus
from tests.test_tenant_isolation_sweep import _seed_tenant_a

REFUSED = {
    "data": None,
    "error": {"code": "read_only_demo", "message": "This is a read-only demo"},
    "detail": "This is a read-only demo",
}
WRITE_METHODS = ("post", "put", "patch", "delete")
# The changes a demo still takes: signing in, and telemetry with an ingest key.
ALLOWED_ROUTES = {"/api/auth/login", "/api/auth/ws-ticket", "/api/ingest/spans", "/v1/traces", "/v1/logs", "/v1/metrics"}
ADMIN_ONLY_READS = {
    "/api/auth/users", "/api/team/users", "/api/onboarding/first-app-key",
    "/api/admin/stats", "/api/admin/tenants", "/api/tenants",
}


@pytest.fixture
async def demo(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "read_only_demo", True)
    await auth_storage.initialize(storage.db)


async def _user(role: Role, tenant: str = PLATFORM_TENANT, password: str = "a-test-password-1"):
    """A real user and a bearer header for them."""
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password=password, email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return user, {"Authorization": f"Bearer {token}"}


async def _ingest_key(tenant: str) -> tuple[str, str]:
    """A raw ingest key for the tenant, and its hash."""
    raw_key, key_hash = new_ingest_key()
    await storage.save_ingest_key(
        key_id=str(uuid.uuid4()), name="demo-traffic", key_hash=key_hash, key_prefix=raw_key[:12],
        client_name="quickstart", environment="demo", rate_limit_rpm=6000,
        created_at=datetime.now(timezone.utc).isoformat(), tenant_id=tenant,
    )
    return raw_key, key_hash


async def _channels() -> set[str]:
    """A Slack channel with a webhook URL and a token; returns the secrets."""
    webhook = f"https://hooks.slack.com/services/T0DEMO/B0DEMO/{uuid.uuid4().hex}"
    token = f"xoxb-demo-{uuid.uuid4().hex}"
    await storage.save_channel(NotificationChannel(
        id=str(uuid.uuid4()), name="ops-alerts", channel_type="slack",
        config={"webhook_url": webhook, "token": token, "channel": "#ops"},
    ))
    return {webhook, token}


def _clear_rate_limits() -> None:
    """A sweep sends over a hundred requests in a few seconds; a 429 would hide the answer."""
    obj = app.middleware_stack
    while obj is not None:
        if isinstance(obj, RateLimitMiddleware):
            obj._buckets.clear()
        obj = getattr(obj, "app", None)


def _url(path: str) -> str:
    return re.sub(r"{[^}]+}", "x", path)


# --- every change refused ---------------------------------------------------------------


async def test_every_route_that_changes_something_is_refused(client, demo):
    refused, allowed = [], set()
    for path, ops in app.openapi()["paths"].items():
        for method in WRITE_METHODS:
            if method not in ops:
                continue
            _clear_rate_limits()
            resp = await client.request(method.upper(), _url(path))  # no body: refused before validation
            if demo_allows(method.upper(), path):
                allowed.add(path)
                assert "read_only_demo" not in resp.text, f"{method.upper()} {path}"
                continue
            assert resp.status_code == 403, f"{method.upper()} {path}: {resp.status_code}"
            assert resp.json() == REFUSED, f"{method.upper()} {path}"
            refused.append(path)

    # The sweep really covered the API: the core alone has about 75 such routes, and
    # installed plugins add more.
    assert len(refused) > 60
    assert {"/api/slos", "/api/auth/signup", "/api/auth/password", "/api/agents/{agent_id}/start"} <= set(refused)
    assert allowed == ALLOWED_ROUTES


async def test_the_refusal_body_is_exactly_the_contract(client, demo):
    resp = await client.post("/api/slos", json={})
    assert resp.status_code == 403
    assert resp.json() == REFUSED
    assert resp.headers["content-type"] == "application/json"


async def test_a_refusal_carries_cors_headers(client, demo):
    """Refused inside CORS, so a browser on another allowed origin can read why."""
    origin = settings.cors_allowed_origins.split(",")[0]
    resp = await client.post("/api/slos", json={}, headers={"Origin": origin})
    assert resp.status_code == 403 and resp.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize("path", ["/mcp", "/api/not-a-route", "/v2/traces"])
async def test_paths_outside_the_api_routes_are_refused_too(client, demo, path):
    """POST /mcp can create SLOs: the demo refuses changes on every path, mounted or not."""
    resp = await client.post(path, json={})
    assert resp.status_code == 403 and resp.json() == REFUSED


SAMPLE_CHANGES = [
    ("POST", "/api/slos", {"service_name": "checkout", "operation_name": "POST /pay", "target": 0.999}),
    ("PUT", "/api/settings/llm", {"provider": "openai"}),
    ("PATCH", "/api/agents/slo-agent/config", {"policy": "auto-approve"}),
    ("DELETE", "/api/data-sources/keys/some-key", None),
    ("POST", "/api/approvals/some-request", {"approved": True}),
    ("POST", "/api/auth/api-keys", {"name": "mine"}),
    ("POST", "/api/auth/register", {"username": "someone", "password": "a-test-password-1", "email": "s@x.test"}),
    ("POST", "/api/team/users", {"username": "someone", "email": "s@x.test", "role": "viewer"}),
]


@pytest.mark.parametrize("role", [Role.ADMIN, Role.OPERATOR, Role.VIEWER, None])
async def test_no_role_can_change_anything(client, demo, role):
    headers = (await _user(role))[1] if role else {}  # None: the demo viewer
    for method, path, body in SAMPLE_CHANGES:
        resp = await client.request(method, path, json=body, headers=headers)
        assert resp.status_code == 403 and resp.json() == REFUSED, f"{role} {method} {path}"


async def test_a_refused_change_leaves_everything_as_it_was(client, demo, isolated_test_tenant):
    raw_key, _ = await _ingest_key(isolated_test_tenant)
    _, admin = await _user(Role.ADMIN, isolated_test_tenant)
    before = (await client.get("/api/data-sources", headers=admin)).json()["data"]
    [key] = before

    assert (await client.post("/api/data-sources/keys", json={"name": "new"}, headers=admin)).status_code == 403
    assert (await client.delete(f"/api/data-sources/keys/{key['id']}", headers=admin)).status_code == 403

    assert (await client.get("/api/data-sources", headers=admin)).json()["data"] == before
    spans = {"spans": [{"service_name": "checkout", "operation_name": "POST /pay", "duration_ms": 12.0}]}
    resp = await client.post("/api/ingest/spans", json=spans, headers={"X-AgentTel-API-Key": raw_key})
    assert resp.status_code == 200  # the key still works


# --- what still works ---------------------------------------------------------------------


async def test_ingest_with_an_ingest_key_is_accepted(client, demo, isolated_test_tenant):
    raw_key, _ = await _ingest_key(isolated_test_tenant)
    key = {"X-AgentTel-API-Key": raw_key}
    spans = {"spans": [{"service_name": "checkout", "operation_name": "POST /pay", "duration_ms": 12.0}]}

    resp = await client.post("/api/ingest/spans", json=spans, headers=key)
    assert resp.status_code == 200 and resp.json()["data"]["processed"] == 1
    assert (await client.post("/v1/traces", json={"resourceSpans": []}, headers=key)).status_code == 200
    assert (await client.post("/v1/logs", json={"resourceLogs": []}, headers=key)).status_code == 200
    assert (await client.post("/v1/metrics", json={"resourceMetrics": []}, headers=key)).status_code == 200
    # Still the ingest key that lets it in, not the demo.
    assert (await client.post("/v1/traces", json={"resourceSpans": []})).status_code == 401


async def test_signing_in_works_and_a_signed_in_user_still_cant_change_anything(client, demo):
    user, _ = await _user(Role.ADMIN, password="a-test-password-1")
    resp = await client.post("/api/auth/login", json={"username": user.username, "password": "a-test-password-1"})
    assert resp.status_code == 200, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}

    me = (await client.get("/api/auth/me", headers=headers)).json()
    assert me["id"] == user.id and me["role"] == "admin"
    changed = await client.post(
        "/api/auth/password", json={"current_password": "a-test-password-1", "new_password": "another-password-2"},
        headers=headers,
    )
    assert changed.status_code == 403 and changed.json() == REFUSED
    # The old password still signs in.
    again = await client.post("/api/auth/login", json={"username": user.username, "password": "a-test-password-1"})
    assert again.status_code == 200
    # Wrong credentials are the login route's answer, not the demo's.
    wrong = await client.post("/api/auth/login", json={"username": user.username, "password": "nope-nope-nope"})
    assert wrong.status_code == 401


async def test_there_is_no_sign_up(client, demo, monkeypatch):
    monkeypatch.setattr(settings, "signup_enabled", True)
    resp = await client.post("/api/auth/signup", json={
        "name": "Visitor", "email": f"{uuid.uuid4().hex[:6]}@x.test",
        "password": "a-test-password-1", "company_name": "Visitors Inc",
    })
    assert resp.status_code == 403 and resp.json() == REFUSED
    assert (await client.get("/api/auth/status")).json()["data"]["signup_enabled"] is False


# --- /api/auth/status ---------------------------------------------------------------------


async def test_auth_status_says_whether_this_is_a_read_only_demo(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    status = (await client.get("/api/auth/status")).json()
    assert status["error"] is None
    assert status["data"] == {
        "auth_enabled": True, "signup_enabled": False, "read_only_demo": False, "quickstart_url": None,
        "first_run": ANY,  # tests/test_auth_status_first_run.py
    }

    monkeypatch.setattr(settings, "read_only_demo", True)
    monkeypatch.setattr(settings, "quickstart_url", "https://example.test/quickstart")
    assert (await client.get("/api/auth/status")).json()["data"] == {
        "auth_enabled": True, "signup_enabled": False, "read_only_demo": True,
        "quickstart_url": "https://example.test/quickstart", "first_run": False,
    }


def test_a_read_only_demo_needs_auth():
    with pytest.raises(ValueError, match="READ_ONLY_DEMO needs AUTH_ENABLED=true"):
        Settings(read_only_demo=True, auth_enabled=False)
    assert Settings(read_only_demo=True, auth_enabled=True).read_only_demo is True


def test_a_blank_quickstart_url_is_none(monkeypatch):
    monkeypatch.setenv("QUICKSTART_URL", "")  # docker-compose.yml passes ${QUICKSTART_URL:-}
    assert Settings().quickstart_url is None
    monkeypatch.setenv("QUICKSTART_URL", " https://example.test/quickstart ")
    assert Settings().quickstart_url == "https://example.test/quickstart"
    monkeypatch.delenv("QUICKSTART_URL")
    assert Settings().quickstart_url is None


# --- the demo viewer ----------------------------------------------------------------------


async def test_a_visitor_without_credentials_is_the_demo_viewer(client, demo):
    me = await client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json() | {"created_at": None} == {
        "id": DEMO_VIEWER_ID, "username": DEMO_VIEWER_ID, "email": "demo-viewer@localhost",
        "role": "viewer", "tenant_id": PLATFORM_TENANT, "created_at": None, "is_active": True,
        "is_platform_admin": False,
    }
    assert (await client.get("/api/services")).status_code == 200


async def test_without_the_demo_a_visitor_without_credentials_is_turned_away(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    assert (await client.get("/api/auth/me")).status_code == 401
    assert (await client.get("/api/services")).status_code == 401


async def test_bad_credentials_are_still_refused_in_the_demo(client, demo):
    """Only a visitor with no credentials is the demo viewer; a bad token is a 401."""
    assert (await client.get("/api/auth/me", headers={"Authorization": "Bearer not-a-token"})).status_code == 401
    assert (await client.get("/api/auth/me", headers={"X-API-Key": "at_not-a-key"})).status_code == 401


async def test_every_read_works_for_the_demo_viewer_and_shows_no_secret(
    client, demo, isolated_test_tenant, monkeypatch,
):
    """Every GET without path parameters, as a visitor with no credentials: never a 401,
    admin-only reads a 403 forbidden_role, and no key or secret in any answer."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the demo shows this test's tenant
    raw_key, key_hash = await _ingest_key(isolated_test_tenant)
    first_app, _ = await ensure_first_app_key(keep_copy=True)
    secrets_ = {raw_key, key_hash, first_app.raw_key, settings.jwt_secret_key} | await _channels()
    assert None not in secrets_

    forbidden, swept = set(), 0
    for path, ops in app.openapi()["paths"].items():
        if "get" not in ops or "{" in path:
            continue
        _clear_rate_limits()
        try:
            resp = await client.get(path)
        except Exception:  # noqa: S112 - failed past the login: nothing to show, nothing to leak
            continue
        swept += 1
        assert resp.status_code != 401, f"GET {path}"
        if resp.status_code == 403:
            assert resp.json()["error"]["code"] == "forbidden_role", f"GET {path}"
            forbidden.add(path)
        leaked = [s for s in secrets_ if s in resp.text]
        assert not leaked, f"GET {path} showed a secret"

    assert swept > 50
    assert forbidden >= ADMIN_ONLY_READS


@pytest.mark.parametrize(("path", "message"), [
    ("/api/auth/users", "Requires role: admin"),
    ("/api/team/users", "Requires a signed-in account"),
    ("/api/onboarding/first-app-key", "Requires role: admin"),
    ("/api/tenants", "Requires role: platform admin"),
    ("/api/admin/tenants", "Requires role: platform admin"),
    ("/api/ingest/stats/tenant/another-tenant", "Requires role: platform admin"),
    ("/api/ingest/stats/tenant/another-tenant/monthly?month=2026-10", "Requires role: platform admin"),
    ("/api/ingest/stats/tenant/another-tenant/history", "Requires role: platform admin"),
])
async def test_the_demo_viewer_cant_read_what_admins_read(client, demo, path, message):
    resp = await client.get(path)
    assert resp.status_code == 403
    assert resp.json() == {"data": None, "error": {"code": "forbidden_role", "message": message}, "detail": message}


async def test_the_llm_key_never_reaches_the_demo_viewer(client, demo, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "sk-demo-llm-key-must-not-appear")
    resp = await client.get("/api/settings/llm")
    assert resp.status_code == 200 and resp.json()["data"]["api_key_set"] is True
    assert "sk-demo-llm-key" not in resp.text


@pytest.mark.parametrize("auth_enabled", [True, False])
async def test_the_llm_base_url_never_reaches_the_demo_viewer(client, demo, monkeypatch, auth_enabled):
    monkeypatch.setattr(settings, "auth_enabled", auth_enabled)
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_base_url", "https://gateway.test/t/s3cret/v1")
    resp = await client.get("/api/settings/llm")
    assert resp.status_code == 200
    assert resp.json()["data"]["base_url"] is None and resp.json()["data"]["base_url_set"] is True
    assert "gateway.test" not in resp.text


@pytest.mark.parametrize("role", [Role.ADMIN, None])
async def test_the_demo_shows_notification_channels_without_their_config(
    client, demo, isolated_test_tenant, monkeypatch, role,
):
    """Webhook URLs and tokens are the keys to a team's Slack: a demo shows a channel's
    name and type, and ``config`` and ``config_display`` are ``{}``, whoever asks."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    secrets_ = await _channels()
    headers = (await _user(Role.ADMIN, isolated_test_tenant))[1] if role else {}

    stored = (await client.get("/api/notifications/channels", headers=headers)).json()["data"]
    assert [(c["channel_type"], c["config"], c["config_display"]) for c in stored] == [("slack", {}, {})]
    stored_one = await client.get(f"/api/notifications/channels/{stored[0]['id']}", headers=headers)
    assert stored_one.status_code == 200
    assert stored_one.json()["data"]["config"] == {} and stored_one.json()["data"]["config_display"] == {}
    for resp_text in (str(stored), stored_one.text):
        assert not [s for s in secrets_ if s in resp_text]
        assert "hooks.slack.com" not in resp_text  # not even the masked host


async def test_the_demo_shows_a_failed_send_without_its_note(client, demo, isolated_test_tenant, monkeypatch):
    """A failure's note can name a channel's host, which the demo hides everywhere else."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    set_tenant_id(isolated_test_tenant)
    await storage.save_notification(
        NotificationRecord(id=uuid.uuid4().hex, channel_type="webhook", recipient="ops", subject="S", body="B", status="failed", note="Couldn't reach hook.private.test"),
    )

    resp = await client.get("/api/notifications")

    assert resp.status_code == 200
    assert [(r["status"], r["note"]) for r in resp.json()["data"]] == [("failed", None)]
    assert "hook.private.test" not in resp.text


async def test_an_admin_in_the_demo_never_sees_the_first_app_key(client, demo, isolated_test_tenant):
    made, _ = await ensure_first_app_key(keep_copy=True)  # kept, as before the demo was turned on
    assert made.raw_key
    _, admin = await _user(Role.ADMIN, isolated_test_tenant)
    shown = await client.get("/api/onboarding/first-app-key", headers=admin)
    assert shown.status_code == 200
    assert shown.json()["data"]["raw_key"] is None and shown.json()["data"]["revealable_until"] is None
    assert made.raw_key not in shown.text


# --- WebSocket ----------------------------------------------------------------------------


def _publish(tenant_id: str) -> None:
    import asyncio

    loop = asyncio.new_event_loop()
    loop.run_until_complete(event_bus.publish("incident_created", {"id": "inc-1"}, tenant_id=tenant_id))
    loop.close()


def _until(condition) -> None:
    for _ in range(200):
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_a_visitor_watches_events_without_a_token_and_its_messages_do_nothing(monkeypatch):
    """/ws/events only sends: what a client sends is dropped, so there's nothing to refuse."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "read_only_demo", True)
    before = event_bus.client_count
    with TestClient(app).websocket_connect("/ws/events") as ws:
        _until(lambda: event_bus.client_count == before + 1)
        ws.send_json({"type": "approve", "approval_id": "some-request", "approved": True})
        ws.send_text("stop slo-agent")
        _publish(PLATFORM_TENANT)  # the install's own tenant
        assert ws.receive_json()["type"] == "incident_created"  # no answer to the messages, just events
        assert event_bus.client_count == before + 1


def test_without_the_demo_a_socket_without_a_token_is_closed(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    with pytest.raises(WebSocketDisconnect) as closed, TestClient(app).websocket_connect("/ws/events") as ws:
        ws.receive_json()
    assert closed.value.code == 4001


# --- reading changes nothing --------------------------------------------------------------


async def _rows(pool, tenant: str) -> dict[str, int]:
    """The tenant's rows in every table with a tenant_id: services, operations, SLOs and
    their budgets, health scores, incidents, approvals, audit, agent memory, notifications..."""
    async with pool.acquire() as conn:
        tables = [r["table_name"] for r in await conn.fetch(
            "SELECT DISTINCT table_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND column_name = 'tenant_id' ORDER BY table_name"
        )]
        return {
            table: await conn.fetchval(f'SELECT count(*) FROM "{table}" WHERE tenant_id = $1', tenant)  # noqa: S608 - names from the schema
            for table in tables
        }


@pytest.mark.parametrize("role", [None, Role.ADMIN])
async def test_reading_every_page_with_real_ids_writes_nothing(
    client, demo, isolated_test_tenant, monkeypatch, _pg_storage, all_agents, role,
):
    """Every GET, path parameters filled with the ids of real rows in the demo's tenant
    (a service, its operation, an SLO, an incident, every agent...), as a visitor and as
    an admin: not one row more or less in any of the tenant's tables. Pages refetch every
    few seconds, so a read that writes grows the database with every visitor."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the demo shows this test's tenant
    values = await _seed_tenant_a(isolated_test_tenant, f"sweep{uuid.uuid4().hex[:8]}")
    set_tenant_id(isolated_test_tenant)
    headers = (await _user(Role.ADMIN, isolated_test_tenant))[1] if role else {}
    tables = await _rows(_pg_storage.pool, isolated_test_tenant)
    assert {"services", "operations", "slos", "health_scores", "incidents", "audit_entries", "agent_memory"} <= set(tables)

    swept, other_tenant = 0, f"test_{uuid.uuid4().hex[:8]}"
    for path, ops in app.openapi()["paths"].items():
        if "get" not in ops:
            continue
        params = re.findall(r"{([^}]+)}", path)
        for agent_id in (all_agents if "agent_id" in params else [values["agent_id"]]):
            url = re.sub(
                r"{([^}]+)}", lambda m, a=agent_id: a if m.group(1) == "agent_id" else values.get(m.group(1), "x"), path,
            )
            _clear_rate_limits()
            try:
                resp = await client.get(url, headers=headers)
            except Exception:  # noqa: S112 - failed past the login: whatever it wrote is counted below
                continue
            swept += 1
            assert resp.status_code not in (401, 429), f"GET {url}: {resp.status_code}"
        if "tenant_id" in params and role is None:  # the visitor reads only the demo's tenant
            _clear_rate_limits()
            resp = await client.get(path.replace("{tenant_id}", other_tenant), headers=headers)
            assert resp.status_code == 403 and resp.json()["error"]["code"] == "forbidden_role", path

    assert swept > 80  # the sweep really ran over the API
    after = await _rows(_pg_storage.pool, isolated_test_tenant)
    assert {t: after[t] - n for t, n in tables.items() if after[t] != n} == {}
