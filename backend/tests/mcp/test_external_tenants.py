"""An external MCP server belongs to the tenant that registered it.

    connector  (tenant, server name) ──▶ server, so two tenants can use one name
    registry   (tenant, "external:<name>") ──▶ its tools, apart from the built-in agents'
         call_tool(..., context) ─────▶ the context's tenant, or tool not found
         find / get / list ───────────▶ the tenant asked about; none asked about, no external tools
    answers    /mcp, /mcp/docs, /mcp/health, /api/agents/capabilities, /api/mcp/servers
               ──▶ the caller's tenant only, so a name another tenant uses isn't revealed
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.mcp.external_agent import external_agent_connector
from agenttel_server.mcp.models import ExternalMcpServer
from agenttel_server.models.capabilities import ToolCallContext, ToolErrorCode, ToolSideEffect

NAME = "acme-internal"
TOOL = "acme_secret_lookup"


class FakeServers:
    """Answers tools/list and tools/call for any URL, and remembers who called."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail_with: Exception | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.fail_with is not None:
            raise self.fail_with
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        self.calls.append({
            "url": str(request.url), "method": message["method"], "auth": request.headers.get("authorization"),
        })
        if message["method"] == "tools/list":
            result = {"tools": [{
                "name": TOOL, "description": "Looks up something private",
                "inputSchema": {"type": "object", "properties": {}},
            }]}
        else:
            result = {"content": [{"type": "text", "text": f"data from {request.url.host}"}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


@pytest.fixture
def servers(monkeypatch):
    """Nothing here connects anywhere: every connector request goes to FakeServers."""
    fake = FakeServers()
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": httpx.MockTransport(fake.handle)}),
    )
    yield fake
    for server in list(external_agent_connector._servers.values()):
        capability_registry.unregister_tools(f"external:{server.name}", tenant_id=server.tenant_id)
    external_agent_connector._servers.clear()


def _tenant() -> str:
    return f"t-{uuid.uuid4().hex[:8]}"


def _server(tenant: str, *, name: str = NAME, host: str = "a.test", token: str = "token-a") -> ExternalMcpServer:
    return ExternalMcpServer(name=name, url=f"http://{host}/mcp", auth_token=token, tenant_id=tenant)


def _context(tenant: str) -> ToolCallContext:
    return ToolCallContext(tenant_id=tenant, caller_agent_id="mcp")


# --- the registry ---------------------------------------------------------------------------


async def test_call_tool_refuses_another_tenants_tool(servers):
    a, b = _tenant(), _tenant()
    await external_agent_connector.connect(_server(a))
    servers.calls.clear()

    theirs = await capability_registry.call_tool(f"external:{NAME}", TOOL, {}, _context(b))
    assert not theirs.success
    assert theirs.error.code == ToolErrorCode.TOOL_NOT_FOUND
    assert servers.calls == []

    own = await capability_registry.call_tool(f"external:{NAME}", TOOL, {}, _context(a))
    assert own.success, own.error
    assert own.data == "data from a.test"


async def test_finding_and_listing_tools_keeps_to_the_tenant(servers):
    """A tenant's own tools show only where a person over /mcp, or a page, asks for them (``external``), and only
    for that tenant; no search or pool an agent or a chat picks from has them, its own tenant's either."""
    a, b = _tenant(), _tenant()
    await external_agent_connector.connect(_server(a))
    need = "looks up something private"

    for tenant in (a, b, None):
        assert TOOL not in {t.name for t in capability_registry.find_tools(need, tenant_id=tenant)}
    assert TOOL not in {t.name for t in capability_registry.find_tools(need, agent_id=f"external:{NAME}", tenant_id=a)}

    def pairs(tenant: str | None, *, external: bool) -> set[tuple[str, str]]:
        return {
            (agent_id, t.name)
            for agent_id, tools in capability_registry.tools_by_agent(tenant, external=external).items() for t in tools
        }

    assert (f"external:{NAME}", TOOL) in pairs(a, external=True)
    assert (f"external:{NAME}", TOOL) not in pairs(b, external=True)
    assert (f"external:{NAME}", TOOL) not in pairs(None, external=True)
    assert (f"external:{NAME}", TOOL) not in pairs(a, external=False)

    assert capability_registry.get_tools(f"external:{NAME}", tenant_id=b) == []
    assert capability_registry.get_tools(f"external:{NAME}") == []
    assert [t.name for t in capability_registry.get_tools(f"external:{NAME}", tenant_id=a)] == [TOOL]  # by its name
    for tenant in (a, b, None):
        assert TOOL not in {t.name for t in capability_registry.list_all_tools(tenant_id=tenant)}


async def test_an_external_tool_can_change_things_as_far_as_anyone_knows(servers):
    a = _tenant()
    await external_agent_connector.connect(_server(a))
    tools = capability_registry.get_tools(f"external:{NAME}", tenant_id=a)
    assert [t.side_effects for t in tools] == [ToolSideEffect.WRITE]
    assert not tools[0].is_read_only()


def test_an_external_tool_cant_be_registered_for_everyone():
    with pytest.raises(ValueError, match="tenant"):
        capability_registry.register_tools("external:nobodys", [])


async def test_two_tenants_can_use_one_name(servers):
    a, b = _tenant(), _tenant()
    await external_agent_connector.connect(_server(a, host="a.test", token="token-a"))
    await external_agent_connector.connect(_server(b, host="b.test", token="token-b"))
    servers.calls.clear()

    for tenant, host, token in ((a, "a.test", "token-a"), (b, "b.test", "token-b")):
        result = await capability_registry.call_tool(f"external:{NAME}", TOOL, {}, _context(tenant))
        assert result.data == f"data from {host}"
        assert servers.calls[-1]["auth"] == f"Bearer {token}"

    await external_agent_connector.disconnect(NAME, a)
    assert external_agent_connector.get_server(NAME, a) is None
    assert external_agent_connector.get_server(NAME, b) is not None
    assert capability_registry.get_tools(f"external:{NAME}", tenant_id=a) == []
    assert len(capability_registry.get_tools(f"external:{NAME}", tenant_id=b)) == 1


# --- the answers ----------------------------------------------------------------------------


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


@pytest.fixture
async def mcp(auth_on):
    target = FastAPI()
    register_auth_error_handlers(target)
    include_mcp_routes(target)
    async with AsyncClient(transport=ASGITransport(app=target), base_url="http://test") as ac:
        yield ac


async def _bearer(role: Role, tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


def _call(name: str) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}


async def test_no_listing_shows_another_tenants_server(servers, mcp, client):
    a, b = _tenant(), _tenant()
    resp = await mcp.post("/api/mcp/servers", json={
        "name": NAME, "url": "http://a.test/mcp", "auth_token": "token-a",
    }, headers=await _bearer(Role.ADMIN, a))
    assert resp.status_code == 200, resp.text
    viewer_a, viewer_b = await _bearer(Role.VIEWER, a), await _bearer(Role.VIEWER, b)

    for label, resp in (
        ("/mcp/docs", await mcp.get("/mcp/docs", headers=viewer_b)),
        ("tools/list", await mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=viewer_b)),
        ("/api/mcp/servers", await mcp.get("/api/mcp/servers", headers=viewer_b)),
        ("/api/agents/capabilities", await client.get("/api/agents/capabilities", headers=viewer_b)),
    ):
        assert resp.status_code == 200, f"{label}: {resp.text}"
        assert NAME not in resp.text, label
        assert TOOL not in resp.text, label

    one = await client.get(f"/api/agents/external:{NAME}/capabilities", headers=viewer_b)
    assert one.status_code == 404, one.text
    assert TOOL not in one.text

    # Its own tenant still sees all of them.
    docs = (await mcp.get("/mcp/docs", headers=viewer_a)).json()["data"]
    assert docs["agents"][f"external:{NAME}"]["is_external"] is True
    assert TOOL in (await client.get("/api/agents/capabilities", headers=viewer_a)).text
    assert (await client.get(f"/api/agents/external:{NAME}/capabilities", headers=viewer_a)).status_code == 200


