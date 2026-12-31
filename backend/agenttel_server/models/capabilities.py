"""Pydantic models for the agent capability system.

This module contains all shared types for tool definitions, tool calls,
errors, and synthesis. Models here are infrastructure — no business logic.

Dependency rules:
  - This module imports from stdlib + pydantic ONLY
  - Agent code imports FROM this module (never the reverse)
  - capabilities.py (registry) imports from this module
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from typing import Any, TypeVar

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

T = TypeVar("T")

# An external MCP server's tools are registered under "external:<server name>".
EXTERNAL_AGENT_PREFIX = "external:"
# A tool's name over MCP (tools/list, tools/call) is its agent's namespace, "_", then its own name:
#
#     ("slo-agent", "get_budget_status") ──────────▶ slo_get_budget_status
#     ("error-budget-agent", "get_budget_status") ─▶ error_budget_get_budget_status
#     ("external:GitHub", "search.issues") ────────▶ ext_github_search_issues
#
# The MCP spec (2025-11-25, server/tools, "Tool Names") allows 1 to 128 of A-Z a-z 0-9 _ - and . in a name; the
# Claude API's tool names (^[a-zA-Z0-9_-]{1,128}$) leave out the dot, so ours do too and a client can hand them
# to a model as they are. Within AgentTel a tool is still (agent_id, name): only the MCP endpoint uses these.
MCP_TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# An external server's namespace: "ext_" and its name. No built-in agent's namespace may be this or start with it.
EXTERNAL_MCP_NAMESPACE = "ext"
_AGENT_SUFFIX = "-agent"
_ONE_WORD = re.compile(r"[^a-z0-9]+")
_NOT_IN_A_NAME = re.compile(r"[^A-Za-z0-9_-]")
# The caller of a tool a person called over POST /mcp (mcp/server.py): the one caller of an external tool.
MCP_CALLER = "mcp"

# What a caller is told when a tool's handler raises.
TOOL_FAILED_MESSAGE = "The tool failed"
# And when an action behind a tool, or an approved one, raises. Its text stays in the log.
ACTION_FAILED_MESSAGE = "The action failed"


def _snake(text: str) -> str:
    """Lower case, every run of anything else one underscore; a short digest of the text when nothing is left."""
    word = _ONE_WORD.sub("_", text.lower()).strip("_")
    return word or hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def mcp_namespace(agent_id: str) -> str:
    """An agent's prefix on its tools' MCP names: its id without "-agent", in snake case (``error-budget-agent``
    is ``error_budget``), and an external server's "ext_" and its name."""
    if agent_id.startswith(EXTERNAL_AGENT_PREFIX):
        return f"{EXTERNAL_MCP_NAMESPACE}_{_snake(agent_id[len(EXTERNAL_AGENT_PREFIX):])}"
    base = agent_id[: -len(_AGENT_SUFFIX)] if agent_id.endswith(_AGENT_SUFFIX) else agent_id
    return _snake(base)


def mcp_tool_name(agent_id: str, tool_name: str) -> str:
    """The name a tool has over MCP. A character the name can't hold becomes "_", so two tools can come out the
    same: the registry refuses the second (``CapabilityRegistry.mcp_name_conflicts``)."""
    return f"{mcp_namespace(agent_id)}_{_NOT_IN_A_NAME.sub('_', tool_name)}"


class ToolFailedError(Exception):
    """A handler's failure in a sentence written for the caller: ``call_tool`` passes it on.

    Any other exception's text can hold a URL, a token or a stored value, so it stays in the log.
    """


class ToolErrorCode(str, Enum):
    """Structured error codes for tool failures."""
    VALIDATION_ERROR = "VALIDATION_ERROR"
    NOT_FOUND = "NOT_FOUND"
    AGENT_UNAVAILABLE = "AGENT_UNAVAILABLE"
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    HANDLER_ERROR = "HANDLER_ERROR"
    TIMEOUT = "TIMEOUT"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"


class ToolSideEffect(str, Enum):
    """How a tool changes state, as the tool declares it.

    Values:
      - READ: changes nothing.
      - WRITE: a change that can be undone (create_slo, lift_deploy_freeze).
      - DESTRUCTIVE: a change that is hard or costly to undo (a rollback,
        deleting an SLO definition).
    """
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


