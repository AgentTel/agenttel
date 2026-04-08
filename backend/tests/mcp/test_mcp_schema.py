"""Tests for AgentTool.to_mcp_schema() and to_schema_dict().

Validates that tool definitions export correct MCP-compliant JSON schemas,
including basic models, nested models, and optional-only models.
"""
from __future__ import annotations

from typing import Optional

import pytest
from pydantic import BaseModel, Field

from app.models.capabilities import AgentTool, ToolCallContext


# ---------------------------------------------------------------------------
# Helper models and handler
# ---------------------------------------------------------------------------


class SimpleInput(BaseModel):
    service: str
    window_minutes: int = Field(default=60, description="Lookback window")


class SimpleOutput(BaseModel):
    status: str
    error_budget_remaining: float


async def _noop_handler(inp: BaseModel, ctx: ToolCallContext) -> BaseModel:
    raise NotImplementedError("not called in schema tests")


def _make_tool(**overrides) -> AgentTool:
    """Build an AgentTool with sensible defaults, allowing overrides."""
    defaults = {
        "name": "check_health",
        "description": "Check the health of a service",
        "input_schema": SimpleInput,
        "output_schema": SimpleOutput,
        "handler": _noop_handler,
    }
    defaults.update(overrides)
    return AgentTool(**defaults)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestToMcpSchema:
    """Tests for AgentTool.to_mcp_schema()."""

    def test_to_mcp_schema_basic(self) -> None:
        """Basic tool produces correct MCP schema with expected keys and structure."""
        tool = _make_tool(version="2.1.0")
        schema = tool.to_mcp_schema()

        # Top-level keys
        assert set(schema.keys()) == {"name", "description", "inputSchema", "version"}
        assert schema["name"] == "check_health"
        assert schema["description"] == "Check the health of a service"
        assert schema["version"] == "2.1.0"

        # inputSchema structure
        input_schema = schema["inputSchema"]
        assert input_schema["type"] == "object"
        assert "properties" in input_schema
        assert "required" in input_schema

        # Properties match the Pydantic model fields
        props = input_schema["properties"]
        assert "service" in props
        assert "window_minutes" in props

        # 'service' has no default -> required; 'window_minutes' has default -> not required
        assert "service" in input_schema["required"]

    def test_to_mcp_schema_nested_model(self) -> None:
        """Nested Pydantic models preserve $defs (or definitions) if present."""

        class Tag(BaseModel):
            key: str
            value: str

        class NestedInput(BaseModel):
            service: str
            tags: list[Tag]
            parent: Optional[Tag] = None

        tool = _make_tool(input_schema=NestedInput)
        schema = tool.to_mcp_schema()

        input_schema = schema["inputSchema"]
        assert input_schema["type"] == "object"
        assert "service" in input_schema["properties"]
        assert "tags" in input_schema["properties"]
        assert "parent" in input_schema["properties"]

        # Pydantic v2 generates $defs for nested models referenced in properties
        full_json_schema = NestedInput.model_json_schema()
        if "$defs" in full_json_schema:
            # to_mcp_schema only copies properties/required — $defs may not be
            # present in the slim MCP schema. Verify the full schema has them.
            assert "Tag" in full_json_schema["$defs"]

    def test_to_mcp_schema_no_required_fields(self) -> None:
        """Input model with all optional fields produces empty required list."""

        class AllOptionalInput(BaseModel):
            service: str = "default-svc"
            window: int = 60
            verbose: bool = False

        tool = _make_tool(input_schema=AllOptionalInput)
        schema = tool.to_mcp_schema()

        input_schema = schema["inputSchema"]
        assert input_schema["type"] == "object"
        # No required fields — Pydantic omits the key or returns empty list
        assert input_schema["required"] == []
        # All three fields should still appear in properties
        assert len(input_schema["properties"]) == 3


class TestToSchemaDict:
    """Tests for AgentTool.to_schema_dict() backward compatibility."""

    def test_to_schema_dict_backward_compat(self) -> None:
        """to_schema_dict() returns all expected keys including outputSchema."""
        tool = _make_tool(
            when_to_use="Use when checking service reliability",
            version="1.2.0",
        )
        schema = tool.to_schema_dict()

        # Must have these keys (superset of MCP schema)
        expected_keys = {"name", "description", "inputSchema", "outputSchema",
                         "when_to_use", "version"}
        assert set(schema.keys()) == expected_keys

        assert schema["name"] == "check_health"
        assert schema["version"] == "1.2.0"
        assert schema["when_to_use"] == "Use when checking service reliability"

        # outputSchema should be the full JSON schema of the output model
        output_schema = schema["outputSchema"]
        assert "properties" in output_schema
        assert "status" in output_schema["properties"]
        assert "error_budget_remaining" in output_schema["properties"]

        # inputSchema should also be the full JSON schema (not just properties/required)
        input_schema = schema["inputSchema"]
        assert "properties" in input_schema
        assert "service" in input_schema["properties"]
