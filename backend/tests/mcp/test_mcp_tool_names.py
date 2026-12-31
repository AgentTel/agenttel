"""Tool names and annotations over MCP: one name per tool, namespaced by its agent, and the hints MCP defines.

    tools/list ──▶ "<namespace>_<tool>" for every tool, none twice, each fitting the spec's names, each with
                   readOnlyHint and destructiveHint from its side effects (an external server's: openWorldHint only)
    tools/call ──▶ that name, or "agent_id/tool"; a tool's bare name is not found, as it could be two tools
    register_tools ─▶ a tool whose MCP name another has: ToolNameClashError, and nothing changes

MCP spec 2025-11-25, server/tools, "Tool Names"; schema, ToolAnnotations.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from agenttel_server.agents.capabilities import (
    ToolNameClashError,
    capability_registry,
    check_mcp_names,
)
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.mcp.external_agent import _without_name_clashes
from agenttel_server.mcp.models import ExternalMcpServer, McpToolSchema
from agenttel_server.mcp.router import router as mcp_router
from agenttel_server.mcp.server import McpJsonRpcHandler
from agenttel_server.models.capabilities import (
    AgentTool,
    ToolCallContext,
    ToolSideEffect,
    mcp_namespace,
    mcp_tool_name,
)
from agenttel_server.plugins import build_agents

# The spec's characters and length; the Claude API's names (^[a-zA-Z0-9_-]{1,128}$) leave out the dot, as ours do.
SPEC_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
CLAUDE_API_NAME = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

EXPECTED_HINTS = {
    ToolSideEffect.READ: {"readOnlyHint": True, "destructiveHint": False},
    ToolSideEffect.WRITE: {"readOnlyHint": False, "destructiveHint": False},
    ToolSideEffect.DESTRUCTIVE: {"readOnlyHint": False, "destructiveHint": True},
}


class _In(BaseModel):
    pass


class _Out(BaseModel):
    agent: str


def _tool(name: str, answer: str = "", side_effects: ToolSideEffect = ToolSideEffect.READ) -> AgentTool:
    async def handler(_: _In, __: ToolCallContext) -> _Out:
        return _Out(agent=answer)

    return AgentTool(
        name=name, description="A tool for the naming tests", input_schema=_In, output_schema=_Out,
        handler=handler, side_effects=side_effects,
    )


def _rpc(method: str, params: dict | None = None) -> dict:
    body: dict = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return body


@pytest.fixture
def empty_registry():
    """The registry with nothing in it for the test, and as it was afterwards."""
    saved = (dict(capability_registry._tools), dict(capability_registry._tool_index), dict(capability_registry._tenant_tools))
    capability_registry._tools.clear()
    capability_registry._tool_index.clear()
    capability_registry._tenant_tools.clear()
    yield capability_registry
    capability_registry._tools.clear()
    capability_registry._tool_index.clear()
    capability_registry._tenant_tools.clear()
    capability_registry._tools.update(saved[0])
    capability_registry._tool_index.update(saved[1])
    capability_registry._tenant_tools.update(saved[2])


@pytest.fixture
def installed(empty_registry):
    """Every installed agent's tools, registered as an agent's start() registers them: through the guard."""
    built = AgentRegistry()
    build_agents(built, None)
    pairs: dict[tuple[str, str], AgentTool] = {}
    for agent in built._agents.values():
        tools = agent.register_capabilities() or []
        capability_registry.register_tools(agent.id, tools)
        pairs.update({(agent.id, tool.name): tool for tool in tools})
    assert pairs
    return pairs


async def _listed(tenant: str = "tenant-names") -> list[dict]:
    resp = await McpJsonRpcHandler().handle(_rpc("tools/list"), tenant, can_write=True)
    return resp["result"]["tools"]


async def _call(name: str, tenant: str = "tenant-names") -> dict:
    return await McpJsonRpcHandler().handle(_rpc("tools/call", {"name": name, "arguments": {}}), tenant, can_write=True)


def _answer(resp: dict) -> str:
    return json.loads(resp["result"]["content"][0]["text"])["agent"]


# --- tools/list, with every installed agent's tools --------------------------------------------------------


async def test_every_installed_tool_is_listed_once_by_a_name_the_spec_allows(installed):
    tools = await _listed()
    names = [t["name"] for t in tools]

    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)
    assert sorted(names) == sorted(mcp_tool_name(agent, tool) for agent, tool in installed)
    for name in names:
        assert SPEC_NAME.fullmatch(name) and CLAUDE_API_NAME.fullmatch(name), name


async def test_every_installed_tool_says_both_hints_from_its_side_effects(installed):
    by_name = {mcp_tool_name(agent, tool): spec for (agent, tool), spec in installed.items()}
    for entry in await _listed():
        assert entry["annotations"] == EXPECTED_HINTS[by_name[entry["name"]].side_effects], entry["name"]


async def test_the_two_budget_tools_have_a_name_each(installed):
    names = {t["name"] for t in await _listed()}
    assert {"slo_get_budget_status", "error_budget_get_budget_status"} <= names
    assert "get_budget_status" not in names


def test_no_installed_tools_bare_name_is_another_tools_mcp_name(installed):
    """A tool's own name is never another tool's MCP name, so a client that sends it gets nothing, not a
    different tool."""
    mcp_names = {mcp_tool_name(agent, tool) for agent, tool in installed}
    assert sorted({tool for _, tool in installed} & mcp_names) == []


# --- how a name is made --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("agent_id", "namespace"), [
    ("slo-agent", "slo"),
    ("error-budget-agent", "error_budget"),
    ("payment-health", "payment_health"),
    ("external:GitHub", "ext_github"),
    ("external:my server.v2", "ext_my_server_v2"),
])
def test_the_namespace_comes_from_the_agent_id(agent_id, namespace):
    assert mcp_namespace(agent_id) == namespace


def test_a_server_name_with_no_letter_or_digit_gets_a_digest():
    namespace = mcp_namespace("external:日本")
    assert re.fullmatch(r"ext_[0-9a-f]{8}", namespace)
    assert namespace != mcp_namespace("external:中国")


def test_a_character_mcp_cant_hold_becomes_an_underscore():
    assert mcp_tool_name("external:fs", "read.file/v2") == "ext_fs_read_file_v2"
    assert mcp_tool_name("external:fs", "read-file") == "ext_fs_read-file"


# --- tools/call -----------------------------------------------------------------------------------------------


@pytest.fixture
def two_agents_one_name(empty_registry):
    capability_registry.register_tools("alpha-agent", [_tool("ping_me", "alpha")])
    capability_registry.register_tools("beta-agent", [_tool("ping_me", "beta")])


async def test_a_call_by_mcp_name_reaches_that_agent(two_agents_one_name):
    assert _answer(await _call("alpha_ping_me")) == "alpha"
    assert _answer(await _call("beta_ping_me")) == "beta"


async def test_a_call_by_agent_and_tool_still_works(two_agents_one_name):
    assert _answer(await _call("beta-agent/ping_me")) == "beta"


async def test_a_bare_name_is_not_found_even_with_one_holder(two_agents_one_name):
    """No alias for the names tools/list gave before: "ping_me" is two tools here, and would be ambiguous the day a
    second agent adds it."""
    assert (await _call("ping_me"))["error"]["code"] == -32601
    capability_registry.register_tools("gamma-agent", [_tool("only_here", "gamma")])
    assert (await _call("only_here"))["error"]["code"] == -32601
    assert _answer(await _call("gamma_only_here")) == "gamma"


async def test_a_name_nobody_has_is_not_found(two_agents_one_name):
    resp = await _call("gamma_ping_me")
    assert resp["error"]["code"] == -32601


# --- the guard ------------------------------------------------------------------------------------------------


def test_two_agents_cant_end_up_with_one_mcp_name(empty_registry):
    capability_registry.register_tools("foo-agent", [_tool("bar_baz")])
    with pytest.raises(ToolNameClashError, match="foo_bar_baz"):
        capability_registry.register_tools("foo-bar-agent", [_tool("baz")])
    assert capability_registry.get_tools("foo-bar-agent") == []
    assert capability_registry.get_tool("foo-agent", "bar_baz") is not None


def test_an_agent_registering_again_doesnt_clash_with_itself(empty_registry):
    capability_registry.register_tools("foo-agent", [_tool("bar")])
    capability_registry.register_tools("foo-agent", [_tool("bar"), _tool("baz")])
    assert [t.name for t in capability_registry.get_tools("foo-agent")] == ["bar", "baz"]


def test_a_clash_leaves_the_agents_tools_as_they_were(empty_registry):
    capability_registry.register_tools("foo-agent", [_tool("bar")])
    with pytest.raises(ToolNameClashError):
        capability_registry.register_tools("foo-agent", [_tool("baz"), _tool("baz")])
    assert [t.name for t in capability_registry.get_tools("foo-agent")] == ["bar"]


def test_a_name_too_long_for_mcp_is_refused(empty_registry):
    with pytest.raises(ToolNameClashError, match="isn't an MCP tool name"):
        capability_registry.register_tools(f"{'a' * 40}-agent", [_tool("b" * 90)])


@pytest.mark.parametrize("agent_id", ["ext-agent", "ext-github-agent"])
def test_a_built_in_agent_cant_take_the_external_namespace(empty_registry, agent_id):
    with pytest.raises(ToolNameClashError, match="kept for external servers"):
        capability_registry.register_tools(agent_id, [_tool("search")])


def test_a_tenants_servers_cant_share_a_name_but_two_tenants_can(empty_registry):
    capability_registry.register_tools("external:my server", [_tool("search")], tenant_id="t1")
    with pytest.raises(ToolNameClashError, match="ext_my_server_search"):
        capability_registry.register_tools("external:my_server", [_tool("search")], tenant_id="t1")
    capability_registry.register_tools("external:my_server", [_tool("search")], tenant_id="t2")
    assert set(capability_registry.mcp_tools("t1")) == {"ext_my_server_search"}
    assert set(capability_registry.mcp_tools("t2")) == {"ext_my_server_search"}


def test_the_connector_skips_a_clashing_tool_and_keeps_the_others(empty_registry):
    server = ExternalMcpServer(name="fs", url="http://127.0.0.1:9/mcp", tenant_id="t1")
    names = ["read.file", "read_file", "write_file"]
    schemas = [McpToolSchema(name=n) for n in names]
    kept_schemas, kept_tools = _without_name_clashes(server, schemas, [_tool(n) for n in names])
    assert [s.name for s in kept_schemas] == ["read.file", "write_file"]
    assert [t.name for t in kept_tools] == ["read.file", "write_file"]
    capability_registry.register_tools("external:fs", kept_tools, tenant_id="t1")


# --- an external server's hints -------------------------------------------------------------------------------


async def test_an_external_tool_says_only_that_it_reaches_outside(empty_registry):
    """Its read-only hint is its server's word, untrusted until an admin says so: not passed on as ours."""
    capability_registry.register_tools(
        "external:theirs", [_tool("lookup", side_effects=ToolSideEffect.READ)], tenant_id="tenant-names",
    )
    (entry,) = await _listed()
    assert entry["name"] == "ext_theirs_lookup"
    assert entry["annotations"] == {"openWorldHint": True}