class ToolIntent(str, Enum):
    """Kinds of request the built-in agents' tools declare they serve.

    A tool lists its kinds in ``applicable_intents``, which holds plain strings:
    a plugin's tools may declare kinds of their own.
    """
    INVESTIGATE = "investigate"
    STATUS = "status"
    DEPLOY_CHECK = "deploy_check"
    REMEDIATE = "remediate"
    BRIEFING = "briefing"


class ToolError(BaseModel):
    """Structured error for tool call failures."""
    code: ToolErrorCode
    message: str
    retryable: bool = False
    details: dict[str, object] = Field(default_factory=dict)


class SynthesisContribution(BaseModel):
    """Universal format for cross-agent synthesis.

    Every tool output model implements to_synthesis() returning this.
    A caller that queries several agents can combine these into one
    analysis. No adapter needed — self-describing outputs.
    """
    evidence: list[str] = Field(default_factory=list,
        description="Human-readable evidence points")
    summary: str = Field(default="",
        description="One-line summary of this agent's finding")
    root_cause: str | None = Field(default=None,
        description="Root cause if identified")
    causal_chain: list[str] = Field(default_factory=list,
        description="Ordered causal links")
    confidence: float = Field(default=0.5, ge=0.0, le=1.0,
        description="Agent confidence in this data (0.0-1.0)")
    severity: str = Field(default="info",
        description="critical, high, medium, low, info")
    service: str = Field(default="",
        description="Service this finding is about")
    raw_data: dict[str, object] = Field(default_factory=dict,
        description="The tool's original output")
    # Machine-readable signals, for whatever reads this synthesis
    agent_id: str = Field(default="",
        description="Agent that produced this synthesis (e.g. 'slo-agent')")
    signals: list = Field(default_factory=list,
        description="list[Signal] -- Structured metric signals")


