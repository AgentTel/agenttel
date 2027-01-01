"""AgentTel's own telemetry (platform/self_telemetry.py, platform/agent_cycle.py): one invoke_workflow span per agent
cycle with its phases, LLM and tool calls as children; error.type on failure; a typed outcome per cycle on Prometheus;
no prompt or reply in any span; and nothing at all made with no exporter."""

from __future__ import annotations

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import BaseModel

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.llm_helpers import parse_and_validate
from agenttel_server.models.agent import AgentAction, AgentStatus, CycleOutcome
from agenttel_server.platform import prometheus, self_telemetry
from agenttel_server.platform.agent_cycle import (
    current_cycle_id,
    cycle_scope,
    note_budget_exhausted,
    note_llm_fallback,
    note_refused,
    rows_of_cycle,
)
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider

pytestmark = pytest.mark.asyncio

SECRET_PROMPT = "the prompt says sk-not-a-real-key-0000 and the service is checkout"
SECRET_REPLY = '{"words": "the reply says payments are down"}'


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()
    assert self_telemetry.configure(exporter=exporter)
    yield exporter
    self_telemetry.shutdown()


class _Reply(BaseModel):
    words: str


class _Model(LLMProvider):
    """A provider class named like the Anthropic one, answering from a script."""

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.model = "claude-test"
        self.prompts: list[str] = []

    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False):
        self.prompts.append(user_message)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return LLMResponse(content=str(reply), model="claude-test-2026", usage={"input_tokens": 11, "output_tokens": 7})

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        return await self.complete(system_prompt, question, max_tokens)


_Model.__name__ = "AnthropicTestProvider"


def _resilient(replies: list[object]) -> ResilientLLMProvider:
    return ResilientLLMProvider(
        _Model(replies), None,
        ResilienceConfig(max_retries=1, base_delay=0, max_delay=0, timeout_seconds=5,
                         circuit_breaker_threshold=100, circuit_breaker_reset_seconds=1),
        generation=-1,  # a stale provider: its failure doesn't trip the killswitch for other tests
    )


class _Agent(BaseAgent):
    """An agent whose cycle is scripted: what it observes, whether it asks the model, and what goes wrong."""

    def __init__(self, *, observations=None, fail_in: str | None = None, llm: ResilientLLMProvider | None = None,
                 refuse: bool = False, budget: bool = False) -> None:
        super().__init__("telemetry-test-agent", "Telemetry test agent", "An agent for self-telemetry tests")
        self.status = AgentStatus.RUNNING
        self._observations = {"x": 1} if observations is None else observations
        self._fail_in = fail_in
        self._llm = llm
        self._refuse = refuse
        self._budget = budget
        self.reply: _Reply | None = None
        self.cycle_ids: list[str | None] = []

    async def observe(self):
        self.cycle_ids.append(current_cycle_id())
        if self._fail_in == "observe":
            raise ValueError("observe broke")
        return self._observations

    async def reason(self, observations):
        if self._budget:
            note_budget_exhausted()
        if self._llm is not None:
            try:
                response = await self._llm.complete("system", SECRET_PROMPT)
                self.reply = parse_and_validate(response.content, _Reply)
            except Exception:
                self.reply = None
        if self._fail_in == "reason":
            raise KeyError("reason broke")
        return {"seen": True}

    async def decide(self, analysis):
        return [AgentAction(id="a1", agent_id=self.id, action_type="telemetry_test", description="test",
                            tenant_id=get_tenant_id())]

    async def act(self, action):
        if self._refuse:
            note_refused()
            action.status = "denied"
            return action
        action.status = "executed"
        return action

    async def learn(self, actions):
        if self._fail_in == "learn":
            raise RuntimeError("learn broke")


def _count(agent_id: str, outcome: CycleOutcome) -> float:
    return prometheus.AGENT_CYCLES.labels(agent_id, outcome.value)._value.get()


