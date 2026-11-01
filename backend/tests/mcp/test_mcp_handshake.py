"""The handshake a standard MCP client starts with, on POST /mcp.

    initialize ────────────────▶ the version we speak, our capabilities and name
    notifications/initialized ─▶ 202, no body
    ping ──────────────────────▶ an empty result
    GET /mcp ──────────────────▶ 405: this server opens no stream of its own

No role is needed for these: a viewer's client has to get as far as tools/list.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server import __version__
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes


@pytest.fixture
async def viewer(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    name = f"u{uuid.uuid4().hex[:10]}"
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, tenant)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def mcp():
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _initialize(version: object = "2025-06-18", **params: object) -> dict:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "c", "version": "1"}, **params},
    }


async def test_initialize_answers_with_what_the_server_speaks(mcp, viewer):
    resp = await mcp.post("/mcp", json=_initialize(), headers=viewer)

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == 1
    assert "error" not in body
    assert body["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in body["result"]["capabilities"]
    assert body["result"]["serverInfo"] == {"name": "agenttel", "version": __version__}


@pytest.mark.parametrize("asked", ["2025-06-18", "2025-03-26"])
async def test_a_version_this_server_speaks_is_the_answer(mcp, viewer, asked):
    resp = await mcp.post("/mcp", json=_initialize(asked), headers=viewer)
    assert resp.json()["result"]["protocolVersion"] == asked


@pytest.mark.parametrize("asked", ["1999-01-01", "2024-11-05", 5, None])
async def test_any_other_version_gets_the_latest_this_server_speaks(mcp, viewer, asked):
    resp = await mcp.post("/mcp", json=_initialize(asked), headers=viewer)
    assert resp.json()["result"]["protocolVersion"] == "2025-06-18"


async def test_initialize_with_params_that_arent_an_object_is_refused(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": "x"}, headers=viewer)
    assert resp.json()["error"]["code"] == -32602


async def test_a_notification_gets_no_body(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=viewer)

    assert resp.status_code == 202
    assert resp.content == b""


async def test_any_notification_gets_no_body(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}, headers=viewer)

    assert resp.status_code == 202
    assert resp.content == b""


async def test_a_notification_method_with_an_id_is_a_request_nobody_knows(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "notifications/initialized"}, headers=viewer)

    assert resp.json()["error"]["code"] == -32601
    assert resp.json()["id"] == 7


async def test_ping_answers_an_empty_result(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"}, headers=viewer)

    assert resp.json() == {"jsonrpc": "2.0", "id": 2, "result": {}}


async def test_the_whole_flow_a_client_runs(mcp, viewer):
    assert "result" in (await mcp.post("/mcp", json=_initialize(), headers=viewer)).json()
    assert (await mcp.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=viewer)).status_code == 202

    listed = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=viewer)

    assert isinstance(listed.json()["result"]["tools"], list)


async def test_this_server_opens_no_stream_on_get(mcp, viewer):
    assert (await mcp.get("/mcp", headers=viewer)).status_code == 405


async def test_the_handshake_needs_a_login(mcp, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    assert (await mcp.post("/mcp", json=_initialize())).status_code in (401, 403)


async def test_another_method_still_answers_not_found(mcp, viewer):
    resp = await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "resources/list"}, headers=viewer)
    assert resp.json()["error"]["code"] == -32601
