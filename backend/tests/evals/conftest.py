"""Eval-specific fixtures — scenario loading and storage seeding.

These fixtures extend the base test infrastructure (testcontainers, storage
truncation) with helpers for loading YAML scenario definitions and seeding
storage with their data.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, Status, StatusCode
from ulid import ULID

from agenttel_server.agents import llm_helpers
from agenttel_server.agents.error_budget import agent as error_budget_agent
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.sketches import sketch_store
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.evals.trial_hooks import (  # noqa: F401  imported to register them for tests/evals/
    eval_model_calls,
    eval_spend,
    eval_trial,
    eval_verdicts,
    pytest_generate_tests,
    pytest_runtest_makereport,
    pytest_sessionfinish,
    pytest_terminal_summary,
)
from tests.sli_traffic import write_traffic

SCENARIOS_DIR = Path(__file__).parent / "scenarios"


class _Unparsed(logging.Handler):
    """The failures ``parse_and_validate`` logs: one per answer that didn't parse or validate."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.failures: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.failures.append(record.getMessage().splitlines()[0][:300])


class LlmWatch:
    """What the eval guard watches during a case: the killswitch, failed LLM calls, and answers that
    didn't parse. Agents fall back to their heuristics on each, so the case would pass on the
    heuristics' result and measure the rules, not the model."""

    def __enter__(self) -> LlmWatch:
        from agenttel_server.platform.llm.base import get_provider
        from agenttel_server.platform.llm.killswitch import get_killswitch

        self._killswitch = get_killswitch()
        self._killswitch.reset()
        self._provider = get_provider()
        self._failed_before = self._failed_calls()
        self._calls_before = self._count("total_calls")
        self._unparsed = _Unparsed()
        self._log = logging.getLogger(llm_helpers.__name__)
        self._level = self._log.level
        if not self._log.isEnabledFor(logging.WARNING):
            self._log.setLevel(logging.WARNING)
        self._log.addHandler(self._unparsed)
        self.agent_checked = False
        return self

    def __exit__(self, *exc: object) -> None:
        self._log.removeHandler(self._unparsed)
        self._log.setLevel(self._level)

    def _count(self, metric: str) -> int:
        return getattr(getattr(self._provider, "metrics", None), metric, 0)

    def _failed_calls(self) -> int:
        return self._count("failed_calls")

    @property
    def calls(self) -> int:
        """The model calls made so far during the case, answered or not."""
        return self._count("total_calls") - self._calls_before

    def agent_done(self) -> None:
        """The agent's part of the case is over: check it now, so the model calls a judge makes after it
        (``judges.ModelJudge``, which turns its own failed call into an unknown verdict) aren't blamed on the
        agent, and ``calls`` from here counts the judge's."""
        self.check()
        self.agent_checked = True
        self._calls_before = self._count("total_calls")

    def check(self) -> None:
        """Fail the case if the model wasn't what decided it."""
        status = self._killswitch.status()
        if status["disabled"] or self._failed_calls() > self._failed_before:
            pytest.fail(
                "An LLM call failed during this eval, so the agent fell back to "
                "heuristics and the result does not measure LLM judgment. "
                f"Killswitch: {status['reason'] or 'not tripped'}"
            )
        if self._unparsed.failures:
            pytest.fail(
                "The model's answer didn't parse during this eval, so the agent fell back to "
                "heuristics and the result does not measure LLM judgment. "
                + " | ".join(self._unparsed.failures)
            )


@pytest.fixture(autouse=True)
def fail_if_llm_failed():
    """Fail the eval if an LLM call failed during the test, or the model's answer didn't parse.

    Agents fall back to heuristics when the LLM fails, so a broken LLM still
    produces proposals and the eval would quietly measure the heuristic instead
    of the model's judgment. That went unnoticed for 60+ days in 2026. An answer
    that doesn't parse is the same fallback by another road (``LlmWatch``).
    """
    with LlmWatch() as watch:
        yield watch
    if not watch.agent_checked:  # a case that judges checked the agent before its judge's calls
        watch.check()


def load_scenarios(filename: str) -> list[dict]:
    """Load scenario definitions from a YAML file."""
    with open(SCENARIOS_DIR / filename) as f:
        return yaml.safe_load(f)["scenarios"]