def _by_name(exporter: InMemorySpanExporter) -> dict[str, list]:
    out: dict[str, list] = {}
    for span in exporter.get_finished_spans():
        out.setdefault(span.name, []).append(span)
    return out


# --- no exporter: nothing made ------------------------------------------------------------------------------------


async def test_with_no_exporter_every_span_is_the_one_no_op(monkeypatch):
    import opentelemetry.trace as otel_trace

    def no_otel(*args, **kwargs):
        raise AssertionError("an OpenTelemetry object was made with no exporter")

    monkeypatch.setattr(otel_trace, "get_current_span", no_otel)
    monkeypatch.setattr(otel_trace, "set_span_in_context", no_otel)
    assert not self_telemetry.enabled()
    assert self_telemetry.workflow_span("a", cycle_id="c", tenant_id="t") is self_telemetry.NO_SPAN
    assert self_telemetry.phase_span("observe", "a") is self_telemetry.NO_SPAN
    assert self_telemetry.inference_span("anthropic", "m") is self_telemetry.NO_SPAN
    assert self_telemetry.tool_span("t", "a") is self_telemetry.NO_SPAN
    agent = _Agent()
    assert [a.status for a in await agent.run_cycle()] == ["executed"]  # and the cycle runs as ever


async def test_an_unset_endpoint_sets_up_nothing():
    assert self_telemetry.configure("") is False
    assert not self_telemetry.enabled()


# --- the spans -----------------------------------------------------------------------------------------------------


async def test_a_cycle_is_one_workflow_span_with_its_phases_under_it(spans):
    agent = _Agent()
    await agent.run_cycle()
    by_name = _by_name(spans)
    [workflow] = by_name["invoke_workflow telemetry-test-agent"]
    assert workflow.kind is SpanKind.INTERNAL
    attrs = dict(workflow.attributes)
    assert attrs["gen_ai.operation.name"] == "invoke_workflow"
    assert attrs["gen_ai.agent.name"] == "telemetry-test-agent"
    assert attrs["gen_ai.agent.invocation.root"] is True
    assert attrs["agenttel.cycle.id"] == agent.cycle_ids[0]
    assert attrs["agenttel.cycle.outcome"] == "ok"
    assert attrs["agenttel.tenant.id"] == get_tenant_id()
    assert "gen_ai.conversation.id" not in attrs
    for phase in ("observe", "reason", "decide", "act", "learn"):
        [span] = by_name[phase]
        assert span.parent.span_id == workflow.context.span_id
        assert span.attributes["agenttel.agent.phase"] == phase
    assert workflow.status.status_code is not StatusCode.ERROR


@pytest.mark.parametrize(("fail_in", "error_type"), [
    ("observe", "ValueError"), ("reason", "KeyError"), ("learn", "RuntimeError"),
])
async def test_a_failed_cycle_says_its_error_type_and_never_its_text(spans, fail_in, error_type):
    agent = _Agent(fail_in=fail_in)
    assert await agent.run_cycle() == []
    by_name = _by_name(spans)
    [workflow] = by_name["invoke_workflow telemetry-test-agent"]
    assert workflow.attributes["error.type"] == error_type
    assert workflow.attributes["agenttel.cycle.outcome"] == "error"
    assert workflow.status.status_code is StatusCode.ERROR
    assert not workflow.status.description
    [phase] = by_name[fail_in]
    assert phase.attributes["error.type"] == error_type
    assert all(event.name != "exception" for span in spans.get_finished_spans() for event in span.events)
    assert "broke" not in repr([dict(s.attributes) for s in spans.get_finished_spans()])


