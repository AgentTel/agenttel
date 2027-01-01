"""AgentTel's own traces: each agent cycle, its phases, its LLM calls and its tool calls, as OpenTelemetry spans.

    SELF_TELEMETRY_OTLP_ENDPOINT unset (the default) ──▶ nothing: every span below is one shared no-op object, and
                                                         no OpenTelemetry object is made
    set (an OTLP/HTTP traces URL) ──▶ spans go there in batches, from this process's own tracer provider (never the
                                      global one, so no library's own instrumentation starts sending)

The shapes follow the OpenTelemetry GenAI semantic conventions (github.com/open-telemetry/semantic-conventions-genai,
read 26 Dec 2026; all "Development"):

    invoke_workflow <agent> ... INTERNAL, one per cycle: code drives the control flow, not a model
      │                         gen_ai.operation.name=invoke_workflow, gen_ai.agent.name, gen_ai.agent.invocation.root,
      │                         agenttel.cycle.id (the id on the cycle's audit, approval and llm_usage rows),
      │                         agenttel.cycle.outcome, agenttel.tenant.id
      ├─ observe | reason | decide | act | learn ... INTERNAL, agenttel.agent.phase
      │    ├─ chat <model> ... CLIENT, one per LLM call with its retries: gen_ai.operation.name=chat,
      │    │                   gen_ai.provider.name, gen_ai.request.model, gen_ai.response.model, gen_ai.usage.*_tokens
      │    └─ execute_tool <tool> ... INTERNAL: gen_ai.tool.name, gen_ai.tool.type=function, gen_ai.agent.name
      └─ (a failure anywhere) ... error.type (the exception's class), status ERROR with no description

No prompt, reply, tool argument or tool result is put on a span, nor any exception's text: a provider's error can
echo its key. ``gen_ai.conversation.id`` is never set: a cycle is no conversation. The cycle's metrics are
Prometheus's (platform/prometheus.py), not OpenTelemetry's.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# OpenTelemetry's well-known gen_ai.provider.name for each provider module (platform/llm/).
PROVIDER_NAMES = {"anthropic": "anthropic", "openai": "openai", "gemini": "gcp.gemini"}

_tracer: Any = None
_provider: Any = None


def enabled() -> bool:
    return _tracer is not None


def error_type(exc: BaseException) -> str:
    """error.type for an exception: its class, module-qualified unless built in. Never its text."""
    cls = type(exc)
    return cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"


class _NoSpan:
    """What every span is with no exporter: one object, doing nothing."""

    __slots__ = ()

    def __enter__(self) -> _NoSpan:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def set(self, key: str, value: object) -> None:
        pass

    def failed(self, exc: BaseException | str) -> None:
        pass


NO_SPAN = _NoSpan()


class _Span:
    """A live span, current for the code inside it. A failure is its error.type; an exception leaving it is one."""

    __slots__ = ("_attributes", "_failed", "_kind", "_name", "_span", "_token")

    def __init__(self, name: str, kind: Any, attributes: dict[str, Any]) -> None:
        self._name, self._kind, self._attributes = name, kind, attributes
        self._failed = False

    def __enter__(self) -> _Span:
        from opentelemetry import context, trace

        self._span = _tracer.start_span(self._name, kind=self._kind, attributes=self._attributes)
        self._token = context.attach(trace.set_span_in_context(self._span))
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
        from opentelemetry import context

        if exc is not None and not self._failed:
            self.failed(exc)
        context.detach(self._token)
        self._span.end()
        return False

    def set(self, key: str, value: object) -> None:
        if value is not None:
            self._span.set_attribute(key, value)

    def failed(self, exc: BaseException | str) -> None:
        from opentelemetry.trace import Status, StatusCode

        self._failed = True
        self._span.set_attribute("error.type", exc if isinstance(exc, str) else error_type(exc))
        self._span.set_status(Status(StatusCode.ERROR))


def _span(name: str, kind_name: str, attributes: dict[str, Any]) -> _Span | _NoSpan:
    if _tracer is None:
        return NO_SPAN
    from opentelemetry.trace import SpanKind

    return _Span(name, getattr(SpanKind, kind_name), {k: v for k, v in attributes.items() if v is not None})


# The attributes AgentTel writes on its own spans, beside the GenAI ones. They're this server's, not the SDK
# registry's (models/attribute_registry.py): no ingested span carries them and nothing reads them back
# (tests/test_attribute_registry_guard.py keeps them here and out of the registry's names).
CYCLE_ID = "agenttel.cycle.id"
CYCLE_REACTIVE = "agenttel.cycle.reactive"
CYCLE_OUTCOME = "agenttel.cycle.outcome"
CYCLE_REUSED_ANALYSIS = "agenttel.cycle.reused_analysis"
TENANT_ID = "agenttel.tenant.id"
AGENT_PHASE = "agenttel.agent.phase"
ACTIONS_DECIDED = "agenttel.actions.decided"
OWN_SPAN_ATTRIBUTES = frozenset({
    CYCLE_ID, CYCLE_REACTIVE, CYCLE_OUTCOME, CYCLE_REUSED_ANALYSIS, TENANT_ID, AGENT_PHASE, ACTIONS_DECIDED,
})


def workflow_span(
    agent_id: str, *, cycle_id: str, tenant_id: str, description: str | None = None, reactive: bool = False,
) -> _Span | _NoSpan:
    """One agent cycle: the root of its trace unless something else's span is current."""
    if _tracer is None:
        return NO_SPAN
    from opentelemetry import trace

    root = not trace.get_current_span().get_span_context().is_valid
    return _span(f"invoke_workflow {agent_id}", "INTERNAL", {
        "gen_ai.operation.name": "invoke_workflow",
        "gen_ai.agent.name": agent_id,
        "gen_ai.agent.description": description,
        "gen_ai.agent.invocation.root": True if root else None,  # set only when outermost, never False
        CYCLE_ID: cycle_id,
        CYCLE_REACTIVE: reactive,
        TENANT_ID: tenant_id,
    })


