"""What of an external server's address anyone is shown, and what a tenant can do to the operator's.

    display_url ──▶ the host's safe part; the mask for an internal address, an allowlisted one or a file server
    url ──────────▶ an admin's own server, without login, query or fragment; a file server's, never
    DELETE ───────▶ a file server is the operator's: 409, and it stays

Nothing here connects anywhere: every request ends at a mock transport.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.api.mcp_servers import _display_url
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.mcp.external_agent import external_agent_connector
from agenttel_server.mcp.models import ExternalMcpServer
from agenttel_server.mcp.startup import reconnect_external_mcp_servers
from agenttel_server.platform.channel_secrets import MASK

TOOLS = {"tools": [{"name": "lookup", "description": "Looks something up", "inputSchema": {"type": "object", "properties": {}}}]}


def _far(request: httpx.Request) -> httpx.Response:
    message = json.loads(request.content)
    if "id" not in message:
        return httpx.Response(202)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": TOOLS})


@pytest.fixture(autouse=True)
def far(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(_far))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{"transport": httpx.MockTransport(_far), **kw}))
    yield
    for known in list(external_agent_connector._servers.values()):
        capability_registry.unregister_tools(f"external:{known.name}", tenant_id=known.tenant_id)
    external_agent_connector._servers.clear()


@pytest.fixture
async def mcp_client(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)
    app = FastAPI()
    register_auth_error_handlers(app)
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


async def _bearer(role: Role, tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def _file_server(tmp_path, monkeypatch, tenant: str) -> None:
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": [{
        "name": "ci", "url": "http://svc:FILE-PASS@cicd.internal:8091/mcp?token=OPERATOR-SECRET#frag",
        "auth_token": "", "tenant_id": tenant,
    }]}))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))
    await reconnect_external_mcp_servers()
    assert external_agent_connector.get_server("ci", tenant).status.value == "connected"


def _shown(row: dict) -> str:
    """Everything a server's row says, but its time: a timestamp's digits can hold a port's by chance."""
    return json.dumps({key: value for key, value in row.items() if key != "last_connected_at"})


# --- an admin's URL ---------------------------------------------------------------------------


async def test_an_admin_reads_their_servers_url_without_login_query_or_fragment(mcp_client, answers):
    answers["mcp.example.com"] = ["93.184.216.34"]
    admin = await _bearer(Role.ADMIN, _tenant())

    created = await mcp_client.post("/api/mcp/servers", json={
        "name": "s", "url": "http://svc:URLPASS@mcp.example.com:8091/mcp?token=QTOKEN#frag",
    }, headers=admin)
    listed = await mcp_client.get("/api/mcp/servers", headers=admin)

    assert created.status_code == 200, created.text
    for row in (created.json()["data"], listed.json()["data"][0]):
        assert row["url"] == "http://mcp.example.com:8091/mcp"
        for secret in ("URLPASS", "QTOKEN", "frag", "svc"):
            assert secret not in _shown(row)


async def test_the_whole_url_is_still_what_gets_called(mcp_client, answers, monkeypatch):
    answers["mcp.example.com"] = ["93.184.216.34"]
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://mcp.example.com/mcp?token=QTOKEN"}, headers=admin)

    assert external_agent_connector.get_server("s", tenant).url.endswith("?token=QTOKEN")


# --- the operator's file ----------------------------------------------------------------------


@pytest.mark.parametrize("role", list(Role))
async def test_nobody_in_the_tenant_reads_a_file_servers_address(mcp_client, tmp_path, monkeypatch, role):
    tenant = _tenant()
    await _file_server(tmp_path, monkeypatch, tenant)

    resp = await mcp_client.get("/api/mcp/servers", headers=await _bearer(role, tenant))

    [row] = resp.json()["data"]
    assert row["url"] is None
    assert row["display_url"] == MASK
    assert row["operator_configured"] is True
    for secret in ("OPERATOR-SECRET", "FILE-PASS", "cicd", "internal", "8091"):
        assert secret not in _shown(row)


async def test_a_tenant_admin_cant_delete_a_file_server(mcp_client, tmp_path, monkeypatch):
    tenant = _tenant()
    await _file_server(tmp_path, monkeypatch, tenant)
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.delete("/api/mcp/servers/ci", headers=admin)

    assert resp.status_code == 409
    assert "OPERATOR-SECRET" not in resp.text
    assert external_agent_connector.get_server("ci", tenant) is not None
    assert capability_registry.get_tool("external:ci", "lookup", tenant) is not None


async def test_a_tenant_admin_can_delete_their_own(mcp_client, answers):
    answers["mcp.example.com"] = ["93.184.216.34"]
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://mcp.example.com/mcp"}, headers=admin)
    listed = (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert listed[0]["operator_configured"] is False

    assert (await mcp_client.delete("/api/mcp/servers/s", headers=admin)).status_code == 200
    assert external_agent_connector.get_server("s", tenant) is None


# --- what the rule shows --------------------------------------------------------------------------


def _server(url: str, **fields) -> ExternalMcpServer:
    return ExternalMcpServer(name="s", url=url, tenant_id="t", **fields)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9000/mcp",
    "http://10.0.0.5/mcp",
    "http://localhost:9000/mcp",
    "http://cicd.internal:8091/mcp",
    "http://svc.corp/mcp",
    "http://a.local/mcp",
    "http://b.lan/mcp",
    "http://c.home/mcp",
    "http://[fd00::1]/mcp",
])
async def test_an_internal_address_or_name_shows_the_mask(url, monkeypatch):
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "127.0.0.1,10.0.0.0/8,localhost,fd00::/8")
    assert _display_url(_server(url)) == MASK


def test_a_host_the_install_allowlists_shows_the_mask(monkeypatch):
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "mcp.corp.example.com")
    assert _display_url(_server("http://mcp.corp.example.com/mcp")) == MASK


def test_an_address_the_install_allowlists_shows_the_mask(monkeypatch):
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "93.184.216.0/24")
    assert _display_url(_server("http://93.184.216.34/mcp")) == MASK


def test_a_public_host_shows_its_registrable_part():
    assert _display_url(_server("http://mcp.example.com/mcp")) == "example.com"


def test_a_public_address_is_shown():
    assert _display_url(_server("http://93.184.216.34/mcp")) == "93.184.216.34"


def test_a_file_server_at_a_public_host_shows_the_mask_too():
    assert _display_url(_server("http://mcp.example.com/mcp", operator_configured=True)) == MASK


def test_a_read_only_demo_shows_nothing(monkeypatch):
    monkeypatch.setattr(settings, "read_only_demo", True)
    assert _display_url(_server("http://mcp.example.com/mcp")) == ""
