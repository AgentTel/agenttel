"""Where the action gate is open: the runtime check behind "every agent action goes through the gate".

The gate (``platform/actions.py``) is the only place an agent's action runs, asks a person or writes its row.
A test reads every agent's ``act()`` for a way around it (tests/test_action_gate_guard.py), but no reading of
the source finds every route: a function imported from elsewhere, an inherited helper, a bound or partial
``execute``. So the operations themselves check, as they run:

    agent code (BaseAgent: a cycle, act(), execute(), a message, an event it's sent)
        └─ in_the_gate(agent): opened by the gate once the policy has decided (gate_action, execute_or_propose,
           refuse_action), by an approved request's run, and by the base class's own record-only rows
              ├─ an action's handler or runner  (@gate_only, on entry: before it changes anything) ─┐
              ├─ running an action      (BaseAgent.execute, actions.run_action)                     ├─ refused
              ├─ asking a person        (approval_workflow.create_request)                          ┘  outside
              └─ an agent action's row  (audit_logger.log_action): written as given, flagged outside_gate

Running an action, or anything that changes state for one, needs the gate open whoever calls, and is refused
before it does anything: outside production that raises ``OutsideTheGateError``, so a test or a developer sees
it at once; in production nothing happens but one "ran outside the action gate" row and an error in the log.
Asking needs the gate only from an agent's own code, since a person's request through the API asks of its own.
A row is never rewritten: written outside the gate from an agent's code, it says what it says, flagged
``outside_gate``, with an error in the log (and, outside production, the error raised once it's written).

The gate is a token, not a name: closing the block closes the token, so a task started inside it (which copies
the context) can't run an action once the block is over. What the agent hands the gate to call before the
policy decides (``before_policy``, ``before_ask``) runs with the gate closed, and so does a subscriber's handler
for an event: it runs as the subscriber's code (``agent_code``), never through the publisher's gate.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")

# What the row of an operation refused outside the gate says it was (audit_facts' outcome_detail).
OUTSIDE_THE_GATE = "Refused: it ran outside the action gate"

# The flag on a row written outside the gate (in its output_data): the row is as given, but the gate didn't write it.
OUTSIDE_GATE_FLAG = "outside_gate"


class _Gate:
    """One opening of the gate, for one agent, closed for good when its block ends."""

    __slots__ = ("agent_id", "open")

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.open = True


_gate: ContextVar[_Gate | None] = ContextVar("agenttel_action_gate", default=None)
_agent: ContextVar[str | None] = ContextVar("agenttel_agent_code", default=None)


class OutsideTheGateError(RuntimeError):
    """An agent's action ran, asked or wrote its row outside the action gate (outside production)."""


@contextmanager
def in_the_gate(agent_id: str) -> Iterator[None]:
    """The gate is open for ``agent_id``'s action: it may run, ask a person and write its row, until the block
    ends. Then it's closed, also for a task started inside it, which holds the same token."""
    gate = _Gate(agent_id)
    token = _gate.set(gate)
    try:
        yield
    finally:
        gate.open = False
        _gate.reset(token)


@contextmanager
def gate_closed() -> Iterator[None]:
    """What runs here runs with the gate closed: what an agent hands the gate to call before the policy decides."""
    token = _gate.set(None)
    try:
        yield
    finally:
        _gate.reset(token)


@contextmanager
def agent_code(agent_id: str) -> Iterator[None]:
    """``agent_id``'s own code runs: what it does goes through the gate. Another agent's open gate is closed."""
    agent_token = _agent.set(agent_id)
    current = _gate.get()
    gate_token = _gate.set(None) if current is not None and current.agent_id != agent_id else None
    try:
        yield
    finally:
        if gate_token is not None:
            _gate.reset(gate_token)
        _agent.reset(agent_token)


def gate_is_open() -> bool:
    gate = _gate.get()
    return gate is not None and gate.open


def running_agent() -> str | None:
    """The agent whose own code is running, if any."""
    return _agent.get()


def outside_the_gate(*, from_agent_only: bool) -> bool:
    """Whether an operation the gate does would run outside it: always, when ``from_agent_only`` is False (running
    an action); else only from an agent's own code (asking a person, an action's row)."""
    if gate_is_open():
        return False
    return not from_agent_only or running_agent() is not None


def refuse_outside(operation: str, agent_id: str, action_type: str) -> None:
    """Refuse ``operation``, found outside the gate: an error in the log, then, outside production, raised; in
    production the caller writes its one row and refuses the action (or, for a row, keeps the row it wrote)."""
    from agenttel_server.config import settings

    message = f"{operation} for {agent_id}'s {action_type} ran outside the action gate"
    logger.error("%s: refused", message)
    if settings.environment != "production":
        raise OutsideTheGateError(message)


def gate_only(fn: Callable[..., Awaitable[T]]) -> Callable[..., Awaitable[T]]:
    """An action's handler or runner: what changes state for an action, which only the gate may call. On entry,
    before anything else, outside the gate it's refused: it raises outside production, and in production it does
    nothing but write one "ran outside the action gate" row and log an error. What it answers then: the action
    it was handed, denied, or a handler's failed result ({"success": False, "message": ...})."""
    if getattr(fn, GATE_ONLY, False):
        return fn

    @functools.wraps(fn)
    async def only_in_the_gate(*args: Any, **kwargs: Any) -> Any:
        if not outside_the_gate(from_agent_only=False):
            return await fn(*args, **kwargs)
        action, agent_id, action_type, params = _what_it_acts_on(fn, args, kwargs)
        refuse_outside(f"Running {fn.__name__}", agent_id, action_type)
        from agenttel_server.platform.audit import audit_logger

        if action is not None:
            action.status = "denied"
            action.result = OUTSIDE_THE_GATE
        await audit_logger.log_outside_the_gate(
            agent_id, action_type, getattr(action, "description", "") or fn.__name__, params,
        )
        return action if action is not None else {"success": False, "message": OUTSIDE_THE_GATE}

    setattr(only_in_the_gate, GATE_ONLY, True)
    return only_in_the_gate


GATE_ONLY = "__gate_only__"


def is_gate_only(fn: object) -> bool:
    """Whether ``fn`` refuses to run outside the gate (gate_only)."""
    return bool(getattr(getattr(fn, "__func__", fn), GATE_ONLY, False))


def _what_it_acts_on(fn: Callable[..., object], args: tuple, kwargs: dict) -> tuple[Any, str, str, dict]:
    """The action a handler or runner was handed, and its agent, type and params: from an action among its
    arguments, else from a handler's (params, context, service) and the agent it was called for."""
    from agenttel_server.models.agent import AgentAction

    values = [*args, *kwargs.values()]
    action = next((v for v in values if isinstance(v, AgentAction)), None)
    if action is not None:
        return action, action.agent_id, action.action_type, dict(action.params)
    context = next((v for v in values if hasattr(v, "caller_agent_id")), None)
    params = next((v for v in values if isinstance(v, dict)), {})
    agent_id = str(getattr(context, "caller_agent_id", "") or running_agent() or "")
    return None, agent_id, fn.__name__, dict(params)