@pytest.fixture
def seed_scenario():
    """Fixture that returns a coroutine to seed storage from a scenario definition.

    Handles services, operations, metrics, and (optionally) existing SLOs. A service is first seen now,
    or ``first_seen_days_ago``: a budget whose service is under a day old is still warming up.
    """

    async def _seed(scenario: dict) -> None:
        seed_data = scenario["seed"]
        now = datetime.now(timezone.utc)

        for svc_def in seed_data.get("services", []):
            svc = Service(
                name=svc_def["name"],
                tier=svc_def.get("tier", "standard"),
                first_seen=now - timedelta(days=svc_def.get("first_seen_days_ago", 0)),
                last_seen=now,
            )
            await storage.save_service(svc)

            for op_def in svc_def.get("operations", []):
                op = Operation(
                    name=op_def["name"],
                    service_name=svc_def["name"],
                    last_seen=now,
                )
                await storage.save_operation(op)
                await storage.record_metrics(
                    svc_def["name"],
                    op_def["name"],
                    op_def["metrics"],
                )

        # Spans, for what's read from the store rather than the metrics: a proposal's floor,
        # its share and its reasons, and every SLO budget. Every hour of the last ``hours`` gets the
        # same traffic, a minute past the hour, from ``from_hour`` back (1: none in the last hour).
        for traffic in seed_data.get("spans", []):
            for hour in range(int(traffic.get("from_hour", 1)), int(traffic.get("hours", 72))):
                await write_traffic(
                    telemetry_store, traffic["service"], traffic["operation"], requests=traffic["requests"],
                    latency_ms=traffic["latency_ms"], errors=traffic.get("errors", 0.0), at=now - timedelta(hours=hour, minutes=1),
                )

        # Seed existing SLOs (for "already covered" scenarios, and the SLOs whose budgets the Error
        # Budget agent reads). Each gets its own id: ids are unique across tenants, and saving one
        # another tenant holds changes nothing, so a scenario seeded twice in one database (each
        # test is its own tenant) would lose its SLO the second time.
        for slo_def in seed_data.get("existing_slos", []):
            slo = SloDefinition(
                id=str(ULID()),
                name=f"{slo_def['service_name']}-{slo_def['slo_type']}",
                service_name=slo_def["service_name"],
                operation_name=slo_def["operation_name"],
                slo_type=SloType(slo_def["slo_type"]),
                target=slo_def["target"],
            )
            await storage.save_slo(slo)

    return _seed


# ---------------------------------------------------------------------------
# The Error Budget agent's scenarios
# ---------------------------------------------------------------------------


async def _send_otlp(client, batch: dict, now: datetime) -> None:
    """One batch of root SERVER spans, all ending ``minutes_ago``, as the OpenTelemetry SDK's default
    OTLP/HTTP exporter sends them: standard attributes only, no agenttel.* key. ``good`` answer 200,
    ``errors`` say so by their status alone, ``http_500`` by a 500 with the status unset, and ``slow``
    answer 200 after ``slow_ms``; the others take ``latency_ms``."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": batch["service"]}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("evals")
    operation = batch["operation"]
    end = int((now - timedelta(minutes=batch["minutes_ago"])).timestamp() * 1e9)

    def span(millis: float, http_status: int | None = 200, status: StatusCode | None = None) -> None:
        attributes = {"http.request.method": operation.split()[0], **({"http.response.status_code": http_status} if http_status else {})}
        started = tracer.start_span(operation, kind=SpanKind.SERVER, start_time=end - int(millis * 1e6), attributes=attributes)
        if status is not None:
            started.set_status(Status(status))
        started.end(end_time=end)

    fast, slow = float(batch.get("latency_ms", 50.0)), float(batch.get("slow_ms", 900.0))
    for _ in range(batch.get("good", 0)):
        span(fast)
    for _ in range(batch.get("errors", 0)):
        span(fast, None, StatusCode.ERROR)
    for _ in range(batch.get("http_500", 0)):
        span(fast, 500)
    for _ in range(batch.get("slow", 0)):
        span(slow)
    response = await client.post(
        "/v1/traces", content=encode_spans(exporter.get_finished_spans()).SerializeToString(),
        headers={"Content-Type": "application/x-protobuf"},
    )
    assert response.status_code == 200, response.text


@pytest.fixture
async def seed_budget_scenario(seed_scenario, client):
    """Fixture that returns a coroutine to seed an Error Budget scenario: what ``seed_scenario`` seeds,
    then ``otlp_spans`` through the OTLP receiver (``_send_otlp``), then ``deploy_freezes``, each
    started now by ``started_by``: the agent's id for its own freeze, anyone else's for a person's.
    The services those spans come from are seeded first, so the receiver doesn't date them by now."""
    sent = False

    async def _seed(scenario: dict) -> None:
        nonlocal sent
        await seed_scenario(scenario)
        now = datetime.now(timezone.utc)
        for batch in scenario["seed"].get("otlp_spans", []):
            sent = True
            await _send_otlp(client, batch, now)
        for freeze in scenario["seed"].get("deploy_freezes", []):
            await storage.start_deploy_freeze(
                freeze["service"], reason=freeze.get("reason", "Error budget spent"), started_by=freeze["started_by"],
            )

    yield _seed
    if sent:  # what the receiver keeps in the process beside the store
        error_counter_store.clear()
        sketch_store._sketches.clear()
        sketch_store._tenant_counts.clear()


@pytest.fixture
def budget_answers(monkeypatch) -> list:
    """Each answer the Error Budget agent read from the model during the case: the
    ``ErrorBudgetReasonResponse`` its own ``parse_and_validate`` call returned, or None for one that
    didn't parse. The call is the agent's, unchanged; this only keeps what it returns."""
    answers: list = []
    read = error_budget_agent.parse_and_validate

    def keep(raw_content, schema, fallback=None):
        answer = read(raw_content, schema, fallback)
        answers.append(answer)
        return answer

    monkeypatch.setattr(error_budget_agent, "parse_and_validate", keep)
    return answers