async def test_mcp_health_counts_only_the_callers_tools(servers, mcp):
    a, b = _tenant(), _tenant()
    baseline = (await mcp.get("/mcp/health", headers=await _bearer(Role.VIEWER, b))).json()["data"]
    await external_agent_connector.connect(_server(a))

    theirs = (await mcp.get("/mcp/health", headers=await _bearer(Role.VIEWER, b))).json()["data"]
    assert theirs["tools_registered"] == baseline["tools_registered"]
    assert theirs["agents_connected"] == baseline["agents_connected"]
    own = (await mcp.get("/mcp/health", headers=await _bearer(Role.VIEWER, a))).json()["data"]
    assert own["tools_registered"] == baseline["tools_registered"] + 1


async def test_a_name_another_tenant_uses_is_free(servers, mcp):
    a, b = _tenant(), _tenant()
    body = {"name": NAME, "url": "http://a.test/mcp", "auth_token": "token-a"}
    admin_a, admin_b = await _bearer(Role.ADMIN, a), await _bearer(Role.ADMIN, b)
    assert (await mcp.post("/api/mcp/servers", json=body, headers=admin_a)).status_code == 200

    resp = await mcp.post("/api/mcp/servers", json={**body, "url": "http://b.test/mcp", "auth_token": "token-b"}, headers=admin_b)
    assert resp.status_code == 200, resp.text
    # Its own name is still taken.
    assert (await mcp.post("/api/mcp/servers", json=body, headers=admin_a)).status_code == 409

    # Each tenant's call goes to its own server, with its own token.
    servers.calls.clear()
    resp = await mcp.post("/mcp", json=_call(f"external:{NAME}/{TOOL}"), headers=admin_b)
    assert "data from b.test" in resp.text, resp.text
    assert servers.calls[-1]["auth"] == "Bearer token-b"

    # Removing one leaves the other.
    assert (await mcp.delete(f"/api/mcp/servers/{NAME}", headers=admin_b)).status_code == 200
    assert "data from a.test" in (await mcp.post("/mcp", json=_call(f"external:{NAME}/{TOOL}"), headers=admin_a)).text


