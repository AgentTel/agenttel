"""API endpoints for external MCP server management.

POST   /api/mcp/servers              -- Register external MCP server (discovers tools)
GET    /api/mcp/servers              -- List registered servers with status
DELETE /api/mcp/servers/{name}       -- Remove external server (unregisters tools)
POST   /api/mcp/servers/{name}/rediscover -- Re-discover tools (detects schema changes)
PUT    /api/mcp/servers/{name}/policy     -- What a call to its tools does (an admin's)

A call follows the server's policy: require-approval until an admin sets another, and again once
the name is given to another URL (mcp/external_agent.py server_settings). A tool the server marks
``readOnlyHint: true`` runs at once only where the admin also trusts its hints
(``trust_read_only_hints``, off by default): a hint is the server's own word.

A server is the signed-in tenant's: a name is unique within a tenant, and another tenant's
server isn't there. A failed connection is a 502 that says so, without the exception's
text, which can hold the URL, its token or an internal address, and a first try that failed
keeps nothing, so the name can be tried again.

    written as an internal address, or not http(s) ──▶ 422, and nothing is kept
    a login in the URL and an auth_token ────────────▶ 422: httpx would send the login and drop the token
    a name refused for what it resolves to ──────────▶ the same 502 as a name that doesn't resolve,
                                                       so the answers can't list internal names
    the listing ─────────────────────────────────────▶ display_url, the host's safe part, or the mask for
                                                       an internal address; url for an admin, without its
                                                       login, query or fragment
    a server from the operator's file ───────────────▶ the mask and no url for anyone in the tenant,
                                                       and DELETE is a 409: it isn't the tenant's

Its tools are only for ``POST /mcp`` (mcp/external_agent.py).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from agenttel_server.api.notifications import channel_config_error
from agenttel_server.auth.dependencies import get_current_user, require_role
from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.core.audit import audit_logger
from agenttel_server.mcp import external_agent
from agenttel_server.mcp.external_agent import (
    SERVER_POLICIES,
    external_agent_connector,
    failure_summary,
    save_server_policy,
    server_settings,
    url_holds_login,
)
from agenttel_server.mcp.models import (
    ExternalMcpServer,
    ExternalMcpServerCreate,
    ExternalMcpServerResponse,
)
from agenttel_server.models.capabilities import EXTERNAL_AGENT_PREFIX
from agenttel_server.platform.approval import close_external_calls
from agenttel_server.platform.channel_secrets import MASK, ChannelConfigError, shown_host
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.destinations import check_mcp_server_url, names_internal_mcp_server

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


def _display_url(server: ExternalMcpServer) -> str:
    """The part of the host that can't be a secret, as a channel's config_display shows it.

    An internal address or name says how the install is laid out, and an operator's server isn't
    the tenant's to know about, so those show the mask.
    """
    if settings.read_only_demo:
        return ""
    if server.operator_configured or names_internal_mcp_server(server.url):
        return MASK
    return shown_host(server.url) or MASK


def _admin_url(server: ExternalMcpServer) -> str | None:
    """The URL as an admin reads it. A login, query or fragment stays stored, and is never shown: it can be a token."""
    if server.operator_configured:
        return None
    try:
        return str(httpx.URL(server.url).copy_with(userinfo=b"", query=None, fragment=None))
    except (httpx.InvalidURL, TypeError, ValueError):
        return MASK


@router.post("", response_model=dict[str, Any], dependencies=_admin)
async def register_external_server(body: ExternalMcpServerCreate) -> dict[str, Any] | JSONResponse:
    """Register an external MCP server and discover its tools."""
    try:
        check_mcp_server_url(body.url)
    except ChannelConfigError as exc:
        return channel_config_error(exc)
    if body.auth_token and url_holds_login(body.url):
        return channel_config_error(ChannelConfigError("url", "url holds a login, and auth_token is set too. Use one of them"))

    existing = external_agent_connector.get_server(body.name, get_tenant_id())
    if existing is not None:
        raise HTTPException(
            status_code=409, detail=f"Server '{body.name}' already registered",
        )
    held = [s for s in external_agent_connector.list_servers(get_tenant_id()) if not s.operator_configured]
    if len(held) >= external_agent.MAX_SERVERS_PER_TENANT:
        raise HTTPException(
            status_code=409, detail=f"A tenant can hold at most {external_agent.MAX_SERVERS_PER_TENANT} servers",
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
            "display_url": _display_url(server),
            "url": _admin_url(server),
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
    chosen = [await server_settings(s) for s in servers]
    return {
        "data": [
            ExternalMcpServerResponse(
                name=s.name,
                display_url=_display_url(s),
                url=_admin_url(s) if is_admin else None,
                operator_configured=s.operator_configured,
                status=s.status,
                tools_discovered=s.tools_discovered,
                last_connected_at=s.last_connected_at,
                last_error=s.last_error,
                policy=setting.policy,
                trust_read_only_hints=setting.trust_read_only_hints,
            ).model_dump()
            for s, setting in zip(servers, chosen)
        ],
        "error": None,
    }


@router.delete("/{name}", response_model=dict[str, Any], dependencies=_admin)
async def remove_external_server(name: str) -> dict[str, Any]:
    """Remove an external MCP server and unregister its tools. One from the operator's file isn't the tenant's to remove."""
    if _own_server(name).operator_configured:
        raise HTTPException(status_code=409, detail=f"Server '{name}' is set by this install's operator")
    await external_agent_connector.disconnect(name, get_tenant_id())
    await close_external_calls(server=name)  # nothing waiting on a person can run against a server that's gone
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


class ExternalMcpServerPolicy(BaseModel):
    """What a call to one of the server's tools does. Both are set together: a PUT replaces what was set."""

    policy: str = Field(..., description="require-approval, auto-approve or record-only")
    trust_read_only_hints: bool = Field(
        False, description="Run a tool the server marks readOnlyHint: true at once, as auto-approve. Off by default: "
        "the hint is the server's own word",
    )


@router.put("/{name}/policy", response_model=dict[str, Any])
async def set_server_policy(
    name: str, body: ExternalMcpServerPolicy, user: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict[str, Any]:
    """Set the policy for calls to this server's tools, and whether its read-only hints are believed, kept for
    the URL it's at now."""
    server = _own_server(name)
    if body.policy not in SERVER_POLICIES:
        raise HTTPException(status_code=422, detail=f"policy must be one of {', '.join(SERVER_POLICIES)}")
    await save_server_policy(server, body.policy, updated_by=user.username, trust_read_only_hints=body.trust_read_only_hints)
    await audit_logger.log_action(
        agent_id=f"{EXTERNAL_AGENT_PREFIX}{name}",
        action_type="update_agent_settings",
        description=(
            f"Set the policy for the MCP server {name} to {body.policy}"
            f"{', trusting its read-only hints' if body.trust_read_only_hints else ''} by {user.username}"
        ),
        input_data={"server": name, "policy": body.policy, "trust_read_only_hints": body.trust_read_only_hints},
        person=user.username,
    )
    data = {"name": name, "policy": body.policy, "trust_read_only_hints": body.trust_read_only_hints}
    return {"data": data, "error": None}
