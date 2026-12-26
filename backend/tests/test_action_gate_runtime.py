"""The gate's own check, at run time (platform/gate_scope.py): what only the gate does refuses outside it.

Each operation that changes something (running the action, a handler of it, asking a person) from each place an
agent's code can reach it (act() itself, a helper, an inherited method, a module function handed the agent) is
refused before it does anything: it raises outside production, and in production does nothing but write the one
row saying so. A row written outside the gate is written as given, flagged, never rewritten. Through the gate, and
in an approved request's run, each works. What an agent hands the gate to call before policy, a task outliving
its gate and an event another agent publishes never run through that gate.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

import pytest

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.error_budget.handlers import execute_freeze
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction, AgentPolicy
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform.actions import (
    ActionRefusedError,
    gate_action,
    recorded_if_record_only,
    register_action_handler,
    run_action,
)
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import (
    OUTSIDE_GATE_FLAG,
    OUTSIDE_THE_GATE,
    OutsideTheGateError,
    agent_code,
    gate_is_open,
    gate_only,
    in_the_gate,
    is_gate_only,
    running_agent,
)
from agenttel_server.platform.policy import register_action_policy

AGENT = "gate-runtime-agent"
TYPE = "gate_runtime_action"
RAN: list[str] = []


@gate_only
async def _handler(params: dict, context, service: str) -> dict:
    RAN.append(params.get("how", ""))
    return {"success": True, "message": "done"}


@pytest.fixture(autouse=True)
def _registered(monkeypatch):
    from agenttel_server.platform import actions, policy

    RAN.clear()
    monkeypatch.setattr(policy, "_plugin_follows_policy", set())
    monkeypatch.setitem(actions._HANDLERS, TYPE, _handler)
    register_action_handler(TYPE, _handler)
    register_action_policy(follows_policy=[TYPE])


# --- what an agent's code does outside the gate, each way -------------------------------------------------------


async def _run(agent: BaseAgent, action: AgentAction) -> object:
    return await agent.execute(action)


async def _run_action(agent: BaseAgent, action: AgentAction) -> object:
    return await run_action(action)


async def _ask(agent: BaseAgent, action: AgentAction) -> object:
    return await approval_workflow.create_request(
        agent_id=agent.id, action_id=action.id, action_type=action.action_type,
        description=action.description, reasoning="r", params=action.params,
    )


async def _row(agent: BaseAgent, action: AgentAction) -> object:
    return await audit_logger.log_action(
        agent_id=agent.id, action_type=action.action_type, description=action.description, input_data=action.params,
    )


async def _handle(agent: BaseAgent, action: AgentAction) -> object:
    return await _handler(action.params, ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id=agent.id), "")


# What changes something, refused before it does: running the action, a handler of it, asking a person
REFUSED = {"execute": _run, "run_action": _run_action, "handler": _handle, "create_request": _ask}
OPERATIONS = {**REFUSED, "log_action": _row}


async def module_helper(agent: BaseAgent, action: AgentAction, operation: str) -> object:
    """A function of the module that's handed the agent."""
    return await OPERATIONS[operation](agent, action)


class _Parent(BaseAgent):
    async def inherited_helper(self, action: AgentAction, operation: str) -> object:
        return await OPERATIONS[operation](self, action)


class _Bypassing(_Parent):
    """Every way round the gate, chosen by the action's params."""

    def __init__(self) -> None:
        super().__init__(AGENT, "Gate runtime agent", "test")

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        operation, way = action.params["operation"], action.params["how"]
        if way == "act":
            await OPERATIONS[operation](self, action)
        elif way == "helper":
            await self._helper(action, operation)
        elif way == "inherited":
            await self.inherited_helper(action, operation)
        elif way == "module":
            await module_helper(self, action, operation)
        else:
            return await gate_action(self, action)
        return action

    async def _helper(self, action: AgentAction, operation: str) -> object:
        return await OPERATIONS[operation](self, action)


def _action(operation: str, how: str) -> AgentAction:
    return AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type=TYPE, description=f"{operation} by {how}", tenant_id=get_tenant_id(),
        params={"operation": operation, "how": how},
    )


