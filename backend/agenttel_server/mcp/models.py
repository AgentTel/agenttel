"""Pydantic models for MCP server management.

Types for external MCP server configuration, tool schemas,
and discovery state. No business logic.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr, field_validator


def _trimmed_url(url: object) -> object:
    """The URL as it will be sent: without the space or line break a paste left around it."""
    return url.strip() if isinstance(url, str) else url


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
    session_id: str | None = Field(default=None, description="The session the server gave at initialize, if any")
    protocol_version: str | None = Field(default=None, description="The version the server answered at initialize, if any")

    # Whether the server has ever given a session, here or on an earlier reopen: a server that gave one wants one.
    _gave_a_session: bool = PrivateAttr(default=False)
    # One handshake at a time per server.
    _session_lock: asyncio.Lock = PrivateAttr(default_factory=asyncio.Lock)
    # What the server last made a reopen raise, for the calls that were waiting on it. Never a caller's cancel.
    _failed_reopen: Exception | None = PrivateAttr(default=None)

    _trim_url = field_validator("url", mode="before")(_trimmed_url)


class McpToolSchema(BaseModel):
    """MCP tool schema as returned by tools/list."""

    name: str
    description: str | None = ""
    input_schema: dict[str, Any] = Field(
        default_factory=dict, alias="inputSchema",
    )
    version: str = "1.0.0"
    # MCP's tool annotations (readOnlyHint, destructiveHint, ...): what the server says of the tool
    annotations: dict[str, Any] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}

    @field_validator("annotations", mode="before")
    @classmethod
    def _annotations_or_none(cls, value: object) -> object:
        return value if isinstance(value, dict) else {}

    @property
    def read_only(self) -> bool:
        """The server marks it ``readOnlyHint: true``: it changes nothing, so a call runs at once (MCP spec)."""
        return self.annotations.get("readOnlyHint") is True


class ExternalMcpServerCreate(BaseModel):
    """Request body for registering an external MCP server."""

    name: str = Field(..., min_length=1, max_length=100)
    url: str = Field(...)
    auth_token: str = Field(default="")

    _trim_url = field_validator("url", mode="before")(_trimmed_url)


class ExternalMcpServerResponse(BaseModel):
    """API response for external MCP server."""

    name: str
    display_url: str = Field(description="The part of the host that can't be a secret, or … when none is")
    url: str | None = Field(
        default=None,
        description="The URL without its login, query or fragment: an admin's alone, and never for an operator's server",
    )
    operator_configured: bool = Field(default=False, description="From the operator's file: nobody in the tenant can remove it")
    status: ExternalMcpServerStatus
    tools_discovered: int
    last_connected_at: datetime | None
    last_error: str | None
    policy: str = Field(
        default="require-approval",
        description="What a call to its tools does: require-approval, auto-approve or record-only",
    )
    trust_read_only_hints: bool = Field(
        default=False,
        description="Whether a tool it marks readOnlyHint: true runs at once, as auto-approve; off until an admin turns it on",
    )