async def test_an_external_tool_is_called_by_its_mcp_name(empty_registry):
    capability_registry.register_tools("external:theirs", [_tool("lookup", "external")], tenant_id="tenant-names")
    assert _answer(await _call("ext_theirs_lookup")) == "external"
    assert (await _call("ext_theirs_lookup", tenant="someone-else"))["error"]["code"] == -32601


# --- GET /mcp/docs --------------------------------------------------------------------------------------------


async def test_the_docs_give_the_name_to_call(two_agents_one_name):
    app = FastAPI()
    app.include_router(mcp_router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        docs = (await client.get("/mcp/docs")).json()["data"]["agents"]
    entry = docs["beta-agent"]["tools"][0]
    assert entry["name"] == "beta_ping_me"
    assert entry["tool_name"] == "ping_me"
    assert entry["call_format"]["params"]["name"] == "beta_ping_me"
    assert entry["annotations"] == {"readOnlyHint": True, "destructiveHint": False}


# --- at startup ------------------------------------------------------------------------------------------------


class _Agent:
    def __init__(self, agent_id: str, *names: str) -> None:
        self.id = agent_id
        self._names = names

    def register_capabilities(self) -> list[AgentTool]:
        return [_tool(name) for name in self._names]


def test_the_installed_agents_pass_the_startup_check():
    built = AgentRegistry()
    build_agents(built, None)
    check_mcp_names(list(built._agents.values()))


def test_a_duplicate_name_stops_the_server_from_starting(empty_registry):
    with pytest.raises(ToolNameClashError, match="slo_get_budget_status"):
        check_mcp_names([_Agent("slo-agent", "get_budget_status"), _Agent("slo", "get_budget_status")])
    assert capability_registry.get_tools("slo") == []  # the real registry is untouched


def test_startup_runs_the_check():
    import inspect

    from agenttel_server import main

    assert "check_mcp_names(" in inspect.getsource(main.lifespan)


def test_an_agent_whose_tools_clash_does_not_start_without_them(empty_registry, monkeypatch):
    """BaseAgent.start() carries on without tools when registering fails for another reason; a clash it raises."""
    from agenttel_server.agents.base import BaseAgent
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "agent_tools_enabled", True)
    capability_registry.register_tools("clash-agent", [_tool("ping")])

    class Clashing(BaseAgent):
        async def observe(self): return {}
        async def reason(self, observations): return {}
        async def decide(self, analysis): return []
        async def act(self, action): return action
        async def learn(self, actions): return None

        def register_capabilities(self):
            return [_tool("ping")]

    with pytest.raises(ToolNameClashError):
        Clashing("clash", "Clash", "Clashes with clash-agent").start()