WAYS = ("act", "helper", "inherited", "module")


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("operation", sorted(REFUSED))
async def test_each_gate_only_operation_refuses_outside_the_gate(operation, way):
    agent = _Bypassing()
    with pytest.raises(OutsideTheGateError, match="outside the action gate"):
        await agent.act(_action(operation, way))
    assert RAN == []
    assert await audit_logger.list_entries(agent_id=AGENT) == []
    assert [r for r in await approval_workflow.list_all() if r.agent_id == AGENT] == []


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("operation", sorted(REFUSED))
async def test_in_production_it_does_nothing_but_write_the_row_saying_so(operation, way, monkeypatch, caplog):
    monkeypatch.setattr(settings, "environment", "production")
    caplog.set_level(logging.ERROR, logger="agenttel_server.platform.gate_scope")
    agent = _Bypassing()
    action = _action(operation, way)

    if operation == "create_request":
        with pytest.raises(ActionRefusedError):
            await agent.act(action)
    else:
        await agent.act(action)

    assert RAN == []
    [row] = await audit_logger.list_entries(agent_id=AGENT)
    assert (row.status, row.outcome_detail) == ("denied", OUTSIDE_THE_GATE)
    assert [r for r in await approval_workflow.list_all() if r.agent_id == AGENT] == []
    assert any("ran outside the action gate" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("production", [False, True])
@pytest.mark.parametrize("way", WAYS)
async def test_a_row_written_outside_the_gate_says_what_it_said_flagged(way, production, monkeypatch, caplog):
    """Never rewritten: the row is as the agent wrote it, flagged outside_gate, with an error in the log (raised
    outside production, once the row is written)."""
    if production:
        monkeypatch.setattr(settings, "environment", "production")
    caplog.set_level(logging.ERROR, logger="agenttel_server.platform.gate_scope")
    agent = _Bypassing()
    if production:
        await agent.act(_action("log_action", way))
    else:
        with pytest.raises(OutsideTheGateError):
            await agent.act(_action("log_action", way))

    [row] = await audit_logger.list_entries(agent_id=AGENT)
    assert (row.status, row.description) == ("executed", f"log_action by {way}")
    assert row.output_data[OUTSIDE_GATE_FLAG] is True
    assert any("ran outside the action gate" in r.getMessage() for r in caplog.records)


async def test_a_row_written_in_the_gate_has_no_flag():
    agent = _Bypassing()
    with in_the_gate(agent.id):
        await _row(agent, _action("log_action", "gate"))
    [row] = await audit_logger.list_entries(agent_id=AGENT)
    assert OUTSIDE_GATE_FLAG not in row.output_data


async def test_a_run_outside_the_gate_is_refused_as_an_action_in_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    done = await _Bypassing().execute(_action("execute", "direct"))
    assert (done.status, done.result) == ("denied", OUTSIDE_THE_GATE)
    assert RAN == []


async def test_running_an_action_needs_the_gate_whoever_calls():
    """Not only from an agent's code: execute() and run_action run nothing outside the gate, called from anywhere."""
    with pytest.raises(OutsideTheGateError):
        await run_action(_action("run_action", "anywhere"))
    with pytest.raises(OutsideTheGateError):
        await _Bypassing().execute(_action("execute", "anywhere"))
    assert RAN == []


async def test_a_person_asking_and_writing_rows_outside_any_agent_is_theirs_to_do():
    """A request a person makes through the API, and its rows, aren't an agent's: no gate needed."""
    await audit_logger.log_action(agent_id=AGENT, action_type=TYPE, description="a person's", person="dana")
    request = await approval_workflow.create_request(
        agent_id=AGENT, action_id="a-1", action_type=TYPE, description="a person's", reasoning="r", person="dana",
    )
    assert request.agent_id == AGENT


# --- through the gate, each works --------------------------------------------------------------------------------


async def test_through_the_gate_it_runs_asks_and_writes_its_row(monkeypatch):
    agent = _Bypassing()
    agent.config = agent.config.model_copy(update={"policy": AgentPolicy.AUTO_APPROVE.value})
    done = await agent.act(_action("execute", "gate"))
    assert done.status == "executed" and RAN == ["gate"]

    agent.config = agent.config.model_copy(update={"policy": AgentPolicy.REQUIRE_APPROVAL.value})
    asked = await agent.act(_action("execute", "gate"))
    assert asked.status == "pending_approval"
    assert [r.status for r in await audit_logger.list_entries(agent_id=AGENT)].count("pending_approval") == 1


async def test_an_approved_requests_run_is_through_the_gate():
    agent = _Bypassing()
    action = _action("execute", "approved")
    with in_the_gate(agent.id):
        done = await agent.execute(action)
    assert done.status == "executed" and RAN == ["approved"]


async def test_another_agents_open_gate_doesnt_let_this_one_through():
    """An event one agent's action sends, acted on inline by another agent: that agent's code closes the gate."""
    other = _Bypassing()
    with in_the_gate("another-agent"), pytest.raises(OutsideTheGateError):
        await other.act(_action("run_action", "act"))


async def test_a_would_have_row_from_a_cycle_is_written_in_the_gate_only_where_the_policy_says():
    """An action an agent decides outside act() (an alert sent as an event from its cycle): the gate's record-only
    branch writes its one would-have row where the policy only records, and nothing where it doesn't."""
    agent = _Bypassing()
    with agent_code(agent.id):
        agent.config = agent.config.model_copy(update={"policy": AgentPolicy.AUTO_APPROVE.value})
        assert await recorded_if_record_only(agent, _action("execute", "cycle")) is False
        agent.config = agent.config.model_copy(update={"policy": AgentPolicy.RECORD_ONLY.value})
        assert await recorded_if_record_only(agent, _action("execute", "cycle")) is True
    [row] = await audit_logger.list_entries(agent_id=AGENT)
    assert row.status == RECORDED_ONLY_STATUS and OUTSIDE_GATE_FLAG not in row.output_data
    assert RAN == []


# --- refused before it changes anything ---------------------------------------------------------------------------


class _FreezesInDecide(_Bypassing):
    """An agent whose decide() calls a freeze's handler itself, never through the gate."""

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        await execute_freeze(self.id, AgentAction(
            id=str(uuid.uuid4()), agent_id=self.id, action_type="enforce_deployment_freeze", tenant_id=get_tenant_id(),
            description="Freeze it", params={"service": analysis["service"], "zone": "red", "budget_remaining": 0.01},
        ))
        return []


@pytest.mark.parametrize("production", [False, True])
async def test_a_freeze_run_from_decide_stores_no_freeze_and_its_row_says_refused(production, monkeypatch):
    if production:
        monkeypatch.setattr(settings, "environment", "production")
    service = f"gate-freeze-{uuid.uuid4().hex[:6]}"
    agent = _FreezesInDecide()
    with agent_code(agent.id):
        if production:
            await agent.decide({"service": service})
        else:
            with pytest.raises(OutsideTheGateError, match="execute_freeze"):
                await agent.decide({"service": service})

    assert await storage.get_active_deploy_freeze(service) is None
    rows = await audit_logger.list_entries(agent_id=AGENT)
    assert [(r.status, r.outcome_detail) for r in rows] == ([("denied", OUTSIDE_THE_GATE)] if production else [])


def test_every_registered_handler_refuses_outside_the_gate():
    from agenttel_server.platform import actions

    assert [t for t, handler in actions._HANDLERS.items() if not is_gate_only(handler)] == []


# --- what the agent hands the gate runs with it closed ---------------------------------------------------------------


async def _runs_an_action(_action_given: AgentAction) -> None:
    await run_action(_action("run_action", "callback"))


async def test_a_check_before_policy_cant_run_an_action_through_the_gate():
    """Under a policy that denies the action, its check before policy still can't run one: the gate isn't open yet."""
    agent = _Bypassing()
    unlisted = AgentAction(
        id=str(uuid.uuid4()), agent_id=AGENT, action_type="gate_runtime_on_no_list", description="denied",
        tenant_id=get_tenant_id(),
    )
    with agent_code(agent.id), pytest.raises(OutsideTheGateError):
        await gate_action(agent, unlisted, before_policy=_runs_an_action)  # type: ignore[arg-type]
    assert RAN == []


async def test_what_runs_before_asking_cant_run_an_action_through_the_gate():
    agent = _Bypassing()
    agent.config = agent.config.model_copy(update={"policy": AgentPolicy.REQUIRE_APPROVAL.value})
    with agent_code(agent.id), pytest.raises(OutsideTheGateError):
        await gate_action(agent, _action("execute", "asked"), before_ask=_runs_an_action)
    assert RAN == []
    assert [r for r in await approval_workflow.list_all() if r.agent_id == AGENT] == []


# --- a gate ends with its block ------------------------------------------------------------------------------------


async def test_a_task_started_in_the_gate_cant_run_an_action_once_the_block_ends():
    go = asyncio.Event()

    async def later() -> object:
        await go.wait()
        return await run_action(_action("run_action", "task"))

    with in_the_gate(AGENT):
        task = asyncio.create_task(later())
        await asyncio.sleep(0)
    go.set()
    with pytest.raises(OutsideTheGateError):
        await task
    assert RAN == []


async def test_what_the_gate_awaits_inside_its_block_still_runs():
    with in_the_gate(AGENT):
        done = await asyncio.create_task(run_action(_action("run_action", "awaited")))
    assert done.status == "executed" and RAN == ["awaited"]


# --- an event runs as its subscriber ---------------------------------------------------------------------------------


SUBSCRIBER = "gate-runtime-subscriber"


class _Subscriber(BaseAgent):
    def __init__(self) -> None:
        super().__init__(SUBSCRIBER, "Gate runtime subscriber", "test")

    async def observe(self) -> dict[str, object]:
        return {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        return []

    async def act(self, action: AgentAction) -> AgentAction:
        return await gate_action(self, action)


@pytest.fixture
def subscribed():
    from agenttel_server.agents.coordinator import coordinator

    handlers: list[object] = []

    def subscribe(handler) -> None:
        handlers.append(handler)
        coordinator.subscribe(SUBSCRIBER, EventType.ALERT_FIRED, handler)

    yield subscribe
    coordinator.unsubscribe(SUBSCRIBER, EventType.ALERT_FIRED)


async def _published_from_the_publishers_gate() -> None:
    from agenttel_server.agents.coordinator import coordinator

    with agent_code(AGENT), in_the_gate(AGENT):
        await coordinator.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED, source_agent=AGENT, data={"service": "checkout"}, tenant_id=get_tenant_id(),
        ))