async def test_an_llm_call_is_a_client_span_with_its_tokens_and_no_prompt_or_reply(spans):
    llm = _resilient([SECRET_REPLY])
    agent = _Agent(llm=llm)
    await agent.run_cycle()
    [chat] = _by_name(spans)["chat claude-test"]
    assert chat.kind is SpanKind.CLIENT
    [reason] = _by_name(spans)["reason"]
    assert chat.parent.span_id == reason.context.span_id
    assert dict(chat.attributes) == {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "anthropic",
        "gen_ai.request.model": "claude-test",
        "gen_ai.response.model": "claude-test-2026",
        "gen_ai.usage.input_tokens": 11,
        "gen_ai.usage.output_tokens": 7,
    }
    everything = repr([(s.name, dict(s.attributes), s.events) for s in spans.get_finished_spans()])
    assert "checkout" not in everything and "payments" not in everything and "sk-" not in everything


async def test_a_failed_llm_call_says_why_and_counts_as_a_fallback(spans):
    llm = _resilient([TimeoutError("took too long with sk-not-a-real-key-0000")])
    agent = _Agent(llm=llm)
    before = _count(agent.id, CycleOutcome.LLM_FALLBACK)
    await agent.run_cycle()
    [chat] = _by_name(spans)["chat claude-test"]
    assert chat.attributes["error.type"] == "timeout"
    assert chat.status.status_code is StatusCode.ERROR
    [workflow] = _by_name(spans)["invoke_workflow telemetry-test-agent"]
    assert workflow.attributes["agenttel.cycle.outcome"] == "llm_fallback"
    assert _count(agent.id, CycleOutcome.LLM_FALLBACK) == before + 1


class _Echo(BaseModel):
    words: str


async def _echo(params: _Echo, context) -> _Echo:
    return _Echo(words=params.words)


async def test_a_tool_call_is_an_execute_tool_span_and_a_failed_one_says_its_code(spans):
    from agenttel_server.agents.capabilities import capability_registry
    from agenttel_server.models.capabilities import AgentTool, ToolCallContext

    tool = AgentTool(name="echo_words", description="Echoes the words it is given.", input_schema=_Echo,
                     output_schema=_Echo, handler=_echo)
    capability_registry.register_tools("telemetry-tool-agent", [tool])
    context = ToolCallContext(tenant_id=get_tenant_id())
    try:
        assert (await capability_registry.call_tool("telemetry-tool-agent", "echo_words", {"words": SECRET_PROMPT},
                                                    context)).success
        assert not (await capability_registry.call_tool("telemetry-tool-agent", "echo_words", {}, context)).success
    finally:
        capability_registry.unregister_tools("telemetry-tool-agent")
    worked, failed = spans.get_finished_spans()
    for span in (worked, failed):
        assert span.name == "execute_tool echo_words" and span.kind is SpanKind.INTERNAL
    assert dict(worked.attributes) == {
        "gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": "echo_words",
        "gen_ai.tool.type": "function", "gen_ai.agent.name": "telemetry-tool-agent",
    }
    assert worked.status.status_code is not StatusCode.ERROR
    assert (failed.attributes["error.type"], failed.status.status_code) == ("VALIDATION_ERROR", StatusCode.ERROR)
    assert "sk-not-a-real-key" not in repr([dict(s.attributes) for s in (worked, failed)])  # no arguments in spans


# --- outcomes ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("make", "outcome"), [
    (lambda: _Agent(), CycleOutcome.OK),
    (lambda: _Agent(observations={}), CycleOutcome.OK),
    (lambda: _Agent(fail_in="observe"), CycleOutcome.ERROR),
    (lambda: _Agent(llm=_resilient(["not json"])), CycleOutcome.LLM_FALLBACK),
    (lambda: _Agent(budget=True), CycleOutcome.BUDGET_EXHAUSTED),
    (lambda: _Agent(refuse=True), CycleOutcome.REFUSED),
    (lambda: _Agent(refuse=True, budget=True, llm=_resilient(["not json"])), CycleOutcome.REFUSED),
])
async def test_each_cycle_has_one_typed_outcome_on_prometheus(make, outcome):
    agent = make()
    before = {o: _count(agent.id, o) for o in CycleOutcome}
    await agent.run_cycle()
    after = {o: _count(agent.id, o) for o in CycleOutcome}
    assert {o: after[o] - before[o] for o in CycleOutcome if after[o] != before[o]} == {outcome: 1}


