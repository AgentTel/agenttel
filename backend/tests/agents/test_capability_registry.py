"""Integration tests for the agent capability infrastructure.

Verifies: CapabilityRegistry + BaseAgent upgrades + coordinator integration.
Uses a mock agent with one tool — no domain agent code involved.
"""
from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.capabilities import CapabilityRegistry, capability_registry
from agenttel_server.agents.coordinator import AgentMessage, coordinator
from agenttel_server.models.agent import AgentAction, AgentStatus
from agenttel_server.models.capabilities import (
    AgentTool,
    SynthesisContribution,
    ToolCallContext,
    ToolErrorCode,
)

# -- Fixtures --

class EchoInput(BaseModel):
    text: str = "hello"

class EchoOutput(BaseModel):
    echoed: str = ""

    def to_synthesis(self) -> SynthesisContribution:
        return SynthesisContribution(
            evidence=[f"Echo: {self.echoed}"],
            summary=f"Echoed: {self.echoed}",
            confidence=1.0,
        )


class MockAgent(BaseAgent):
    """Minimal agent with one tool for testing."""

    def __init__(self):
        super().__init__(
            agent_id="mock-agent",
            name="Mock Agent",
            description="Test agent for capability registry",
        )

    def register_capabilities(self) -> list[AgentTool]:
        async def echo_handler(inp: EchoInput, ctx: ToolCallContext) -> EchoOutput:
            return EchoOutput(echoed=inp.text.upper())

        return [
            AgentTool(
                name="echo",
                description="Echo input text back uppercased for testing",
                input_schema=EchoInput,
                output_schema=EchoOutput,
                handler=echo_handler,
                when_to_use="When you need to echo text for testing purposes",
                tags=["test", "echo"],
            ),
        ]

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return action

    async def handle_message(self, message: AgentMessage) -> dict[str, object]:
        """Legacy handler for backward compat testing."""
        if message.query == "legacy_query":
            return {"legacy": True, "text": "legacy response"}
        return {"error": f"Unknown query: {message.query}"}


@pytest.fixture
def fresh_registry():
    """Return a fresh CapabilityRegistry (not the singleton)."""
    return CapabilityRegistry()


@pytest.fixture
def mock_agent():
    """Return a MockAgent instance (not started)."""
    return MockAgent()


# -- Tests --

class TestToolErrorCode:
    def test_all_codes_exist(self):
        assert len(ToolErrorCode) == 7
        assert ToolErrorCode.VALIDATION_ERROR.value == "VALIDATION_ERROR"
        assert ToolErrorCode.TIMEOUT.value == "TIMEOUT"

class TestSynthesisContribution:
    def test_defaults(self):
        s = SynthesisContribution()
        assert s.confidence == 0.5
        assert s.severity == "info"
        assert s.evidence == []

    def test_confidence_bounds(self):
        with pytest.raises(ValueError):
            SynthesisContribution(confidence=1.5)
        with pytest.raises(ValueError):
            SynthesisContribution(confidence=-0.1)

class TestCapabilityRegistryStorage:
    def test_register_and_get(self, fresh_registry):
        tool = AgentTool(
            name="t1", description="Test tool number one",
            input_schema=EchoInput, output_schema=EchoOutput,
            handler=lambda: None,
        )
        fresh_registry.register_tools("a1", [tool])
        assert len(fresh_registry.get_tools("a1")) == 1
        assert len(fresh_registry.list_all_tools()) == 1

    def test_unregister(self, fresh_registry):
        tool = AgentTool(
            name="t1", description="Test tool number one",
            input_schema=EchoInput, output_schema=EchoOutput,
            handler=lambda: None,
        )
        fresh_registry.register_tools("a1", [tool])
        fresh_registry.unregister_tools("a1")
        assert len(fresh_registry.get_tools("a1")) == 0
        assert len(fresh_registry.list_all_tools()) == 0

    def test_unregister_nonexistent(self, fresh_registry):
        # Should not raise
        fresh_registry.unregister_tools("nonexistent")

    def test_register_replaces(self, fresh_registry):
        t1 = AgentTool(name="t1", description="First tool version one", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None)
        t2 = AgentTool(name="t2", description="Second tool version one", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None)
        fresh_registry.register_tools("a1", [t1])
        fresh_registry.register_tools("a1", [t2])
        tools = fresh_registry.get_tools("a1")
        assert len(tools) == 1
        assert tools[0].name == "t2"

