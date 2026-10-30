"""The MCP endpoints need a login, like the rest of the API.

POST /mcp can call agent tools (create an SLO, freeze deploys), and registering an
external MCP server makes the backend connect to a URL of the caller's choosing.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from agenttel_server.agents.capabilities import capability_registry
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import include_mcp_routes
from agenttel_server.models.capabilities import AgentTool, ToolCallContext, ToolSideEffect

TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

# The routes as main.py mounts them when MCP_ENABLED is on (it's off in tests).
app = FastAPI()
include_mcp_routes(app)


@pytest.fixture
async def client(isolated_test_tenant):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def as_role():
    """Make requests as a user with the given role."""

    def use(role: Role) -> None:
        user = UserResponse(
            id=f"{role.value}-1", username=role.value, email=f"{role.value}@localhost", role=role,
            tenant_id="default", created_at=datetime.now(timezone.utc).isoformat(),
        )
        app.dependency_overrides[get_current_user] = lambda: user

    yield use
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/mcp", TOOLS_LIST),
    ("GET", "/api/mcp/servers", None),
    ("POST", "/api/mcp/servers", {"name": "x", "url": "http://attacker.test/mcp"}),
    ("DELETE", "/api/mcp/servers/x", None),
])
async def test_no_login_no_access(client, auth_on, method, path, body):
    resp = await client.request(method, path, json=body)
    assert resp.status_code == 401


@pytest.mark.parametrize(("method", "path", "body"), [
    ("POST", "/api/mcp/servers", {"name": "x", "url": "http://attacker.test/mcp"}),
    ("DELETE", "/api/mcp/servers/x", None),
    ("POST", "/api/mcp/servers/x/rediscover", None),
])
async def test_only_admins_change_the_server_registry(client, as_role, method, path, body):
    as_role(Role.VIEWER)
    resp = await client.request(method, path, json=body)
    assert resp.status_code == 403


async def test_a_viewer_can_list_registered_servers(client, as_role):
    as_role(Role.VIEWER)
    assert (await client.get("/api/mcp/servers")).status_code == 200


class _Empty(BaseModel):
    pass


class _Tenant(BaseModel):
    tenant_id: str


async def _whoami(_: _Empty, ctx: ToolCallContext) -> _Tenant:
    return _Tenant(tenant_id=ctx.tenant_id)


async def test_tool_calls_run_in_the_callers_tenant(client, auth_on):
    """The tenant comes from the caller's login, not a default."""
    await auth_storage.initialize(storage.db)
    user = await auth_storage.create_user(UserCreate(
        username="mcp-tenant-user", password="a-test-password", email="mcp@tenant.test",
        role=Role.OPERATOR, tenant_id="tenant-mcp",
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(
        user.id, user.username, user.role.value, user.tenant_id,
    )
    capability_registry.register_tools("mcp-auth-test", [AgentTool(
        name="whoami_tenant", description="Echo the caller's tenant",
        input_schema=_Empty, output_schema=_Tenant, handler=_whoami,
        when_to_use="tests", tags=["test"], version="1.0.0",
    )])
    try:
        resp = await client.post("/mcp", headers={"Authorization": f"Bearer {token}"}, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "whoami_tenant", "arguments": {}},
        })
    finally:
        capability_registry.unregister_tools("mcp-auth-test")

    assert resp.status_code == 200, resp.text
    assert "tenant-mcp" in resp.text
    assert '"default"' not in resp.text


class _Done(BaseModel):
    done: bool = True


async def _write_tool(_: _Empty, ctx: ToolCallContext) -> _Done:
    _WRITES.append(ctx.tenant_id)
    return _Done()


_WRITES: list[str] = []


@pytest.fixture
def write_tool():
    _WRITES.clear()
    capability_registry.register_tools("mcp-role-test", [AgentTool(
        name="change_something", description="Changes something",
        input_schema=_Empty, output_schema=_Done, handler=_write_tool,
        when_to_use="tests", tags=["test"], version="1.0.0", side_effects=ToolSideEffect.WRITE,
    ), AgentTool(
        name="read_something", description="Reads something",
        input_schema=_Empty, output_schema=_Tenant, handler=_whoami,
        when_to_use="tests", tags=["test"], version="1.0.0",
    )])
    yield
    capability_registry.unregister_tools("mcp-role-test")


