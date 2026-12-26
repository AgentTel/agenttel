"""Global capability registry — the single source of truth for agent tools.

Dependency rules:
  - Imports from models/capabilities.py ONLY (plus stdlib)
  - NEVER imports from any agent implementation (slo/, error_budget/, etc.)
  - Agent code imports FROM this module (via base.py)

A built-in agent's tools are every tenant's. An external server's belong to one tenant, and are only
for a person calling them over POST /mcp: no agent's or chat's pool holds one, so no LLM picks one.

    register_tools("external:x", tools, tenant_id="a") ──▶ kept apart, under ("a", "external:x")
    call_tool("external:x", ..., context) ───────────────▶ only a person's over /mcp (context.caller_agent_id
                                                            MCP_CALLER), of the context's tenant; else not found
    list / find / get (any tenant) ──────────────────────▶ built-ins only
    tools_by_agent(tenant_id="a", external=True) ────────▶ built-ins plus a's: what a person over /mcp, or
                                                            the pages that list them, sees
    get_tools("external:x", tenant_id="a") ──────────────▶ that server's, by name (its connector's)
    self._tools ─────────────────────────────────────────▶ built-ins only

So code that doesn't say which tenant it is working for, and that a person is asking, can't reach an
external tool.

Over MCP a tool has one more name, its agent's namespace and its own (``models/capabilities.py``
``mcp_tool_name``: ``slo_get_budget_status``), and no two tools a tenant can see may share one:

    register_tools(agent_id, tools[, tenant_id]) ─▶ a name another agent's tool has, or one MCP can't hold
                                                     ──▶ ToolNameClashError, and nothing changes
    mcp_tools(tenant_id) ─────────────────────────▶ MCP name -> (agent_id, tool): what tools/list sends

A built-in agent's namespace is never an external server's ("ext", "ext_..."), so a tenant's server can't take
a name a built-in agent later needs: a clash is between built-in agents, or within one tenant's servers.
"""
from __future__ import annotations

import asyncio
import logging
import time

from pydantic import ValidationError

from agenttel_server.models.capabilities import (
    EXTERNAL_AGENT_PREFIX,
    EXTERNAL_MCP_NAMESPACE,
    MCP_CALLER,
    MCP_TOOL_NAME_PATTERN,
    TOOL_FAILED_MESSAGE,
    AgentTool,
    SynthesisContribution,
    ToolCallContext,
    ToolCallResult,
    ToolError,
    ToolErrorCode,
    ToolFailedError,
    ToolIntent,
    ToolSideEffect,
    mcp_namespace,
    mcp_tool_name,
)
from agenttel_server.platform import self_telemetry

logger = logging.getLogger(__name__)

# Re-export model types so consumers can do:
#   from agenttel_server.agents.capabilities import capability_registry, SynthesisContribution
__all__ = [
    "CapabilityRegistry",
    "ToolNameClashError",
    "capability_registry",
    "AgentTool",
    "ToolCallResult",
    "ToolCallContext",
    "ToolError",
    "ToolErrorCode",
    "ToolIntent",
    "ToolSideEffect",
    "SynthesisContribution",
]


def _validation_sentence(exc: Exception) -> str:
    """Where the input is wrong and how, from pydantic's parts: not its text, which holds the value, the model's name and a link."""
    if not isinstance(exc, ValidationError):
        return "the arguments don't fit this tool"
    return "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors(include_url=False, include_input=False)
    )


class ToolNameClashError(ValueError):
    """Tools that can't be registered: each would have an MCP name another tool has, or one MCP can't hold."""

    def __init__(self, agent_id: str, conflicts: list[tuple[AgentTool, str]]) -> None:
        self.agent_id = agent_id
        self.conflicts = conflicts
        reasons = "; ".join(f"'{tool.name}': {why}" for tool, why in conflicts)
        super().__init__(f"Agent '{agent_id}' can't register these tools over MCP: {reasons}")


