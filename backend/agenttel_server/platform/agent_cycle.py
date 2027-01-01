"""One agent cycle, as the platform sees it: its id, and what happened in it that decides how it ended.

    BaseAgent.run_cycle / run_reactive_cycle ──▶ cycle_scope(agent, tenant) ──▶ current_cycle() below it
        the LLM layer ........ note_llm_fallback(): a call failed or its reply didn't fit, so the rules answered
                               note_budget_exhausted(): the agent's token budget was spent, so no call was made
        the action gate ...... note_refused(): an action it decided was denied by policy or over a cap
        audit, approvals, llm_usage ──▶ cycle_id on their rows, so one cycle's rows join
    it ends ──▶ outcome(): error > refused > budget_exhausted > llm_fallback > ok (models/agent.py CycleOutcome)

An approved request runs later, outside any cycle: ``rows_of_cycle(id)`` gives its rows the asking cycle's id, so the
ask, the decision on it and the run join too. Nothing here counts an LLM that is off (no key, the background scope
switched off, record-only): running on rules is then the normal mode, and the cycle is ok.

The id is a ULID: it sorts by time, and it is the cycle's span attribute ``agenttel.cycle.id``
(platform/self_telemetry.py), so a trace and its rows find each other.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ulid import ULID

from agenttel_server.models.agent import CycleOutcome


@dataclass
class Cycle:
    """One cycle of one agent for one tenant. ``counting`` False: only an id for rows (``rows_of_cycle``)."""

    id: str
    agent_id: str = ""
    tenant_id: str = ""
    reactive: bool = False
    counting: bool = True
    llm_fallbacks: int = 0
    budget_exhausted: bool = False
    refused: int = 0
    fallback_reasons: list[str] = field(default_factory=list)

    def outcome(self, *, failed: bool = False) -> CycleOutcome:
        if failed:
            return CycleOutcome.ERROR
        if self.refused:
            return CycleOutcome.REFUSED
        if self.budget_exhausted:
            return CycleOutcome.BUDGET_EXHAUSTED
        if self.llm_fallbacks:
            return CycleOutcome.LLM_FALLBACK
        return CycleOutcome.OK


_cycle: ContextVar[Cycle | None] = ContextVar("agent_cycle", default=None)


def new_cycle_id() -> str:
    return str(ULID())


def current_cycle() -> Cycle | None:
    """The cycle running in this context, or None outside one."""
    return _cycle.get()


def current_cycle_id() -> str | None:
    """The id a row written now carries: the running cycle's, or the asking cycle's for an approved run."""
    cycle = _cycle.get()
    return cycle.id if cycle is not None else None


@contextmanager
def cycle_scope(agent_id: str, tenant_id: str, *, reactive: bool = False) -> Iterator[Cycle]:
    """A new cycle for the code it runs, nested cycles included (an event's reactive cycle inside another agent's
    is its own)."""
    cycle = Cycle(id=new_cycle_id(), agent_id=agent_id, tenant_id=tenant_id, reactive=reactive)
    token = _cycle.set(cycle)
    try:
        yield cycle
    finally:
        _cycle.reset(token)


@contextmanager
def rows_of_cycle(cycle_id: str | None) -> Iterator[None]:
    """Rows written in it carry ``cycle_id``, the cycle that asked for what runs; nothing is counted against it.
    None: as it was."""
    if not cycle_id:
        yield
        return
    token = _cycle.set(Cycle(id=cycle_id, counting=False))
    try:
        yield
    finally:
        _cycle.reset(token)


def _counting() -> Cycle | None:
    cycle = _cycle.get()
    return cycle if cycle is not None and cycle.counting else None


def note_llm_fallback(reason: str) -> None:
    """An LLM call in this cycle failed (``"error"``) or its reply didn't fit the schema (``"invalid_reply"``), so
    the rules' answer stands. Counted per agent on Prometheus too."""
    from agenttel_server.platform import prometheus

    cycle = _counting()
    if cycle is None:
        return
    cycle.llm_fallbacks += 1
    cycle.fallback_reasons.append(reason)
    prometheus.AGENT_LLM_FALLBACKS.labels(cycle.agent_id, reason).inc()


def note_budget_exhausted() -> None:
    """The agent's token budget was spent when this cycle wanted the LLM: no call, the rules answered."""
    from agenttel_server.platform import prometheus

    cycle = _counting()
    if cycle is None:
        return
    if not cycle.budget_exhausted:
        prometheus.AGENT_LLM_FALLBACKS.labels(cycle.agent_id, "budget").inc()
    cycle.budget_exhausted = True


def note_refused() -> None:
    """The action gate refused an action this cycle decided (denied, rate-limited, or outside the gate)."""
    cycle = _counting()
    if cycle is not None:
        cycle.refused += 1