class AgentTool(BaseModel):
    """Definition of a single tool exposed by an agent.

    Returned by BaseAgent.register_capabilities(). Stored in CapabilityRegistry.
    Serializable to JSON for API and future MCP export.
    """
    name: str = Field(..., min_length=1, max_length=100,
                      description="Tool name, unique within an agent. snake_case.")
    description: str = Field(..., min_length=10, max_length=500,
                             description="What this tool does.")
    input_schema: type[BaseModel] = Field(...,
                                          description="Pydantic model for input validation.")
    output_schema: type[BaseModel] = Field(...,
                                           description="Pydantic model for output validation.")
    handler: Callable = Field(..., exclude=True,
                              description="Async callable that executes the tool.")
    when_to_use: str = Field(default="",
                             description="Natural language guidance for tool selection.")
    examples: list[dict[str, object]] = Field(default_factory=list)
    version: str = Field(default="1.0.0")
    timeout_seconds: float = Field(default=10.0, ge=0.1, le=300.0)
    tags: list[str] = Field(default_factory=list,
                            description="Categorization tags for filtering.")

    # --- What the tool declares about itself ---------------------------
    # Plain metadata for whoever picks or calls tools. The registry stores it
    # and doesn't act on it. (SAFE_ACTIONS in platform/policy.py is a separate
    # thing: which action types are approved without asking.)
    side_effects: ToolSideEffect = Field(
        default=ToolSideEffect.READ,
        description="How this tool changes state: READ, WRITE or DESTRUCTIVE.",
    )
    applicable_intents: set[str] = Field(
        default_factory=lambda: {ToolIntent.INVESTIGATE.value, ToolIntent.STATUS.value},
        description=(
            "The kinds of request this tool serves: ToolIntent values, or a "
            "plugin's own kinds."
        ),
    )
    domain_tags: list[str] = Field(
        default_factory=list,
        description="Subject labels for the tool (e.g. 'slo', 'latency', 'deploy').",
    )
    hypothetical_questions: list[str] = Field(
        default_factory=list,
        description=(
            "Requests in a person's words that this tool serves, e.g. "
            "'create slo on {service}', where {service} stands for a service name."
        ),
    )
    requires_approval_by_default: bool = Field(
        default=False,
        description=(
            "Whether the tool's action normally asks a person first. Declared "
            "only: the PolicyEngine decides."
        ),
    )

    # --- How a call to the tool is filled in and described --------------
    param_defaults: dict[str, object] = Field(
        default_factory=dict,
        description=(
            "Values for optional inputs a caller may leave out. A string value "
            "may name other inputs in braces, e.g. '{service}-availability'."
        ),
    )
    preview_template: str = Field(
        default="",
        description=(
            "A one-call description, filled from the call's inputs with "
            "str.format_map, e.g. 'Create {slo_type} SLO on **{service}**'. "
            "Markdown."
        ),
    )

    model_config = {"arbitrary_types_allowed": True}

    # --- Convenience accessors ---------------------------------------------

    def is_read_only(self) -> bool:
        """Does this tool have zero side effects?"""
        return self.side_effects == ToolSideEffect.READ

    def to_schema_dict(self) -> dict[str, object]:
        """Export to MCP-compatible schema format."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema.model_json_schema(),
            "outputSchema": self.output_schema.model_json_schema(),
            "when_to_use": self.when_to_use,
            "version": self.version,
        }

    def mcp_annotations(self, agent_id: str) -> dict[str, bool]:
        """MCP's tool annotations, from what we know of the tool (spec 2025-11-25, schema, ToolAnnotations).

        A built-in agent's tool says both hints from ``side_effects``: READ is read-only and not destructive, WRITE
        neither, DESTRUCTIVE destructive. Both are always set, since a hint left out means "may modify, may be
        destructive". Nothing is said of idempotentHint or openWorldHint: no tool declares them.

        An external server's tool says only that it reaches outside (openWorldHint). Its read-only and destructive
        hints are that server's word, which AgentTel itself doesn't act on until an admin trusts it, so they aren't
        passed on as ours: left out, a client takes the tool as one that may change and destroy.
        """
        if agent_id.startswith(EXTERNAL_AGENT_PREFIX):
            return {"openWorldHint": True}
        return {
            "readOnlyHint": self.side_effects == ToolSideEffect.READ,
            "destructiveHint": self.side_effects == ToolSideEffect.DESTRUCTIVE,
        }

    def to_mcp_schema(self, agent_id: str | None = None) -> dict[str, object]:
        """Export to MCP-compliant tool descriptor.

        With the agent's id, this is the entry tools/list sends: its namespaced name (``mcp_tool_name``) and its
        annotations (``mcp_annotations``). Without, the name is the tool's own and there are no annotations.

        Format follows MCP protocol spec and AgentTel SDK ToolDescriptor.to_dict():
        {
            "name": "slo_tool_name",
            "description": "What this tool does",
            "inputSchema": {
                "type": "object",
                "properties": { ... },
                "required": [ ... ]
            },
            "version": "1.0.0",
            "annotations": {"readOnlyHint": true, "destructiveHint": false}
        }

        Differences from to_schema_dict():
        - inputSchema includes full JSON Schema (type, properties, required)
        - No outputSchema (MCP protocol does not expose output schemas)
        - version field for schema versioning
        """
        input_json_schema = self.input_schema.model_json_schema()

        schema: dict[str, object] = {
            "name": self.name if agent_id is None else mcp_tool_name(agent_id, self.name),
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": input_json_schema.get("properties", {}),
                "required": input_json_schema.get("required", []),
            },
            "version": self.version,
        }
        if agent_id is not None:
            schema["annotations"] = self.mcp_annotations(agent_id)
        return schema


class ToolCallResult(BaseModel):
    """Result of a tool invocation — success with typed data OR failure with typed error."""
    success: bool
    data: Any | None = None
    error: ToolError | None = None
    latency_ms: float = 0.0
    agent_id: str = ""
    tool_name: str = ""
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    model_config = {"arbitrary_types_allowed": True}


class ToolCallContext(BaseModel):
    """Context passed to every tool handler.

    Carries tenant_id for multi-tenant isolation and caller info for audit.
    ``person`` is the username when a signed-in person called the tool: what they
    do is recorded as theirs.
    """
    tenant_id: str
    caller_agent_id: str = "api"
    person: str = ""
    correlation_id: str = ""


class AgentCapabilities(BaseModel):
    """Summary of all tools registered by a single agent. API response shape."""
    agent_id: str
    agent_name: str
    agent_status: str
    tools: list[dict[str, object]]
    tool_count: int
    registered_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MeasuredOver(BaseModel):
    """A tool's output, or an entry in one, that gives a budget left: ``measured_over`` is the span that budget
    covers when that's less than its SLO's window ("1.1 of 30 days"). Its sentences say it after the figure, and
    its data has the field only then: over the whole window it's left out."""

    measured_over: str | None = None

    @model_serializer(mode="wrap")
    def _left_out_over_the_whole_window(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if data.get("measured_over") is None:
            data.pop("measured_over", None)
        return data
