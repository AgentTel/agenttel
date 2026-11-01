"""What ``POST /mcp`` says when a tool fails, or is given a value nothing can hold.

    a handler raises ─────────────▶ HANDLER_ERROR with a fixed sentence; the text goes to the log
    a handler says why it failed ─▶ ToolFailedError: its sentence is written for the caller
    a value Postgres can't hold ──▶ -32602, as the app's odd-input check answers, and the tool doesn't run
"""

from __future__ import annotations

import logging

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict

from agenttel_server.agents.capabilities import CapabilityRegistry, capability_registry
from agenttel_server.api.odd_input import INVALID_INPUT_MESSAGE
from agenttel_server.main import include_mcp_routes
from agenttel_server.mcp.server import McpJsonRpcHandler
from agenttel_server.models.capabilities import (
    AgentTool,
    ToolCallContext,
    ToolErrorCode,
    ToolFailedError,
)

AGENT = "odd-input-test"


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


@pytest.fixture
def tool():
    calls: list[dict] = []

    async def handler(validated: _Open, _context: ToolCallContext) -> _Open:
        calls.append(validated.model_dump())
        return _Open()

    capability_registry.register_tools(AGENT, [AgentTool(
        name="takes_anything", description="Takes any arguments at all", input_schema=_Open, output_schema=_Open, handler=handler,
    )])
    yield calls
    capability_registry.unregister_tools(AGENT)


async def test_a_handlers_exception_text_stays_in_the_log(caplog):
    registry = CapabilityRegistry()

    async def boom(_input: _Open, _context: ToolCallContext) -> _Open:
        raise ValueError("invalid byte sequence near SECRET-VALUE")

    registry.register_tools("a", [AgentTool(
        name="boom", description="Raises with text in it", input_schema=_Open, output_schema=_Open, handler=boom,
    )])

    with caplog.at_level(logging.ERROR):
        result = await registry.call_tool("a", "boom", {}, ToolCallContext(tenant_id="t"))

    assert result.error.code == ToolErrorCode.HANDLER_ERROR
    assert "SECRET-VALUE" not in result.error.message
    assert "SECRET-VALUE" in caplog.text


async def test_a_handler_can_say_why_in_a_sentence_it_wrote(caplog):
    registry = CapabilityRegistry()

    async def refuse(_input: _Open, _context: ToolCallContext) -> _Open:
        raise ToolFailedError("The server answered with an error")

    registry.register_tools("a", [AgentTool(
        name="refuse", description="Fails on purpose", input_schema=_Open, output_schema=_Open, handler=refuse,
    )])

    result = await registry.call_tool("a", "refuse", {}, ToolCallContext(tenant_id="t"))

    assert result.error.code == ToolErrorCode.HANDLER_ERROR
    assert result.error.message == "The server answered with an error"


@pytest.mark.parametrize("arguments", [
    {"service": "x\x00y"},
    {"s\x00": 1},
    {"nested": {"deep": [{"service": "x\x00y"}]}},
    {"service": "half \ud800 a pair"},
    {"time_range_minutes": 10**30},
    {"time_range_minutes": -(10**30)},
    {"nested": [[2**63]]},
    {"threshold": float("inf")},
    {"threshold": float("nan")},
])
async def test_a_value_nothing_can_hold_is_refused_before_the_tool_runs(tool, arguments, isolated_test_tenant):
    answer = await McpJsonRpcHandler().handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"{AGENT}/takes_anything", "arguments": arguments}},
        tenant_id=isolated_test_tenant, can_write=True,
    )
    assert answer["error"] == {"code": -32602, "message": INVALID_INPUT_MESSAGE}
    assert tool == []


@pytest.mark.parametrize("arguments", [
    {"service": "checkout", "limit": 2**63 - 1, "low": -(2**63), "ratio": 0.5, "on": True, "none": None},
    {"nested": {"deep": ["a", 1, {"b": "ü 🙂"}]}},
])
async def test_ordinary_values_pass(tool, arguments, isolated_test_tenant):
    answer = await McpJsonRpcHandler().handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"{AGENT}/takes_anything", "arguments": arguments}},
        tenant_id=isolated_test_tenant, can_write=True,
    )
    assert "error" not in answer, answer
    assert len(tool) == 1


async def test_a_nul_over_the_wire_gets_the_plain_answer(tool, isolated_test_tenant):
    from fastapi import FastAPI

    app = FastAPI()
    include_mcp_routes(app)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": f"{AGENT}/takes_anything", "arguments": {"service": "x\x00y"}},
        })
    assert resp.status_code == 200
    assert resp.json()["error"]["message"] == INVALID_INPUT_MESSAGE
    assert "invalid byte" not in resp.text


# --- arguments that don't fit the tool's input ------------------------------------------------


class _NeedsANumber(BaseModel):
    n: int


@pytest.fixture
def typed_tool():
    async def handler(_validated: _NeedsANumber, _context: ToolCallContext) -> _Open:
        return _Open()

    capability_registry.register_tools(AGENT, [AgentTool(
        name="needs_a_number", description="Takes a number and nothing else", input_schema=_NeedsANumber, output_schema=_Open, handler=handler,
    )])
    yield
    capability_registry.unregister_tools(AGENT)


@pytest.mark.parametrize(("arguments", "sentence"), [
    ({"s": "SECRETARG"}, "n: Field required"),
    ({"n": "SECRETARG"}, "n: Input should be a valid integer"),
])
async def test_a_validation_failure_says_where_and_what_and_nothing_else(typed_tool, arguments, sentence):
    result = await capability_registry.call_tool(
        AGENT, "needs_a_number", arguments, ToolCallContext(tenant_id="t", caller_agent_id="test"),
    )

    assert result.success is False
    assert result.error.code == ToolErrorCode.VALIDATION_ERROR
    assert sentence in result.error.message
    for leaked in ("SECRETARG", "_NeedsANumber", "errors.pydantic.dev", "input_value", "type="):
        assert leaked not in result.error.message
    assert result.error.details == {}


async def test_a_mcp_validation_failure_answers_the_same_sentence(typed_tool):
    answer = await McpJsonRpcHandler().handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": f"{AGENT}/needs_a_number", "arguments": {"n": "SECRETARG"}}},
        tenant_id="t", can_write=True,
    )

    assert answer["error"]["code"] == -32000
    assert answer["error"]["message"].startswith("Input validation failed: n: ")
    assert "SECRETARG" not in answer["error"]["message"]