def _call(name: str) -> dict:
    return {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": name, "arguments": {}}}


async def test_a_viewer_cant_call_a_write_tool(client, as_role, write_tool):
    as_role(Role.VIEWER)
    resp = await client.post("/mcp", json=_call("mcp-role-test/change_something"))
    assert resp.json()["error"]["message"] == "Requires role: operator, admin"
    assert _WRITES == []

    # By its bare name too, which scans every agent's tools.
    resp = await client.post("/mcp", json=_call("change_something"))
    assert resp.json()["error"]["message"] == "Requires role: operator, admin"
    assert _WRITES == []


async def test_a_viewer_can_list_tools_and_call_a_read_tool(client, as_role, write_tool):
    as_role(Role.VIEWER)
    assert "result" in (await client.post("/mcp", json=TOOLS_LIST)).json()
    resp = await client.post("/mcp", json=_call("mcp-role-test/read_something"))
    assert "result" in resp.json(), resp.text


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.ADMIN])
async def test_an_operator_or_admin_can_call_a_write_tool(client, as_role, write_tool, role):
    as_role(role)
    resp = await client.post("/mcp", json=_call("mcp-role-test/change_something"))
    assert "result" in resp.json(), resp.text
    assert len(_WRITES) == 1


async def test_a_viewer_cant_call_an_external_servers_tool(client, as_role):
    """An external server's tools say nothing about what they change, so they aren't reads."""
    capability_registry.register_tools("external:role-test", [AgentTool(
        name="their_tool", description="Nobody knows what this does", input_schema=_Empty, output_schema=_Tenant, handler=_whoami,
        when_to_use="tests", tags=["test"], version="1.0.0",
    )])
    try:
        as_role(Role.VIEWER)
        resp = await client.post("/mcp", json=_call("external:role-test/their_tool"))
    finally:
        capability_registry.unregister_tools("external:role-test")
    assert resp.json()["error"]["message"] == "Requires role: operator, admin"


# --- an external server belongs to the tenant that registered it ---------------------------


async def test_another_tenants_external_server_isnt_there(client, as_role):
    from agenttel_server.mcp.external_agent import external_agent_connector
    from agenttel_server.mcp.models import ExternalMcpServer

    server = ExternalMcpServer(name="theirs", url="http://127.0.0.1:9/mcp", tenant_id="someone-else")
    external_agent_connector._servers[server.name] = server
    try:
        as_role(Role.ADMIN)
        assert (await client.get("/api/mcp/servers")).json()["data"] == []
        assert (await client.delete("/api/mcp/servers/theirs")).status_code == 404
        assert (await client.post("/api/mcp/servers/theirs/rediscover")).status_code == 404
        assert external_agent_connector.get_server("theirs") is server
    finally:
        external_agent_connector._servers.pop(server.name, None)


@pytest.fixture
def another_tenants_server():
    from agenttel_server.mcp.external_agent import external_agent_connector
    from agenttel_server.mcp.models import ExternalMcpServer

    server = ExternalMcpServer(name="theirs", url="http://127.0.0.1:9/mcp", tenant_id="someone-else")
    external_agent_connector._servers[server.name] = server
    capability_registry.register_tools("external:theirs", [AgentTool(
        name="their_private_tool", description="Called with their server's token",
        input_schema=_Empty, output_schema=_Tenant, handler=_whoami,
        when_to_use="tests", tags=["test"], version="1.0.0",
    )])
    yield
    capability_registry.unregister_tools("external:theirs")
    external_agent_connector._servers.pop(server.name, None)


@pytest.mark.parametrize("name", ["external:theirs/their_private_tool", "their_private_tool"])
async def test_another_tenants_external_tool_cant_be_called(client, as_role, another_tenants_server, name):
    as_role(Role.ADMIN)
    resp = await client.post("/mcp", json=_call(name))
    assert resp.json()["error"]["message"] == f"Tool not found: {name}"


async def test_another_tenants_external_tools_arent_listed(client, as_role, another_tenants_server):
    as_role(Role.ADMIN)
    tools = (await client.post("/mcp", json=TOOLS_LIST)).json()["result"]["tools"]
    assert "their_private_tool" not in {t["name"] for t in tools}
