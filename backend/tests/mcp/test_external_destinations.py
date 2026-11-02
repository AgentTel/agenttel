"""Where an external MCP server may be, and who sees its address.

    POST /api/mcp/servers, written as an internal address ──▶ 422 destination_not_allowed, nothing kept, no connection
    a name resolving to one, or to nothing ─────────────────▶ the same 502, no connection
    every connection, registering or calling a tool ────────▶ checked and pinned, no redirects
    MCP_ALLOWED_PRIVATE_DESTINATIONS ───────────────────────▶ the install's exceptions, apart from the channels' list
    mcp_servers_config_path ────────────────────────────────▶ the operator's own: not checked
    the listing ────────────────────────────────────────────▶ host only; an admin also gets the URL, without its login
    a failure ──────────────────────────────────────────────▶ a fixed sentence; only the type and status are logged

Nothing here connects anywhere: every request ends at a mock transport.
"""

from __future__ import annotations

import json
import logging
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
from agenttel_server.mcp.external_agent import (
    COULDNT_REACH,
    SERVER_ANSWERED_ERROR,
    external_agent_connector,
)
from agenttel_server.mcp.models import ExternalMcpServer
from agenttel_server.mcp.startup import reconnect_external_mcp_servers
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform import context, destinations

PUBLIC = "93.184.216.34"
SECRET_URL = "http://svc:URL-PASSWORD@mcp.example.com:8091/mcp?token=URL-SECRET-TOKEN"
TOOL = "internal_lookup"
_TOOLS = {"tools": [{"name": TOOL, "description": "Looks something up", "inputSchema": {"type": "object", "properties": {}}}]}


class Server:
    """What the far end answers, and every connection that reached it."""

    def __init__(self) -> None:
        self.seen: list[dict] = []
        self.call_answer: httpx.Response | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        self.seen.append({
            "connected_to": request.url.host, "host_header": request.headers["host"], "method": message["method"],
        })
        if message["method"] == "tools/call" and self.call_answer is not None:
            return self.call_answer
        result = _TOOLS if message["method"] == "tools/list" else {"content": [{"type": "text", "text": "\"ok\""}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    @property
    def calls(self) -> list[dict]:
        return [s for s in self.seen if s["method"] == "tools/call"]


@pytest.fixture
def server(monkeypatch):
    """The connector's real client and PinnedTransport, with the socket swapped for ``Server``."""
    fake = Server()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(fake.handle))
    real = httpx.AsyncClient
    # Only a client with no transport of its own (an operator's server) needs one given here.
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{"transport": httpx.MockTransport(fake.handle), **kw}))
    yield fake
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


def _call(name: str) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}


def _context(tenant: str) -> ToolCallContext:
    return ToolCallContext(tenant_id=tenant, caller_agent_id="test")


# --- registering ----------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9000/mcp",
    "http://169.254.169.254/latest/",
    "http://10.0.0.1/mcp",
    "http://localhost/mcp",
    "http://2130706433/mcp",
    "http://0x7f.1/mcp",
    "http://[::ffff:10.0.0.1]/mcp",
    "http://user:pw@10.0.0.1/mcp",
])
async def test_an_internal_address_cant_be_registered(mcp_client, server, url):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "in", "url": url}, headers=admin)

    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "destination_not_allowed"
    assert resp.json()["error"]["field"] == "url"
    assert "MCP_ALLOWED_PRIVATE_DESTINATIONS" in resp.text
    assert server.seen == []
    assert (await mcp_client.get("/api/mcp/servers", headers=admin)).json()["data"] == []


@pytest.mark.parametrize("url", ["ftp://mcp.example.com/mcp", "not a url", "file:///etc/passwd", "http://"])
async def test_only_an_http_url_can_be_registered(mcp_client, server, url):
    admin = await _bearer(Role.ADMIN, _tenant())

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "in", "url": url}, headers=admin)

    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "invalid_config"
    assert server.seen == []


async def test_a_name_refused_and_a_name_that_doesnt_resolve_answer_alike(mcp_client, server, answers):
    """Otherwise anyone who can register a server could list the names on the install's internal DNS."""
    answers["inner.example.com"] = ["10.0.0.5"]
    admin = await _bearer(Role.ADMIN, _tenant())

    refused = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://inner.example.com/mcp"}, headers=admin)
    other = await _bearer(Role.ADMIN, _tenant())
    missing = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://missing.example.com/mcp"}, headers=other)

    assert refused.status_code == 502, refused.text
    assert (refused.status_code, refused.json()) == (missing.status_code, missing.json())
    assert "inner.example.com" not in refused.text
    assert server.seen == []


