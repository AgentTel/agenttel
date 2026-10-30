"""API endpoints for external MCP server management.

POST   /api/mcp/servers              -- Register external MCP server (discovers tools)
GET    /api/mcp/servers              -- List registered servers with status
DELETE /api/mcp/servers/{name}       -- Remove external server (unregisters tools)
POST   /api/mcp/servers/{name}/rediscover -- Re-discover tools (detects schema changes)

A server is the signed-in tenant's: a name is unique within a tenant, and another tenant's
server isn't there. A failed connection is a 502 that says so, without the exception's
text, which can hold the URL, its token or an internal address.

    written as an internal address, or not http(s) ──▶ 422, and nothing is kept
    a name refused for what it resolves to ──────────▶ the same 502 as a name that doesn't resolve,
                                                       so the answers can't list internal names
    the listing ─────────────────────────────────────▶ display_url, host only; url for an admin,
                                                       without its login (a viewer of a read-only demo: neither)

Its tools are only for ``POST /mcp`` (mcp/external_agent.py).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from agenttel_server.api.notifications import channel_config_error
from agenttel_server.auth.dependencies import get_current_user, require_role
from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.mcp.external_agent import external_agent_connector, failure_summary
from agenttel_server.mcp.models import (
    ExternalMcpServer,
    ExternalMcpServerCreate,
    ExternalMcpServerResponse,
)
from agenttel_server.platform.channel_secrets import MASK, ChannelConfigError, shown_host
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.destinations import check_mcp_server_url

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mcp/servers", tags=["mcp-servers"])


# Registering a server makes the backend connect to its URL with its token: admins only.
_admin = [Depends(require_role(Role.ADMIN))]


def _own_server(name: str) -> ExternalMcpServer:
    """The signed-in tenant's server with this name; 404 when it has none."""
    server = external_agent_connector.get_server(name, get_tenant_id())
    if server is None:
        raise HTTPException(status_code=404, detail=f"Server '{name}' not found")
    return server


def _display_url(url: str) -> str:
    """The part of the host that can't be a secret, as a channel's config_display shows it."""
    return "" if settings.read_only_demo else shown_host(url) or MASK


def _url_without_login(url: str) -> str:
    """The URL as an admin reads it: a login in it stays stored, and is never shown."""
    try:
        return str(httpx.URL(url).copy_with(userinfo=b""))
    except (httpx.InvalidURL, TypeError, ValueError):
        return MASK


@router.post("", response_model=dict[str, Any], dependencies=_admin)
async def register_external_server(body: ExternalMcpServerCreate) -> dict[str, Any] | JSONResponse:
    """Register an external MCP server and discover its tools."""
    try:
        check_mcp_server_url(body.url)
    except ChannelConfigError as exc:
        return channel_config_error(exc)

    existing = external_agent_connector.get_server(body.name, get_tenant_id())
    if existing is not None:
        raise HTTPException(
            status_code=409, detail=f"Server '{body.name}' already registered",
        )

    server = ExternalMcpServer(
        name=body.name,
        url=body.url,
        auth_token=body.auth_token,
        tenant_id=get_tenant_id(),
    )

    try:
        tools = await external_agent_connector.connect(server)
    except Exception:
        raise HTTPException(
            status_code=502,
            detail=f"Failed to connect to external server '{body.name}'",
        ) from None

    return {
        "data": {
            "name": server.name,
            "display_url": _display_url(server.url),
            "url": _url_without_login(server.url),
            "status": server.status.value,
            "tools_discovered": len(tools),
            "tools": [t.name for t in tools],
        },
        "error": None,
    }


@router.get("", response_model=dict[str, Any])
async def list_external_servers(user: UserResponse = Depends(get_current_user)) -> dict[str, Any]:
    """List the tenant's registered external MCP servers. Only an admin gets the URL itself."""
    servers = external_agent_connector.list_servers(get_tenant_id())
    is_admin = ROLE_RANK[user.role] >= ROLE_RANK[Role.ADMIN]
    return {
        "data": [
            ExternalMcpServerResponse(
                name=s.name,
                display_url=_display_url(s.url),
                url=_url_without_login(s.url) if is_admin else None,
                status=s.status,
                tools_discovered=s.tools_discovered,
                last_connected_at=s.last_connected_at,
                last_error=s.last_error,
            ).model_dump()
            for s in servers
        ],
        "error": None,
    }


@router.delete("/{name}", response_model=dict[str, Any], dependencies=_admin)
async def remove_external_server(name: str) -> dict[str, Any]:
    """Remove an external MCP server and unregister its tools."""
    _own_server(name)
    await external_agent_connector.disconnect(name, get_tenant_id())
    return {
        "data": {"name": name, "status": "removed"},
        "error": None,
    }


@router.post("/{name}/rediscover", response_model=dict[str, Any], dependencies=_admin)
async def rediscover_tools(name: str) -> dict[str, Any]:
    """Re-discover tools from an external MCP server."""
    _own_server(name)
    try:
        tools = await external_agent_connector.rediscover(name, get_tenant_id())
    except Exception as exc:
        logger.warning("Re-discovery failed for external MCP server '%s': %s", name, failure_summary(exc))
        raise HTTPException(status_code=502, detail=f"Re-discovery failed for external server '{name}'") from None

    return {
        "data": {
            "name": name,
            "tools_discovered": len(tools),
            "tools": [t.name for t in tools],
        },
        "error": None,
    }