class TestCapabilityRegistryFindTools:
    def test_find_by_description(self, fresh_registry):
        t1 = AgentTool(name="perf", description="Find performance bottlenecks in services", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None, tags=["performance"])
        t2 = AgentTool(name="alerts", description="Get active monitoring alerts now", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None, tags=["alerts"])
        fresh_registry.register_tools("perf", [t1])
        fresh_registry.register_tools("mon", [t2])

        results = fresh_registry.find_tools("performance bottlenecks")
        assert len(results) >= 1
        assert results[0].name == "perf"

    def test_find_empty_need(self, fresh_registry):
        assert fresh_registry.find_tools("") == []

    def test_find_with_agent_filter(self, fresh_registry):
        t1 = AgentTool(name="t1", description="Find performance bottlenecks here", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None)
        t2 = AgentTool(name="t2", description="Find performance issues here also", input_schema=EchoInput, output_schema=EchoOutput, handler=lambda: None)
        fresh_registry.register_tools("a1", [t1])
        fresh_registry.register_tools("a2", [t2])
        results = fresh_registry.find_tools("performance", agent_id="a1")
        assert all(t.name == "t1" for t in results)

class TestCapabilityRegistryCallTool:
    @pytest.mark.asyncio
    async def test_call_success(self, fresh_registry):
        async def handler(inp: EchoInput, ctx: ToolCallContext) -> EchoOutput:
            return EchoOutput(echoed=inp.text.upper())

        tool = AgentTool(name="echo", description="Echo the input text uppercased", input_schema=EchoInput, output_schema=EchoOutput, handler=handler)
        fresh_registry.register_tools("test", [tool])
        ctx = ToolCallContext(tenant_id="t1")
        result = await fresh_registry.call_tool("test", "echo", {"text": "hello"}, ctx)
        assert result.success
        assert result.data.echoed == "HELLO"
        assert result.latency_ms > 0

    @pytest.mark.asyncio
    async def test_call_not_found(self, fresh_registry):
        ctx = ToolCallContext(tenant_id="t1")
        result = await fresh_registry.call_tool("no", "no", {}, ctx)
        assert not result.success
        assert result.error.code == ToolErrorCode.TOOL_NOT_FOUND

    @pytest.mark.asyncio
    async def test_call_validation_error(self, fresh_registry):
        class StrictInput(BaseModel):
            required: str

        async def handler(inp, ctx):
            return EchoOutput(echoed="ok")

        tool = AgentTool(name="strict", description="Strict input validation test tool", input_schema=StrictInput, output_schema=EchoOutput, handler=handler)
        fresh_registry.register_tools("test", [tool])
        ctx = ToolCallContext(tenant_id="t1")
        result = await fresh_registry.call_tool("test", "strict", {}, ctx)
        assert not result.success
        assert result.error.code == ToolErrorCode.VALIDATION_ERROR

    @pytest.mark.asyncio
    async def test_call_handler_error(self, fresh_registry):
        async def bad_handler(inp, ctx):
            raise ValueError("boom")

        tool = AgentTool(name="bad", description="Handler that raises an error", input_schema=EchoInput, output_schema=EchoOutput, handler=bad_handler)
        fresh_registry.register_tools("test", [tool])
        ctx = ToolCallContext(tenant_id="t1")
        result = await fresh_registry.call_tool("test", "bad", {}, ctx)
        assert not result.success
        assert result.error.code == ToolErrorCode.HANDLER_ERROR

    @pytest.mark.asyncio
    async def test_call_timeout(self, fresh_registry):
        async def slow_handler(inp, ctx):
            await asyncio.sleep(10)
            return EchoOutput(echoed="late")

        tool = AgentTool(name="slow", description="Handler that times out forever", input_schema=EchoInput, output_schema=EchoOutput, handler=slow_handler, timeout_seconds=0.1)
        fresh_registry.register_tools("test", [tool])
        ctx = ToolCallContext(tenant_id="t1")
        result = await fresh_registry.call_tool("test", "slow", {}, ctx)
        assert not result.success
        assert result.error.code == ToolErrorCode.TIMEOUT