async def test_a_body_cant_claim_the_operators_trust(mcp_client, server):
    admin = await _bearer(Role.ADMIN, _tenant())
    resp = await mcp_client.post(
        "/api/mcp/servers",
        json={"name": "in", "url": "http://10.0.0.1/mcp", "operator_configured": True, "tenant_id": "default"},
        headers=admin,
    )
    assert resp.status_code == 422, resp.text
    assert server.seen == []


# --- the connection --------------------------------------------------------------------------


async def test_a_connection_goes_to_the_address_it_checked(server, answers):
    tenant = _tenant()
    answers["mcp.example.com"] = [PUBLIC]
    await external_agent_connector.connect(ExternalMcpServer(name="s", url="http://mcp.example.com/mcp", tenant_id=tenant))

    assert server.seen == [
        {"connected_to": PUBLIC, "host_header": "mcp.example.com", "method": method}
        for method in ("initialize", "tools/list")
    ]


async def test_a_name_that_turns_internal_after_the_check_gets_no_connection(server, monkeypatch):
    """DNS rebinding: public when it is checked, private a moment later."""
    in_turn = iter([[PUBLIC], ["10.0.0.5"]])
    monkeypatch.setattr(destinations, "_lookup", lambda host: next(in_turn))

    with pytest.raises(destinations.DestinationRefusedError):
        await external_agent_connector.connect(ExternalMcpServer(name="s", url="http://mcp.example.com/mcp", tenant_id=_tenant()))

    assert server.seen == []


async def test_a_tool_call_is_checked_again_and_gets_no_connection_when_refused(server, answers):
    tenant = _tenant()
    answers["mcp.example.com"] = [PUBLIC]
    await external_agent_connector.connect(ExternalMcpServer(name="s", url="http://mcp.example.com/mcp", tenant_id=tenant))

    answers["mcp.example.com"] = ["169.254.169.254"]
    result = await capability_registry.call_tool("external:s", TOOL, {}, _context(tenant))

    assert result.success is False
    assert result.error.message == COULDNT_REACH
    assert server.calls == []


async def test_a_tool_call_goes_to_the_address_it_checked(server, answers):
    tenant = _tenant()
    answers["mcp.example.com"] = [PUBLIC]
    await external_agent_connector.connect(ExternalMcpServer(name="s", url="http://mcp.example.com/mcp", tenant_id=tenant))

    result = await capability_registry.call_tool("external:s", TOOL, {}, _context(tenant))

    assert result.success is True, result.error
    assert server.calls[0]["connected_to"] == PUBLIC
    assert server.calls[0]["host_header"] == "mcp.example.com"


async def test_a_redirect_isnt_followed_when_registering(mcp_client, monkeypatch):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(handle))
    admin = await _bearer(Role.ADMIN, _tenant())

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://mcp.example.com/mcp"}, headers=admin)

    assert resp.status_code == 502, resp.text
    # initialize and then tools/list, each to the checked address, and neither to where it pointed.
    assert seen == [f"http://{PUBLIC}/mcp"] * 2
    external_agent_connector._servers.clear()


async def test_a_redirect_isnt_followed_on_a_tool_call(server):
    tenant = _tenant()
    await external_agent_connector.connect(ExternalMcpServer(name="s", url="http://mcp.example.com/mcp", tenant_id=tenant))
    server.call_answer = httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})

    result = await capability_registry.call_tool("external:s", TOOL, {}, _context(tenant))

    assert result.success is False
    assert result.error.message == SERVER_ANSWERED_ERROR
    assert len(server.calls) == 1


# --- the install's exceptions ----------------------------------------------------------------


async def test_the_install_can_allow_internal_servers(mcp_client, server, monkeypatch):
    monkeypatch.setattr(destinations, "is_install_tenant", context.is_install_tenant)  # the real rule: this list isn't only the install tenant's
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "10.9.9.0/24, 127.0.0.1")
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://10.9.9.9/mcp"}, headers=admin)
    assert resp.status_code == 200, resp.text
    assert (await mcp_client.post("/mcp", json=_call(f"external:s/{TOOL}"), headers=admin)).json()["result"]["isError"] is False

    outside = await mcp_client.post("/api/mcp/servers", json={"name": "t", "url": "http://10.9.8.8/mcp"}, headers=admin)
    assert outside.status_code == 422, outside.text