def phase_span(phase: str, agent_id: str) -> _Span | _NoSpan:
    """One phase of a cycle: observe, reason, decide, act or learn."""
    if _tracer is None:
        return NO_SPAN
    return _span(phase, "INTERNAL", {AGENT_PHASE: phase, "gen_ai.agent.name": agent_id})


def inference_span(provider: str, model: str | None) -> _Span | _NoSpan:
    """One LLM call, its retries and its fallback provider included. ``provider``: a platform/llm module's name."""
    if _tracer is None:
        return NO_SPAN
    return _span(f"chat {model}" if model else "chat", "CLIENT", {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": PROVIDER_NAMES.get(provider, provider),
        "gen_ai.request.model": model or None,
    })


def answered(span: _Span | _NoSpan, provider: str, model: str | None, usage: dict[str, int]) -> None:
    """What an LLM call's span says of its answer: who gave it, and its tokens."""
    span.set("gen_ai.provider.name", PROVIDER_NAMES.get(provider, provider))
    span.set("gen_ai.response.model", model or None)
    span.set("gen_ai.usage.input_tokens", usage.get("input_tokens"))
    span.set("gen_ai.usage.output_tokens", usage.get("output_tokens"))
    span.set("gen_ai.usage.cache_read.input_tokens", usage.get("cache_read_input_tokens") or None)
    span.set("gen_ai.usage.cache_write.input_tokens", usage.get("cache_creation_input_tokens") or None)


def tool_span(tool_name: str, agent_id: str) -> _Span | _NoSpan:
    """One tool call through the capability registry. ``agent_id``: the agent whose tool it is."""
    if _tracer is None:
        return NO_SPAN
    return _span(f"execute_tool {tool_name}", "INTERNAL", {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool_name,
        "gen_ai.tool.type": "function",
        "gen_ai.agent.name": agent_id,
    })


def configure(endpoint: str | None = None, *, exporter: Any = None) -> bool:
    """Send spans to ``endpoint`` (SELF_TELEMETRY_OTLP_ENDPOINT by default), or to ``exporter`` (tests). False, and
    nothing set up, with neither; also when the OpenTelemetry SDK isn't installed, which is logged."""
    global _tracer, _provider
    if exporter is None:
        if endpoint is None:
            from agenttel_server.config import settings

            endpoint = settings.self_telemetry_otlp_endpoint
        if not endpoint:
            return False
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    except ImportError:
        logger.warning("SELF_TELEMETRY_OTLP_ENDPOINT is set but the OpenTelemetry SDK isn't installed: no spans")
        return False

    from agenttel_server import __version__

    provider = TracerProvider(resource=Resource.create({"service.name": "agenttel", "service.version": __version__}))
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        logger.info("Self-telemetry: agent cycle spans go to %s", endpoint)
    _provider, _tracer = provider, provider.get_tracer("agenttel_server.agents", __version__)
    return True


def shutdown() -> None:
    """Send what's buffered and stop: no span after it."""
    global _tracer, _provider
    provider, _provider, _tracer = _provider, None, None
    if provider is not None:
        try:
            provider.shutdown()
        except Exception:
            logger.warning("Self-telemetry: couldn't flush the last spans", exc_info=True)
