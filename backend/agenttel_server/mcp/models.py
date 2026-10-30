"""Pydantic models for MCP server management.

Types for external MCP server configuration, tool schemas,
and discovery state. No business logic.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ExternalMcpServerStatus(str, Enum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    ERROR = "error"


class ExternalMcpServer(BaseModel):
    """Configuration for an external MCP server."""

    name: str = Field(
        ..., min_length=1, max_length=100,
        description="Server name, unique within its tenant (used as agent_id prefix)",
    )
    url: str = Field(..., description="MCP server base URL")
    auth_token: str = Field(default="", description="Bearer token for auth")
    tenant_id: str = Field(..., description="Owning tenant")
    operator_configured: bool = Field(
        default=False,
        description="From the operator's mcp_servers_config_path file, so its address isn't checked. Never set from a request",
    )
    status: ExternalMcpServerStatus = Field(
        default=ExternalMcpServerStatus.DISCONNECTED,
    )
    tools_discovered: int = Field(default=0)
    last_connected_at: datetime | None = Field(default=None)
    last_error: str | None = Field(default=None)


class McpToolSchema(BaseModel):
    """MCP tool schema as returned by tools/list."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(
        default_factory=dict, alias="inputSchema",
    )
    version: str = "1.0.0"

    model_config = {"populate_by_name": True}


class ExternalMcpServerCreate(BaseModel):
    """Request body for registering an external MCP server."""

    name: str = Field(..., min_length=1, max_length=100)
    url: str = Field(...)
    auth_token: str = Field(default="")


class ExternalMcpServerResponse(BaseModel):
    """API response for external MCP server."""

    name: str
    display_url: str = Field(description="The part of the host that can't be a secret, or … when none is")
    url: str | None = Field(default=None, description="The URL without its login: an admin's alone")
    status: ExternalMcpServerStatus
    tools_discovered: int
    last_connected_at: datetime | None
    last_error: str | None
