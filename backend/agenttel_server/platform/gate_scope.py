"""Where the action gate is open: the runtime check behind "every agent action goes through the gate".

The gate (``platform/actions.py``) is the only place an agent's action runs, asks a person or writes its row.
A test reads every agent's ``act()`` for a way around it (tests/test_action_gate_guard.py), but no reading of
the source finds every route: a function imported from elsewhere, an inherited helper, a bound or partial
``execute``. So the operations themselves check, as they run:

    agent code (BaseAgent: a cycle, act(), execute(), a person's request, a message)
        └─ in_the_gate(agent): gate_action, execute_or_propose, an approved request's run,
           and the base class's own record-only and cycle rows
              ├─ running an action      (BaseAgent.execute, actions.run_action)     ─┐
              ├─ asking a person        (approval_workflow.create_request)           ├─ check_gate()
              └─ an agent action's row  (audit_logger.log_action)                   ─┘

``check_gate`` refuses an operation the gate didn't open for. Running an action needs the gate open whoever
calls; asking and writing a row need it only from an agent's own code, since a person's request through the
API asks and writes rows of its own. Outside production a refusal raises ``OutsideTheGateError``, so a test or
a developer sees it at once. In production the operation doesn't happen: it writes one "outside the gate" row
in its place, logs an error, and the action is refused.

Both scopes are context variables, so they hold for this task and the tasks it starts. Entering another
agent's code closes the gate for it: an event one agent's action sends that another agent acts on inline
doesn't run that agent's actions through the first one's gate.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

# What the row of an operation refused outside the gate says it was (audit_facts' outcome_detail).
OUTSIDE_THE_GATE = "Refused: it ran outside the action gate"

_gate: ContextVar[str | None] = ContextVar("agenttel_action_gate", default=None)
_agent: ContextVar[str | None] = ContextVar("agenttel_agent_code", default=None)


class OutsideTheGateError(RuntimeError):
    """An agent's action ran, asked or wrote its row outside the action gate (outside production)."""


@contextmanager
def in_the_gate(agent_id: str) -> Iterator[None]:
    """The gate is open for ``agent_id``'s action: it may run, ask a person and write its row."""
    token = _gate.set(agent_id)
    try:
        yield
    finally:
        _gate.reset(token)


@contextmanager
def agent_code(agent_id: str) -> Iterator[None]:
    """``agent_id``'s own code runs: what it does goes through the gate. Another agent's open gate is closed."""
    agent_token = _agent.set(agent_id)
    gate_token = _gate.set(None) if _gate.get() not in (None, agent_id) else None
    try:
        yield
    finally:
        if gate_token is not None:
            _gate.reset(gate_token)
        _agent.reset(agent_token)


def gate_is_open() -> bool:
    return _gate.get() is not None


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
    """Refuse ``operation``, found outside the gate: raise outside production; in production log an error, for
    the caller to write its one row in its place and refuse the action."""
    from agenttel_server.config import settings

    message = f"{operation} for {agent_id}'s {action_type} ran outside the action gate"
    if settings.environment != "production":
        raise OutsideTheGateError(message)
    logger.error("%s: refused", message)