async def test_an_alert_another_agent_publishes_is_recorded_only_by_its_subscriber(subscribed):
    """The subscriber, on record-only, writes its own skipped would-have row, in its own gate: not a refusal, and
    not through the publisher's gate."""
    subscriber = _Subscriber()
    subscriber.config = subscriber.config.model_copy(update={"policy": AgentPolicy.RECORD_ONLY.value})

    async def on_alert(event: AgentEvent) -> None:
        assert running_agent() == SUBSCRIBER and not gate_is_open()
        await recorded_if_record_only(subscriber, AgentAction(
            id=str(uuid.uuid4()), agent_id=SUBSCRIBER, action_type=TYPE, description="Would have paged",
            params={"service": "checkout"}, tenant_id=get_tenant_id(),
        ))

    subscribed(on_alert)
    await _published_from_the_publishers_gate()

    [row] = await audit_logger.list_entries(agent_id=SUBSCRIBER)
    assert row.status == RECORDED_ONLY_STATUS and OUTSIDE_GATE_FLAG not in row.output_data
    assert await audit_logger.list_entries(agent_id=AGENT) == []


async def test_a_subscriber_cant_run_an_action_through_the_publishers_gate(subscribed):
    async def on_alert(event: AgentEvent) -> None:
        await run_action(_action("run_action", "subscriber"))

    subscribed(on_alert)
    with pytest.raises(OutsideTheGateError):  # not swallowed: a bug, said at once
        await _published_from_the_publishers_gate()
    assert RAN == []