async def test_the_channels_list_doesnt_open_a_server_and_this_list_doesnt_open_a_channel(mcp_client, server, monkeypatch):
    """A channel only posts. A server's answer comes back to the tenant, so its list is its own."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "10.9.9.0/24")
    admin = await _bearer(Role.ADMIN, _tenant())

    resp = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://10.9.9.9/mcp"}, headers=admin)
    assert resp.status_code == 422, resp.text
    assert server.seen == []

    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "")
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "10.9.9.0/24")
    with pytest.raises(destinations.DestinationRefusedError):
        await destinations.check_url("http://10.9.9.9/in")


def test_an_unusable_entry_in_the_list_logs_a_warning_naming_it(monkeypatch, caplog):
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "not a host/!")
    destinations._parse_allowlist.cache_clear()
    with caplog.at_level(logging.WARNING, logger=destinations.__name__):
        destinations.warn_about_unusable_allowlist()
    assert "MCP_ALLOWED_PRIVATE_DESTINATIONS" in caplog.text


# --- the operator's own file -----------------------------------------------------------------


async def test_the_operators_file_may_name_internal_servers(server, tmp_path, monkeypatch):
    tenant = _tenant()
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": [
        {"name": "ci", "url": "http://10.0.0.5:8091/mcp", "auth_token": "t", "tenant_id": tenant},
    ]}))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))

    await reconnect_external_mcp_servers()

    assert external_agent_connector.get_server("ci", tenant).status.value == "connected"
    result = await capability_registry.call_tool("external:ci", TOOL, {}, _context(tenant))
    assert result.success is True, result.error
    assert server.calls[0]["connected_to"] == "10.0.0.5"

    await external_agent_connector.rediscover("ci", tenant)  # still the operator's
    assert external_agent_connector.get_server("ci", tenant).status.value == "connected"


# --- the listing -----------------------------------------------------------------------------


async def test_the_listing_shows_the_host_and_only_an_admin_the_url(mcp_client, server):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    created = await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": SECRET_URL}, headers=admin)
    assert created.status_code == 200, created.text
    assert "URL-PASSWORD" not in created.text
    with_token = await mcp_client.post(
        "/api/mcp/servers", json={"name": "t", "url": "http://mcp.example.com/mcp", "auth_token": "HDR-SECRET"}, headers=admin,
    )
    assert with_token.status_code == 200, with_token.text
    assert "HDR-SECRET" not in with_token.text

    for role in (Role.VIEWER, Role.OPERATOR):
        resp = await mcp_client.get("/api/mcp/servers", headers=await _bearer(role, tenant))
        row = next(r for r in resp.json()["data"] if r["name"] == "s")
        assert row["display_url"] == "example.com", role
        assert row["url"] is None, role
        # ":8091", not "8091": a timestamp's microseconds can hold those digits.
        for secret in ("URL-PASSWORD", "URL-SECRET-TOKEN", "svc:", "/mcp", ":8091", "HDR-SECRET"):
            assert secret not in resp.text, (role, secret)

    resp = await mcp_client.get("/api/mcp/servers", headers=admin)
    row = next(r for r in resp.json()["data"] if r["name"] == "s")
    assert row["display_url"] == "example.com"
    assert row["url"] == "http://mcp.example.com:8091/mcp"
    assert "URL-PASSWORD" not in resp.text
    assert "URL-SECRET-TOKEN" not in resp.text
    assert "HDR-SECRET" not in resp.text


async def test_a_host_that_could_be_a_secret_isnt_shown(mcp_client, server, monkeypatch):
    monkeypatch.setattr(settings, "mcp_allowed_private_destinations", "cicd")
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    assert (await mcp_client.post("/api/mcp/servers", json={"name": "s", "url": "http://cicd/mcp"}, headers=admin)).status_code == 200

    resp = await mcp_client.get("/api/mcp/servers", headers=await _bearer(Role.VIEWER, tenant))
    assert "cicd" not in resp.text


async def test_a_read_only_demos_visitor_gets_no_address_at_all(mcp_client, server, monkeypatch):
    tenant = _tenant()
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=tenant))
    viewer = await _bearer(Role.VIEWER, tenant)
    monkeypatch.setattr(settings, "read_only_demo", True)

    resp = await mcp_client.get("/api/mcp/servers", headers=viewer)

    assert resp.json()["data"][0]["display_url"] == ""
    assert "example.com" not in resp.text


# --- failures --------------------------------------------------------------------------------


async def test_a_servers_error_answer_shows_a_fixed_sentence_and_logs_only_type_and_status(mcp_client, server, caplog):
    tenant = _tenant()
    operator = await _bearer(Role.OPERATOR, tenant)
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, auth_token="HDR-SECRET", tenant_id=tenant))
    server.call_answer = httpx.Response(500, text="stack trace with URL-SECRET-TOKEN")

    with caplog.at_level(logging.DEBUG):
        resp = await mcp_client.post("/mcp", json=_call(f"external:s/{TOOL}"), headers=operator)

    assert resp.json()["error"]["message"] == SERVER_ANSWERED_ERROR
    assert "URL-SECRET-TOKEN" not in caplog.text
    assert "URL-PASSWORD" not in caplog.text
    assert "HTTPStatusError" in caplog.text
    assert "500" in caplog.text


async def test_a_servers_own_error_text_stays_out_of_the_answer_and_the_log(mcp_client, server, caplog):
    tenant = _tenant()
    operator = await _bearer(Role.OPERATOR, tenant)
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=tenant))
    server.call_answer = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "THEIR-INTERNAL-PATH"}})

    with caplog.at_level(logging.DEBUG):
        resp = await mcp_client.post("/mcp", json=_call(f"external:s/{TOOL}"), headers=operator)

    assert resp.json()["error"]["message"] == SERVER_ANSWERED_ERROR
    assert "THEIR-INTERNAL-PATH" not in resp.text
    assert "THEIR-INTERNAL-PATH" not in caplog.text


async def test_a_server_that_cant_be_reached_shows_a_fixed_sentence(server, monkeypatch, caplog):
    tenant = _tenant()
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=tenant))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"All connection attempts failed for {request.url}")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(refuse))
    with caplog.at_level(logging.DEBUG):
        result = await capability_registry.call_tool("external:s", TOOL, {}, _context(tenant))

    assert result.error.message == COULDNT_REACH
    assert "URL-SECRET-TOKEN" not in caplog.text


async def test_a_failed_connection_keeps_the_url_out_of_the_log(server, monkeypatch, caplog):
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"All connection attempts failed for {request.url}")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(fail))
    with caplog.at_level(logging.DEBUG), pytest.raises(httpx.ConnectError):
        await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=_tenant()))

    assert "URL-SECRET-TOKEN" not in caplog.text
    assert "ConnectError" in caplog.text


async def test_a_failed_rediscovery_keeps_the_url_out_of_the_log(mcp_client, server, monkeypatch, caplog):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=tenant))

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"All connection attempts failed for {request.url}")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(fail))
    with caplog.at_level(logging.DEBUG):
        resp = await mcp_client.post("/api/mcp/servers/s/rediscover", headers=admin)

    assert resp.status_code == 502
    assert "URL-SECRET-TOKEN" not in caplog.text


@pytest.mark.parametrize(("tools", "status"), [
    ([{"THEIR-OWN-TEXT": 1}], 200),  # one tool that can't be read is skipped, and the server keeps going
    ("THEIR-OWN-TEXT", 502),
    ({"THEIR-OWN-TEXT": 1}, 502),
])
async def test_a_server_answering_tools_that_cant_be_read_says_nothing_of_them_on_rediscovery(mcp_client, server, monkeypatch, tools, status):
    tenant = _tenant()
    admin = await _bearer(Role.ADMIN, tenant)
    await external_agent_connector.connect(ExternalMcpServer(name="s", url=SECRET_URL, tenant_id=tenant))

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda *a, **k: httpx.MockTransport(bad))
    resp = await mcp_client.post("/api/mcp/servers/s/rediscover", headers=admin)

    assert resp.status_code == status, resp.text
    assert "THEIR-OWN-TEXT" not in resp.text


async def test_a_failed_reconnect_at_startup_keeps_the_url_out_of_the_log(server, tmp_path, monkeypatch, caplog):
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": [{"name": "ci", "url": SECRET_URL, "tenant_id": _tenant()}]}))
    monkeypatch.setattr(settings, "mcp_servers_config_path", str(path))

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"All connection attempts failed for {request.url}")

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(**{**kw, "transport": httpx.MockTransport(fail)}))
    with caplog.at_level(logging.DEBUG):
        await reconnect_external_mcp_servers()

    assert "URL-SECRET-TOKEN" not in caplog.text
    assert "URL-PASSWORD" not in caplog.text