class CapabilityRegistry:
    """Stores, indexes, and invokes agent tools.

    Singleton. In-memory. All agents register tools on start(),
    unregister on stop(). Any agent can discover and call tools.
    """

    def __init__(self) -> None:
        # agent_id -> list of AgentTool
        self._tools: dict[str, list[AgentTool]] = {}
        # (agent_id, tool_name) -> AgentTool for O(1) lookup
        self._tool_index: dict[tuple[str, str], AgentTool] = {}
        # (tenant_id, agent_id) -> the tools only that tenant has: its external servers'
        self._tenant_tools: dict[tuple[str, str], list[AgentTool]] = {}

    def register_tools(self, agent_id: str, tools: list[AgentTool], tenant_id: str | None = None) -> None:
        """Register tools for an agent. Replaces any existing tools for that agent.

        Called by BaseAgent.start() after register_capabilities(), and for an external
        server by its connector, with the tenant that registered it (required for those:
        they must never become every tenant's by a missing argument).
        """
        if tenant_id is None and agent_id.startswith(EXTERNAL_AGENT_PREFIX):
            raise ValueError(f"'{agent_id}' needs the tenant it belongs to")

        conflicts = self.mcp_name_conflicts(agent_id, tools, tenant_id=tenant_id)
        if conflicts:
            raise ToolNameClashError(agent_id, conflicts)

        # Unregister existing tools first (idempotent)
        self.unregister_tools(agent_id, tenant_id=tenant_id)

        if tenant_id is not None:
            self._tenant_tools[(tenant_id, agent_id)] = list(tools)
            logger.info("Registered %d tool(s) for agent '%s': %s", len(tools), agent_id, [t.name for t in tools])
            return

        self._tools[agent_id] = list(tools)
        for tool in tools:  # a name twice in the list is a clash, refused above
            self._tool_index[(agent_id, tool.name)] = tool

        logger.info(
            "Registered %d tool(s) for agent '%s': %s",
            len(tools), agent_id, [t.name for t in tools],
        )

    def mcp_name_conflicts(
        self, agent_id: str, tools: list[AgentTool], tenant_id: str | None = None,
    ) -> list[tuple[AgentTool, str]]:
        """The tools of this list that can't have their MCP name, each with why: empty when all can.

        What they'd replace (this agent's own tools, for this tenant) doesn't count; every other tool the same
        callers see does, and so does an earlier tool of the list.
        """
        namespace = mcp_namespace(agent_id)
        external = agent_id.startswith(EXTERNAL_AGENT_PREFIX)
        if not external and (namespace == EXTERNAL_MCP_NAMESPACE or namespace.startswith(f"{EXTERNAL_MCP_NAMESPACE}_")):
            why = f"the namespace '{namespace}' is kept for external servers"
            return [(tool, why) for tool in tools]

        taken: dict[str, tuple[str, str]] = {}
        others = {other: listed for other, listed in self._tools.items() if other != agent_id}
        if tenant_id is not None:
            others.update({
                other: listed for (owner, other), listed in self._tenant_tools.items()
                if owner == tenant_id and other != agent_id
            })
        for other, listed in others.items():
            for tool in listed:
                taken[mcp_tool_name(other, tool.name)] = (other, tool.name)

        conflicts: list[tuple[AgentTool, str]] = []
        for tool in tools:
            name = mcp_tool_name(agent_id, tool.name)
            if not MCP_TOOL_NAME_PATTERN.fullmatch(name):
                conflicts.append((tool, f"'{name}' isn't an MCP tool name (1 to 128 of A-Z, a-z, 0-9, _ and -)"))
            elif name in taken:
                holder, held = taken[name]
                conflicts.append((tool, f"'{name}' is already the MCP name of '{holder}/{held}'"))
            else:
                taken[name] = (agent_id, tool.name)
        return conflicts

    def mcp_tools(self, tenant_id: str | None = None) -> dict[str, tuple[str, AgentTool]]:
        """Every tool this tenant reaches over MCP, by its MCP name: the built-in agents' and its own servers'."""
        return {
            mcp_tool_name(agent_id, tool.name): (agent_id, tool)
            for agent_id, tools in self.tools_by_agent(tenant_id, external=True).items()
            for tool in tools
        }

    def unregister_tools(self, agent_id: str, tenant_id: str | None = None) -> None:
        """Remove all tools for an agent, or a tenant's agent. No-op if it has no tools.

        Called by BaseAgent.stop().
        """
        if tenant_id is not None:
            if self._tenant_tools.pop((tenant_id, agent_id), None):
                logger.info("Unregistered the tools of agent '%s'", agent_id)
            return

        existing = self._tools.pop(agent_id, [])
        for tool in existing:
            self._tool_index.pop((agent_id, tool.name), None)
        if existing:
            logger.info("Unregistered %d tool(s) for agent '%s'", len(existing), agent_id)

    def tools_by_agent(self, tenant_id: str | None = None, *, external: bool = False) -> dict[str, list[AgentTool]]:
        """Every built-in agent's tools; with ``external``, this tenant's own servers' after them. Only what a
        person reaches over POST /mcp, or a page that lists them, passes ``external``: never an agent's or a
        chat's pool, which an LLM picks from."""
        visible = dict(self._tools)
        if tenant_id is not None and external:
            for (owner, agent_id), tools in self._tenant_tools.items():
                if owner == tenant_id:
                    visible[agent_id] = tools
        return visible

    def get_tools(self, agent_id: str | None = None, tenant_id: str | None = None) -> list[AgentTool]:
        """Return tools for a specific agent, or every built-in agent's if agent_id is None: an external
        server's only by its name, with its tenant."""
        if agent_id is not None:
            return list(self.tools_by_agent(tenant_id, external=agent_id.startswith(EXTERNAL_AGENT_PREFIX)).get(agent_id, []))
        visible = self.tools_by_agent(tenant_id)
        # All tools across all agents
        all_tools: list[AgentTool] = []
        for tools in visible.values():
            all_tools.extend(tools)
        return all_tools

    def list_all_tools(self, tenant_id: str | None = None) -> list[AgentTool]:
        """Return all registered tools across the built-in agents.

        Convenience alias for get_tools(agent_id=None).
        """
        return self.get_tools(agent_id=None, tenant_id=tenant_id)

    def get_tool(self, agent_id: str, tool_name: str, tenant_id: str | None = None) -> AgentTool | None:
        """One tool by name, if this tenant has it."""
        tool = self._tool_index.get((agent_id, tool_name))
        if tool is not None or tenant_id is None:
            return tool
        return next((t for t in self._tenant_tools.get((tenant_id, agent_id), []) if t.name == tool_name), None)

    async def call_tool(
        self,
        agent_id: str,
        tool_name: str,
        params: dict[str, object],
        context: ToolCallContext,
    ) -> ToolCallResult:
        """Invoke a tool (``_call_tool``), inside its execute_tool span (platform/self_telemetry.py): a result
        that isn't a success sets the span's error.type to its error code. Never raises."""
        with self_telemetry.tool_span(tool_name, agent_id) as span:
            result = await self._call_tool(agent_id, tool_name, params, context)
            if not result.success:
                span.failed(result.error.code.value if result.error is not None else "failed")
            return result

    async def _call_tool(
        self,
        agent_id: str,
        tool_name: str,
        params: dict[str, object],
        context: ToolCallContext,
    ) -> ToolCallResult:
        """Invoke a tool with validation, timeout, and structured errors.

        Steps:
        1. Look up tool — TOOL_NOT_FOUND if missing, or another tenant's (context.tenant_id)
        2. Validate params against input_schema — VALIDATION_ERROR if invalid
        3. Call handler with timeout — TIMEOUT if exceeded
        4. Validate output against output_schema — HANDLER_ERROR if invalid
        5. Return ToolCallResult with typed data

        Never raises exceptions — always returns ToolCallResult.
        """
        start = time.monotonic()

        # 1. Look up tool: an external server's only for a person over /mcp
        external = agent_id.startswith(EXTERNAL_AGENT_PREFIX)
        tool = None if external and context.caller_agent_id != MCP_CALLER else self.get_tool(agent_id, tool_name, context.tenant_id)
        if tool is None:
            return ToolCallResult(
                success=False,
                error=ToolError(code=ToolErrorCode.TOOL_NOT_FOUND,
                                message=f"Tool '{tool_name}' not found on agent '{agent_id}'"),
                agent_id=agent_id, tool_name=tool_name,
            )

        # 2. Validate input
        try:
            validated_input = tool.input_schema(**params)
        except Exception as e:
            return ToolCallResult(
                success=False,
                error=ToolError(code=ToolErrorCode.VALIDATION_ERROR,
                                message=f"Input validation failed: {_validation_sentence(e)}"),
                agent_id=agent_id, tool_name=tool_name,
                latency_ms=(time.monotonic() - start) * 1000,
            )

        # 3. Call handler with timeout
        try:
            if asyncio.iscoroutinefunction(tool.handler):
                result = await asyncio.wait_for(
                    tool.handler(validated_input, context),
                    timeout=tool.timeout_seconds,
                )
            else:
                result = tool.handler(validated_input, context)
        except asyncio.TimeoutError:
            return ToolCallResult(
                success=False,
                error=ToolError(code=ToolErrorCode.TIMEOUT,
                                message=f"Tool '{tool_name}' timed out after {tool.timeout_seconds}s",
                                retryable=True),
                agent_id=agent_id, tool_name=tool_name,
                latency_ms=(time.monotonic() - start) * 1000,
            )
        except ToolFailedError as e:
            return ToolCallResult(
                success=False,
                error=ToolError(code=ToolErrorCode.HANDLER_ERROR, message=str(e), retryable=False),
                agent_id=agent_id, tool_name=tool_name,
                latency_ms=(time.monotonic() - start) * 1000,
            )
        except Exception:
            # The text can hold a URL, a token or a value someone stored: it stays in the log.
            logger.exception("Tool '%s' on agent '%s' raised an error", tool_name, agent_id)
            return ToolCallResult(
                success=False,
                error=ToolError(code=ToolErrorCode.HANDLER_ERROR,
                                message=TOOL_FAILED_MESSAGE,
                                retryable=False),
                agent_id=agent_id, tool_name=tool_name,
                latency_ms=(time.monotonic() - start) * 1000,
            )

        # 4. Validate output (log warning but don't fail — handler result is still useful)
        if result is not None and not isinstance(result, tool.output_schema):
            logger.warning(
                "Tool '%s' returned %s, expected %s — passing through",
                tool_name, type(result).__name__, tool.output_schema.__name__,
            )

        latency = (time.monotonic() - start) * 1000
        return ToolCallResult(
            success=True,
            data=result,
            agent_id=agent_id,
            tool_name=tool_name,
            latency_ms=latency,
        )

    def find_tools(
        self,
        need: str,
        agent_id: str | None = None,
        min_score: float = 0.3,
        tenant_id: str | None = None,
    ) -> list[AgentTool]:
        """Find tools matching a need description via keyword overlap.

        Algorithm:
        1. Tokenize `need` into lowercase keywords (strip punctuation)
        2. For each tool, tokenize description + when_to_use + tags
        3. Score = count of matching keywords / total keywords in need
        4. Return tools with score >= min_score, sorted by score descending
        5. If agent_id specified, filter to that agent only

        Searches the built-in agents' tools plus tenant_id's own, if given.
        Returns empty list if no matches. Never raises.
        """
        need_keywords = self._tokenize(need)
        if not need_keywords:
            return []

        if agent_id is not None and agent_id.startswith(EXTERNAL_AGENT_PREFIX):
            return []  # what's found is an agent's to call: never an external tool
        candidates = self.get_tools(agent_id=agent_id, tenant_id=tenant_id)
        scored: list[tuple[float, AgentTool]] = []

        for tool in candidates:
            tool_text = f"{tool.description} {tool.when_to_use} {' '.join(tool.tags)}"
            tool_keywords = self._tokenize(tool_text)
            if not tool_keywords:
                continue

            matches = need_keywords & tool_keywords
            score = len(matches) / len(need_keywords)

            if score >= min_score:
                scored.append((score, tool))

        # Sort by score descending
        scored.sort(key=lambda x: x[0], reverse=True)
        return [tool for _, tool in scored]

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        """Tokenize text into lowercase keyword set, stripping punctuation.

        Filters out short tokens (< 2 chars) and common stop words.
        """
        import re as _re

        # Split on non-alphanumeric, lowercase
        tokens = _re.findall(r"[a-zA-Z0-9]+", text.lower())
        # Filter short tokens and stop words
        stop_words = {"a", "an", "the", "is", "are", "was", "were", "be",
                      "in", "on", "at", "to", "for", "of", "and", "or",
                      "it", "this", "that", "with", "from", "by", "as"}
        return {t for t in tokens if len(t) >= 2 and t not in stop_words}


# Singleton — shared across all agents
capability_registry = CapabilityRegistry()


def check_mcp_names(agents: list) -> None:
    """Raise ToolNameClashError when two of these agents' tools would have one MCP name, or one can't be an MCP
    name: startup calls it with every registered agent, so a server whose tools a client couldn't tell apart
    doesn't start. It registers into a registry of its own, so the real one is left as it was."""
    scratch = CapabilityRegistry()
    for agent in agents:
        scratch.register_tools(agent.id, agent.register_capabilities() or [])