@pytest.mark.parametrize("name", [f"external:{NAME}/{TOOL}", TOOL])
async def test_a_tool_of_another_tenants_cant_be_called_by_name(servers, mcp, name):
    a, b = _tenant(), _tenant()
    await external_agent_connector.connect(_server(a))
    servers.calls.clear()
    resp = await mcp.post("/mcp", json=_call(name), headers=await _bearer(Role.ADMIN, b))
    assert resp.json()["error"] == {"code": -32601, "message": f"Tool not found: {name}"}
    assert servers.calls == []


async def test_a_failed_connection_keeps_its_text_to_itself(servers, mcp):
    secret = "connection to 10.1.2.3 with token-a refused"
    servers.fail_with = httpx.ConnectError(secret)
    admin = await _bearer(Role.ADMIN, _tenant())

    resp = await mcp.post("/api/mcp/servers", json={"name": "down", "url": "http://a.test/mcp"}, headers=admin)
    assert resp.status_code == 502
    assert "10.1.2.3" not in resp.text
    assert "'down'" in resp.text

    # A first try that failed keeps nothing.
    assert (await mcp.get("/api/mcp/servers", headers=admin)).json()["data"] == []

    # A server that has connected stays listed when it fails, and says so without the exception's words.
    servers.fail_with = None
    assert (await mcp.post("/api/mcp/servers", json={"name": "down", "url": "http://a.test/mcp"}, headers=admin)).status_code == 200
    servers.fail_with = httpx.ConnectError(secret)

    resp = await mcp.post("/api/mcp/servers/down/rediscover", headers=admin)
    assert resp.status_code == 502
    assert "10.1.2.3" not in resp.text
    [row] = (await mcp.get("/api/mcp/servers", headers=admin)).json()["data"]
    assert row["status"] == "error"
    assert "10.1.2.3" not in row["last_error"]