async def test_fallbacks_are_counted_by_reason():
    agent_id = "telemetry-test-agent"

    def count(reason: str) -> float:
        return prometheus.AGENT_LLM_FALLBACKS.labels(agent_id, reason)._value.get()

    before = {r: count(r) for r in ("error", "invalid_reply", "budget")}
    with cycle_scope(agent_id, "t") as cycle:
        note_llm_fallback("error")
        note_llm_fallback("invalid_reply")
        note_budget_exhausted()
        note_budget_exhausted()  # once a cycle
    assert {r: count(r) - before[r] for r in before} == {"error": 1, "invalid_reply": 1, "budget": 1}
    assert cycle.outcome() is CycleOutcome.BUDGET_EXHAUSTED
    note_llm_fallback("error")  # outside a cycle: nothing counted
    assert count("error") - before["error"] == 1


async def test_a_paused_tenant_has_no_cycle():
    agent = _Agent(fail_in="observe")
    for _ in range(agent.breaker.threshold):
        await agent.run_cycle()
    before = {o: _count(agent.id, o) for o in CycleOutcome}
    await agent.run_cycle()  # paused: nothing ran
    assert {o: _count(agent.id, o) for o in CycleOutcome} == before


# --- cycle ids -----------------------------------------------------------------------------------------------------


async def test_each_cycle_has_its_own_id_and_its_actions_carry_it():
    agent = _Agent()
    first = await agent.run_cycle()
    second = await agent.run_cycle()
    assert agent.cycle_ids[0] and agent.cycle_ids[1] and agent.cycle_ids[0] != agent.cycle_ids[1]
    assert first[0].cycle_id == agent.cycle_ids[0]
    assert second[0].cycle_id == agent.cycle_ids[1]
    assert current_cycle_id() is None


async def test_rows_of_a_cycle_carry_its_id_and_count_nothing():
    with rows_of_cycle("01ASKINGCYCLE"):
        assert current_cycle_id() == "01ASKINGCYCLE"
        note_refused()  # nothing to count against
    with rows_of_cycle(None):
        assert current_cycle_id() is None


async def test_a_reactive_cycle_is_its_own_cycle(spans):
    agent = _Agent()
    agent.config = agent.config.model_copy(update={"enabled": True})
    await agent.run_reactive_cycle()
    [workflow] = _by_name(spans)["invoke_workflow telemetry-test-agent"]
    assert workflow.attributes["agenttel.cycle.reactive"] is True
    assert workflow.attributes["agenttel.cycle.id"] == agent.cycle_ids[0]


# --- our spans stay ours ---------------------------------------------------------------------------------------


async def test_our_spans_never_reach_a_tenants_telemetry(spans, memory_telemetry_store):
    """A cycle's spans go to the self-telemetry exporter only: none lands in the telemetry store, under any tenant,
    and the global tracer provider (which an app's own instrumentation reads) isn't ours."""
    from opentelemetry import trace

    await _Agent().run_cycle()
    exported = spans.get_finished_spans()
    assert exported
    assert memory_telemetry_store._spans == {}
    for span in exported:
        trace_id = format(span.context.trace_id, "032x")
        assert await memory_telemetry_store.get_trace(get_tenant_id(), trace_id) == []
    assert trace.get_tracer_provider() is not self_telemetry._provider


def test_self_telemetry_imports_nothing_that_could_write_tenant_data():
    """The module imports OpenTelemetry's SDK and its own config only: not the telemetry store, the ingest path or
    storage, so its spans have no way into them."""
    import ast
    from pathlib import Path

    source = Path(self_telemetry.__file__).read_text()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    ours = {m for m in imported if m.startswith("agenttel_server")}
    assert not {m for m in ours if any(part in m for part in ("telemetry_store", "ingest", "storage", "api", "otlp"))}
    assert ours <= {"agenttel_server", "agenttel_server.config"}, ours