# What changes state for an action, by name: an agent's runners and its handler modules' functions
_RUNNER_METHODS = ("_execute_", "_fire")
_HANDLER_FUNCTIONS = ("execute_", "act_")


def unmarked_runners(package: str) -> list[str]:
    """Each agent method and handler function of ``package`` that runs an action but isn't @gate_only."""
    import importlib
    import inspect
    import pkgutil

    from agenttel_server.agents.base import BaseAgent

    root = importlib.import_module(package)
    unmarked: set[str] = set()
    for info in pkgutil.walk_packages(root.__path__, f"{package}."):
        module = importlib.import_module(info.name)
        leaf = info.name.rsplit(".", 1)[-1]
        for name, value in vars(module).items():
            if getattr(value, "__module__", None) != module.__name__:
                continue
            if inspect.isclass(value) and issubclass(value, BaseAgent):
                unmarked |= {
                    f"{info.name}.{name}.{method}" for method, fn in vars(value).items()
                    if inspect.iscoroutinefunction(fn) and method.startswith(_RUNNER_METHODS) and not is_gate_only(fn)
                }
            elif (
                leaf in ("handlers", "actions") and inspect.iscoroutinefunction(value)
                and name.startswith(_HANDLER_FUNCTIONS) and not is_gate_only(value)
            ):
                unmarked.add(f"{info.name}.{name}")
    return sorted(unmarked)