class TestBaseAgentCapabilityMethods:
    def test_register_capabilities_default(self, mock_agent):
        # Before overriding, default BaseAgent returns []
        class Bare(BaseAgent):
            async def observe(self): return {}
            async def reason(self, o): return {}
            async def decide(self, a): return []
            async def act(self, a): return a
        bare = Bare("bare", "Bare", "bare")
        assert bare.register_capabilities() == []

    def test_mock_agent_registers_tools(self, mock_agent):
        tools = mock_agent.register_capabilities()
        assert len(tools) == 1
        assert tools[0].name == "echo"

    def test_discover_tools(self, mock_agent):
        mock_agent.start()
        results = mock_agent.discover_tools("echo test")
        assert len(results) >= 1
        mock_agent.stop()

    @pytest.mark.asyncio
    async def test_call_tool_from_agent(self, mock_agent):
        mock_agent.start()
        result = await mock_agent.call_tool("mock-agent", "echo", {"text": "test"})
        assert result.success
        assert result.data.echoed == "TEST"
        mock_agent.stop()


class TestDispatchMessageIntegration:
    @pytest.mark.asyncio
    async def test_dispatch_routes_to_tool(self, mock_agent):
        mock_agent.start()
        msg = AgentMessage(from_agent="test", to_agent="mock-agent", query="echo", params={"text": "hi"})
        result = await mock_agent._dispatch_message(msg)
        assert "echoed" in result
        assert result["echoed"] == "HI"
        mock_agent.stop()

    @pytest.mark.asyncio
    async def test_dispatch_falls_back_to_handle_message(self, mock_agent):
        mock_agent.start()
        msg = AgentMessage(from_agent="test", to_agent="mock-agent", query="legacy_query")
        result = await mock_agent._dispatch_message(msg)
        assert result.get("legacy") is True
        mock_agent.stop()

    @pytest.mark.asyncio
    async def test_coordinator_send_through_dispatch(self, mock_agent):
        mock_agent.start()
        # coordinator.send should go through _dispatch_message
        msg = AgentMessage(from_agent="test", to_agent="mock-agent", query="echo", params={"text": "coord"})
        resp = await coordinator.send(msg)
        assert resp.error is None
        assert resp.data.get("echoed") == "COORD"
        mock_agent.stop()

    @pytest.mark.asyncio
    async def test_coordinator_send_legacy_fallback(self, mock_agent):
        mock_agent.start()
        msg = AgentMessage(from_agent="test", to_agent="mock-agent", query="legacy_query")
        resp = await coordinator.send(msg)
        assert resp.error is None
        assert resp.data.get("legacy") is True
        mock_agent.stop()


class TestStartStopLifecycle:
    def test_start_registers_stop_unregisters(self, mock_agent):
        mock_agent.start()
        assert mock_agent.status == AgentStatus.RUNNING
        assert len(capability_registry.get_tools("mock-agent")) == 1

        mock_agent.stop()
        assert mock_agent.status == AgentStatus.STOPPED
        assert len(capability_registry.get_tools("mock-agent")) == 0

    def test_start_with_flag_disabled(self, mock_agent, monkeypatch):
        from agenttel_server import config
        original = config.settings.agent_tools_enabled
        monkeypatch.setattr(config.settings, "agent_tools_enabled", False)

        mock_agent.start()
        assert mock_agent.status == AgentStatus.RUNNING
        # Tools should NOT be registered when flag is off
        assert len(capability_registry.get_tools("mock-agent")) == 0
        mock_agent.stop()

        monkeypatch.setattr(config.settings, "agent_tools_enabled", original)