def test_every_agent_runner_and_handler_refuses_outside_the_gate():
    assert unmarked_runners("agenttel_server.agents") == []


# A storage call that changes state, by its verb
_WRITES = (
    "save_", "create_", "update_", "delete_", "lift_", "enforce_", "record_", "set_", "add_", "remove_", "end_",
    "insert_", "upsert_", "close_", "expire_", "resolve_", "acknowledge_", "silence_",
)


# Helpers a runner calls that write storage, but change nothing an action does, each with why
NOT_ACTIONS = {
    # Measures the budgets a lift is decided on and saves what it measured, as each of the agent's cycles does
    # (observe calls it too): a measurement, not the lift.
    "agenttel_server.agents.error_budget.agent.ErrorBudgetAgent._current_budgets",
}


def unmarked_helpers(package: str) -> list[str]:
    """Each helper a runner calls (a method of its class, or a function of its module) that writes storage itself
    (a storage call by its verb, _WRITES) but isn't @gate_only: a helper that changes state for an action is a
    runner too, whatever its name."""
    import ast
    import importlib
    import pkgutil
    from pathlib import Path

    def marked(fn: ast.AST) -> bool:
        return any(
            (isinstance(d, ast.Name) and d.id == "gate_only") or (isinstance(d, ast.Attribute) and d.attr == "gate_only")
            for d in fn.decorator_list
        )

    def writes(fn: ast.AST) -> bool:
        return any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr.startswith(_WRITES)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "storage"
            for n in ast.walk(fn)
        )

    def called(fn: ast.AST) -> set[str]:
        names = set()
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "self":
                    names.add(f"self.{f.attr}")
                elif isinstance(f, ast.Name):
                    names.add(f.id)
        return names

    root = importlib.import_module(package)
    unmarked: set[str] = set()
    for info in pkgutil.walk_packages(root.__path__, f"{package}."):
        path = getattr(importlib.import_module(info.name), "__file__", None)
        if not path or not path.endswith(".py"):
            continue
        tree = ast.parse(Path(path).read_text())
        functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        scopes = [(None, functions)] + [
            (c.name, {m.name: m for m in c.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))})
            for c in tree.body if isinstance(c, ast.ClassDef)
        ]
        for cls, members in scopes:
            for fn in members.values():
                if not marked(fn):
                    continue
                for name in called(fn):
                    helper = members.get(name.removeprefix("self.")) if name.startswith("self.") and cls else functions.get(name)
                    if helper is not None and not marked(helper) and writes(helper):
                        unmarked.add(f"{info.name}.{cls + '.' if cls and name.startswith('self.') else ''}{helper.name}")
    return sorted(unmarked)


def test_every_helper_a_runner_changes_state_through_refuses_outside_the_gate():
    assert [h for h in unmarked_helpers("agenttel_server.agents") if h not in NOT_ACTIONS] == []


def test_every_helper_let_off_is_still_found():
    """An entry nothing matches any more would let a new helper of that name through unseen."""
    assert set(unmarked_helpers("agenttel_server.agents")) >= NOT_ACTIONS
