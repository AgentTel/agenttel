"""Record-only sweep: no action path runs under the record-only policy.

Every action type a core agent can produce, enumerated from the source (the
``AgentAction(action_type=...)`` it builds and the types its act()/execute() branch
on, plus the ones the API hands it), and every write tool behind the action gate
(``execute_or_propose``), goes through the agent under record-only, by its loop and
by act() directly. For each:

    nothing runs        the agent's execute(), the gate's handlers: never called
    nobody is asked     no approval request
    nothing goes out    no notification, no websocket event, no agent event or message
    one audit row       outcome skipped, the action's own params, service and operation
    nothing happened    no new agent memory but the "would have" keys, no recent action

Routine reports are the one exception (platform/policy.py RUNS_UNDER_RECORD_ONLY):
they still run, and the sweep says so. A new action type fails here until it's added.

Each type also says what its real run does to what the agent sees next. One that
changes it (a proposal saved, a freeze started) isn't decided again by the real agent;
under record-only nothing changes, so it must be in the agent's record_only_repeats
(one "would have" per episode), and deciding it run after run leaves one row.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from ulid import ULID

from agenttel_server.agents import base as agent_base
from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.error_budget import actions as _eb_gate_actions  # noqa: F401 (registers handlers)
from agenttel_server.agents.error_budget.tools import create_tools as error_budget_tools
from agenttel_server.agents.slo import actions as _slo_gate_actions  # noqa: F401 (registers handlers)
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.tools import create_tools as slo_tools
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.capabilities import ToolCallContext, ToolSideEffect
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform import actions as gate
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.policy import RECORDED_ONLY_RESULT, RUNS_UNDER_RECORD_ONLY
from agenttel_server.ws.events import event_bus

BACKEND = Path(__file__).resolve().parents[1]
PACKAGE = BACKEND / "agenttel_server"

# ---------------------------------------------------------------------------
# What the sweep runs: each agent's action types with the params a real decide()
# gives them (their subject: service, operation, ...)
# ---------------------------------------------------------------------------

_CHECKOUT = {"service": "checkout", "operation": "POST /pay"}

SLO_ACTIONS: dict[str, dict] = {
    "skip_slo_proposal": {**_CHECKOUT, "slo_type": "latency", "reason": "0.8% of requests take about 800 ms"},
    "propose_slo": {
        **_CHECKOUT, "slo_type": "availability", "target": 0.999, "baseline": 0.9996,
        "headroom_pct": 4.0, "reasoning": "Normal error rate 0.04%", "confidence": 0.7,
        "provisional": False, "data_hours": 72.0, "met_pct": 99.5, "risk": "roomy",
    },
    "recheck_slo_proposals": {"rechecks": [{
        "proposal_id": "p-1", **_CHECKOUT, "slo_type": "availability", "from_target": 0.999,
        "update": {"proposed_target": 0.995, "previous_target": 0.999, "status": "pending"},
    }]},
    "burn_rate_alert": {
        "slo_id": "slo-1", "slo_name": "Pay availability", **_CHECKOUT, "burn_rate": 14.4,
        "budget_remaining": 0.0, "severity": "page", "warming_up": False,
        "alert_window": {"long_window_hours": 1, "short_window_minutes": 5},
    },
    "burn_rate_alert_cleared": {
        "slo_id": "slo-1", "slo_name": "Pay availability", **_CHECKOUT, "slo_type": "availability",
        "budget_remaining": 0.4, "reason": "stopped_firing",
        "severities": [{"severity": "critical", "fired_at": "2030-01-01T00:00:00+00:00"}],
    },
    "recommend_target_adjustment": {
        "slo_id": "slo-1", **_CHECKOUT, "slo_type": "availability", "old_target": 0.99,
        "new_target": 0.995, "direction": "tighten", "metric": "error_rate", "change_pct": -40.0,
        "reasoning": "Baseline improved",
    },
    "slo_risk_warning": {
        "slo_id": "slo-1", **_CHECKOUT, "slo_type": "availability", "current_target": 0.999,
        "suggested_target": 0.995, "metric": "error_rate", "change_pct": 80.0, "reasoning": "Degraded",
    },
    "incident_budget_impact": {
        "incident_id": "inc-1", "incident_title": "Pay errors", "slo_id": "slo-1", "slo_name": "Pay",
        **_CHECKOUT, "burn_rate_during_incident": 9.0, "budget_remaining": 0.3,
    },
    "generate_slo_report": {"report": {"total_slos": 1, "slos_meeting_target": 1, "compliance_pct": 100.0}},
}

ERROR_BUDGET_ACTIONS: dict[str, dict] = {
    "enforce_deployment_freeze": {"service": "checkout", "zone": "red", "budget_remaining": 0.03, "burn_rate": 5.0},
    "enforce_deploy_freeze": {"service": "checkout", "reason": "Budget critical"},
    "lift_deployment_freeze": {"service": "checkout", "zone": "green", "budget_remaining": 0.6, "burn_rate": 0.3},
    # The lift it asks a person about when what an SLO counts changed since the freeze
    "lift_deploy_freeze": {
        "service": "checkout", "zone": "green", "budget_remaining": 0.6, "burn_rate": 0.3, "freeze_id": "f-1",
        "sli_sets": {"slo-1": "served"}, "recorded_sli_sets": None,
    },
    "close_freeze_request": {"service": "checkout", "approval_id": "a-1", "closed_reason": "budget recovered", "budget_remaining": 0.6},
    # Its own request to lift a freeze, still waiting when the budget is red again
    "close_lift_request": {"service": "checkout", "approval_id": "a-2", "closed_reason": "budget fell to 10% or less", "budget_remaining": 0.0},
    "override_deployment_freeze": {"service": "checkout"},
    "budget_warning": {
        "service": "checkout", "zone": "orange", "severity": "high", "budget_remaining": 0.2,
        "burn_rate": 2.0, "recommendation": "Deploy with caution",
    },
    "recommend_budget_reallocation": {"from_service": "search", "to_service": "checkout", "reasoning": "Spare"},
    "generate_budget_report": {"service_count": 1, "assessments": [], "summary": "All green"},
}


def _rule_params(action_type: str) -> dict:
    return {
        "rule_name": f"{action_type} rule", **_CHECKOUT, "metric": "error_rate", "value": 0.2,
        "threshold": 0.05, "condition": "gt", "severity": "critical", "llm_analysis": {},
    }


# A custom agent's rules name their action type: the built-in default, one configured, and
# names a routine report goes by: those only still run for the agent that owns the report.
CUSTOM_ACTIONS: dict[str, dict] = {
    t: _rule_params(t) for t in ("custom_alert", "alert_oncall", "generate_slo_report", "generate_budget_report")
}


def _custom_agent() -> CustomAgent:
    return CustomAgent({
        "agent_id": "custom-sweep", "name": "Sweep watcher",
        "rules": [{"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05}],
        "notification_channels": ["in_app", "slack"],
    })


AGENTS = {
    "slo-agent": (SloAgent, SLO_ACTIONS),
    "error-budget-agent": (ErrorBudgetAgent, ERROR_BUDGET_ACTIONS),
    "custom-sweep": (_custom_agent, CUSTOM_ACTIONS),
}

# What each type's real run does to what the agent sees next (routine reports aside).
# Changes it: the real agent doesn't decide it again for the same subject, so under
# record-only it needs an entry in record_only_repeats.
CHANGES_WHAT_IT_SEES: dict[str, set[str]] = {
    "slo-agent": {"propose_slo", "recheck_slo_proposals"},  # a proposal saved; re-checked today
    "error-budget-agent": {  # frozen; lifted; asked once a freeze; closed; closed
        "enforce_deployment_freeze", "lift_deployment_freeze", "lift_deploy_freeze", "close_freeze_request",
        "close_lift_request",
    },
    "custom-sweep": set(),
}
# Doesn't: spaced out by a cadence stamp of its own (cadence_key), or decided again by the
# real agent too, or a person's request.
SEES_THE_SAME: dict[str, set[str]] = {
    "slo-agent": {
        "burn_rate_alert", "recommend_target_adjustment", "slo_risk_warning", "skip_slo_proposal",  # cadence stamps
        # Its real run empties open_burn_alerts; under record-only the burn_cleared_ stamp holding the fired_at
        # keeps it to one row
        "burn_rate_alert_cleared",
        "incident_budget_impact",  # decided again every run an incident burns the budget
    },
    "error-budget-agent": {
        "budget_warning",  # cadence stamp (warned_)
        "recommend_budget_reallocation",  # decided again every run
        "override_deployment_freeze",  # a person's request (the API)
        "enforce_deploy_freeze",  # nothing decides it now: only a request saved under the old name
    },
    "custom-sweep": {"custom_alert", "alert_oncall", "generate_slo_report", "generate_budget_report"},  # cooldowns
}

# Write tools behind the action gate: (agent id, tool name) → the tool's input.
GATE_TOOLS: dict[tuple[str, str], dict] = {
    ("slo-agent", "create_slo"): {"service": "checkout", "slo_type": "availability", "target": 0.999},
    ("slo-agent", "adjust_slo_target"): {"service": "checkout", "slo_id": "slo-1", "new_target": 0.995},
    ("error-budget-agent", "enforce_deploy_freeze"): {"service": "checkout", "reason": "Budget critical"},
    ("error-budget-agent", "lift_deploy_freeze"): {"service": "checkout", "reason": "Budget recovered"},
}
_TOOLS = {"slo-agent": slo_tools, "error-budget-agent": error_budget_tools}
# A person's ask to lift a freeze reads the freeze on its service before policy and asks nobody with none on, whatever
# the policy (nothing_to_lift): the override, which the API hands to act(), and the lift tool, through the gate. The
# sweep freezes checkout for them first, as a person had, so they reach their policy. The agent's own ask to lift
# (lift_deploy_freeze through act()) names its freeze in its params and reads none first.
_A_PERSONS_LIFT = {("error-budget-agent", "override_deployment_freeze"), ("error-budget-agent", "lift_deploy_freeze")}


async def _frozen_for(agent_id: str, asked: str) -> list:
    """The active freezes, once checkout is frozen for ``asked``, a person's lift (_A_PERSONS_LIFT): an act()'s
    action type, or a gate tool's name."""
    if (agent_id, asked) in _A_PERSONS_LIFT:
        await storage.start_deploy_freeze("checkout", reason="sweep", started_by="u-ops")
    return await storage.list_active_deploy_freezes()

# ---------------------------------------------------------------------------
# Enumeration from the source
# ---------------------------------------------------------------------------


def _literals(expr: ast.expr) -> set[str]:
    """The strings an expression can be: "x", "x" if c else "y", str(...), .get(k, "x"), tuples."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return _literals(expr.body) | _literals(expr.orelse)
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_literals(e) for e in expr.elts)) if expr.elts else set()
    if isinstance(expr, ast.Call):
        name = expr.func.attr if isinstance(expr.func, ast.Attribute) else getattr(expr.func, "id", "")
        if name == "str" and expr.args:
            return _literals(expr.args[0])
        if name == "get" and len(expr.args) == 2:
            return _literals(expr.args[1])
    return set()


def _calls(path: Path, name: str):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if called == name:
                yield node


def _keyword(node: ast.Call, arg: str) -> ast.expr | None:
    return next((kw.value for kw in node.keywords if kw.arg == arg), None)


def _agent_action_types(package: Path) -> set[str]:
    """The action types an agent package builds or branches on (action.action_type == ...).
    An AgentAction whose type isn't a literal fails: the sweep couldn't see it."""
    found: set[str] = set()
    for path in package.rglob("*.py"):
        for node in _calls(path, "AgentAction"):
            value = _keyword(node, "action_type")
            if value is None:
                continue
            types = _literals(value)
            assert types, f"{path.name}:{node.lineno} builds an action type the sweep can't read"
            found |= types
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Compare) and isinstance(node.left, ast.Attribute)
                and node.left.attr == "action_type"
            ):
                for comparator in node.comparators:
                    found |= _literals(comparator)
    return found


def _api_action_types(agent_id: str) -> set[str]:
    """Action types the API builds for an agent and hands to its act()."""
    found: set[str] = set()
    for path in (PACKAGE / "api").rglob("*.py"):
        for node in _calls(path, "AgentAction"):
            agent = _keyword(node, "agent_id")
            if agent is not None and _literals(agent) == {agent_id}:
                found |= _literals(_keyword(node, "action_type"))
    return found


def _gate_calls() -> dict[str, set[tuple[str, str]]]:
    """Every execute_or_propose call in the core, by the function that makes it:
    {function name: {(agent id, action type)}}."""
    found: dict[str, set[tuple[str, str]]] = {}
    for path in PACKAGE.rglob("*.py"):
        # The gate itself; and a call to an external MCP server's tool, whose agent is the server's
        # (tests/mcp/test_external_gate.py has its record-only and refusals)
        if path.relative_to(PACKAGE).as_posix() in ("platform/actions.py", "mcp/external_agent.py"):
            continue
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Call) or getattr(node.func, "id", None) != "execute_or_propose":
                    continue
                agents = _literals(_keyword(node, "agent_id"))
                types = _literals(_keyword(node, "action_type"))
                assert agents and types, f"{path.name}:{node.lineno}: the sweep can't read this gate call"
                found.setdefault(function.name, set()).update((a, t) for a in agents for t in types)
    return found


def _tool_action_type(agent_id: str, tool_name: str) -> str:
    """The action type a write tool sends through the gate, read from its handler's source."""
    tool = next(t for t in _TOOLS[agent_id]() if t.name == tool_name)
    [(agent, action_type)] = _gate_calls()[tool.handler.__name__]
    assert agent == agent_id
    return action_type


def test_the_sweep_covers_every_action_type_the_core_agents_produce():
    produced = {
        "slo-agent": _agent_action_types(PACKAGE / "agents" / "slo") | _api_action_types("slo-agent"),
        "error-budget-agent": (
            _agent_action_types(PACKAGE / "agents" / "error_budget") | _api_action_types("error-budget-agent")
        ),
        "custom-sweep": _agent_action_types(PACKAGE / "agents" / "custom"),
    }
    assert {"propose_slo", "burn_rate_alert"} <= produced["slo-agent"]  # the scan works
    assert "override_deployment_freeze" in produced["error-budget-agent"]  # from the API
    for agent_id, types in produced.items():
        covered = set(AGENTS[agent_id][1])
        missing = sorted(types - covered)
        assert not missing, f"add {agent_id}'s {missing} to tests/test_record_only_sweep.py"
    # Every type a custom agent's rules can name is swept as one of these.
    assert "custom_alert" in produced["custom-sweep"]


def test_the_sweep_covers_every_write_tool_and_gate_action():
    write_tools = {
        (agent_id, tool.name)
        for agent_id, make in _TOOLS.items()
        for tool in make()
        if tool.side_effects != ToolSideEffect.READ
    }
    assert write_tools == set(GATE_TOOLS), "add new write tools to GATE_TOOLS (or drop removed ones)"
    reached = {(agent_id, _tool_action_type(agent_id, name)) for agent_id, name in GATE_TOOLS}
    every_call = set().union(*_gate_calls().values())
    missing = sorted(every_call - reached)
    assert not missing, f"execute_or_propose calls that no swept tool reaches: {missing}"
    core_handlers = {
        t for t, h in gate._HANDLERS.items()
        if h.__module__.startswith("agenttel_server.") and h.__module__ != "agenttel_server.mcp.external_agent"
    }
    assert core_handlers <= {t for _, t in reached}, "a gate handler no swept tool reaches"


def _calls_by_function(tree: ast.AST, names: set[str]) -> list[tuple[str, str]]:
    """(enclosing function, called name) for every call of one of ``names``."""
    found: list[tuple[str, str]] = []

    def walk(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, child.name)
                continue
            if isinstance(child, ast.Call):
                func = child.func
                name = func.attr if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) \
                    and func.value.id == "self" else getattr(func, "id", None)
                if name in names:
                    found.append((function, name))
            walk(child, function)

    walk(tree, "<module>")
    return found


def _runs_only_from_act(path: Path) -> list[str]:
    """Calls that carry out an action (a handler module's act_/exec_/execute_ function, or
    the agent's own _exec_/_execute_ helper) from anywhere but act()/execute() or such a
    helper: an action that would skip the agent's policy."""
    tree = ast.parse(path.read_text())
    runners = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(".handlers")
        for alias in node.names
        if alias.name.startswith(("act_", "exec_", "execute_"))
    } | {
        node.name for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(("_exec_", "_execute_"))
    }
    allowed = ("act", "execute")
    return [
        f"{path.name}: {function}() calls {name}()"
        for function, name in _calls_by_function(tree, runners)
        if function not in allowed and not function.startswith(("_exec_", "_execute_"))
    ]


def test_only_act_carries_out_an_action():
    escapes = [
        e for package in ("slo", "error_budget", "custom")
        for e in _runs_only_from_act(PACKAGE / "agents" / package / "agent.py")
    ]
    assert not escapes, escapes


# What observe(), reason() and decide() can reach in the agent's own methods, by what it
# calls: (file, method, call). Each says why it holds under record-only. A new one fails
# here until it's added, with a test that it holds.
NON_ACT_CALLS = {
    # No event under record-only (test_record_only.py: a zone change under record-only).
    ("error_budget/agent.py", "_publish_zone_changes", "coordinator.publish_event"),
    # Once per tenant, real freezes from before the table existed moved into it: they happened.
    ("error_budget/agent.py", "_move_memory_freezes_to_table", "storage.start_deploy_freeze"),
    # The agent's own status: the budgets it measured, sent to nobody.
    ("error_budget/agent.py", "_current_budgets", "storage.save_slo_budget"),
    ("slo/agent.py", "_observe", "storage.save_slo_budget"),
    ("slo/agent.py", "_mark_unmeasured", "storage.mark_slo_budgets_stale"),
}
OUTBOUND = {
    "coordinator": {"publish_event", "send"},
    "event_bus": {"publish"},
    "notification_service": {"send", "send_later", "send_alert"},
    "approval_workflow": {"create_request"},
}
READS = ("get_", "list_", "query", "find")


def _outbound_call(node: ast.Call) -> str | None:
    func = node.func
    if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)):
        return None
    owner, name = func.value.id, func.attr
    if owner == "storage" and not name.startswith(READS):
        return f"storage.{name}"
    if name in OUTBOUND.get(owner, ()):
        return f"{owner}.{name}"
    if owner == "self" and name == "_publish_done":
        return "self._publish_done"
    return None


def _reachable_outside_act(path: Path) -> set[tuple[str, str]]:
    """(method, outbound call) for what observe(), reason() and decide() reach through the
    agent's own methods, up to act() and execute(): those are behind the policy."""
    methods = {
        node.name: node for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    seen: set[str] = set()
    todo = [name for name in ("observe", "reason", "decide") if name in methods]
    found: set[tuple[str, str]] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        for node in ast.walk(methods[name]):
            if not isinstance(node, ast.Call):
                continue
            outbound = _outbound_call(node)
            if outbound:
                found.add((name, outbound))
            func = node.func
            if (
                isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                and func.value.id == "self" and func.attr in methods and func.attr not in ("act", "execute")
            ):
                todo.append(func.attr)
    return found


def test_the_sweep_knows_everything_outside_act_that_goes_out_or_saves():
    """A publish, notification, approval or storage write reachable from observe(), reason()
    or decide() goes past the policy: a new one fails here until it's listed, with why it
    holds."""
    found = {
        (f"{package}/agent.py", method, call)
        for package in ("slo", "error_budget", "custom")
        for method, call in _reachable_outside_act(PACKAGE / "agents" / package / "agent.py")
    }
    assert found == NON_ACT_CALLS


def test_no_path_drops_what_decide_returned():
    """decide() stamps what it decided (a warning sent, an alert raised): a path that throws
    its actions away holds back the next real one, and its record. The reactive path did."""
    dropped = [
        f"{package}/agent.py:{node.lineno}"
        for package in ("slo", "error_budget", "custom")
        for node in ast.walk(ast.parse((PACKAGE / "agents" / package / "agent.py").read_text()))
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await)
        and isinstance(node.value.value, ast.Call)
        and getattr(node.value.value.func, "attr", "") == "decide"
    ]
    assert not dropped, dropped


def test_every_type_says_what_its_real_run_changes():
    for agent_id, (make, table) in AGENTS.items():
        swept = set(table) - {t for a, t in _ROUTINE_REPORTS if a == agent_id}
        changes, same = CHANGES_WHAT_IT_SEES[agent_id], SEES_THE_SAME[agent_id]
        assert not changes & same, f"{agent_id}: {sorted(changes & same)} in both"
        unclassified = sorted(swept - changes - same)
        assert not unclassified, f"{agent_id}: say what a real run of {unclassified} changes"
        assert changes | same <= swept, f"{agent_id}: {sorted((changes | same) - swept)} aren't swept"
        repeats = set(make().record_only_repeats)
        assert changes == repeats, (
            f"{agent_id}: a type whose real run changes what it sees needs record_only_repeats "
            f"(missing {sorted(changes - repeats)}, not such a type {sorted(repeats - changes)})"
        )


def _changing_cases() -> list:
    return [
        pytest.param(agent_id, action_type, id=f"{agent_id}/{action_type}")
        for agent_id, types in CHANGES_WHAT_IT_SEES.items()
        for action_type in sorted(types)
    ]


@pytest.mark.parametrize(("agent_id", "action_type"), _changing_cases())
async def test_deciding_it_run_after_run_records_it_once(spies, monkeypatch, agent_id, action_type):
    agent, table = _record_only_agent(agent_id)
    _spy_execute(agent, spies, monkeypatch)

    async def observe():
        return {"seen": str(len(spies.executed))}

    async def reason(observations):
        return {}

    async def decide(analysis):  # what the real agent decides once, every run
        return [AgentAction(id=str(ULID()), agent_id=agent_id, action_type=action_type,
                            description=f"Sweep {action_type}", params=table[action_type], tenant_id=get_tenant_id())]

    monkeypatch.setattr(agent, "observe", observe)
    monkeypatch.setattr(agent, "reason", reason)
    monkeypatch.setattr(agent, "decide", decide)
    for _ in range(3):
        agent._last_fingerprint_by_tenant.clear()
        await agent.run_cycle()

    _nothing_went_out(spies)
    await _one_skipped_row(agent_id, action_type, table[action_type])


def test_routine_reports_are_the_only_types_that_still_run():
    assert {(agent_id, report) for report, agent_id in RUNS_UNDER_RECORD_ONLY.items()} == _ROUTINE_REPORTS
    assert {t for _, t in _ROUTINE_REPORTS} <= set(SLO_ACTIONS) | set(ERROR_BUDGET_ACTIONS)


# ---------------------------------------------------------------------------
# Spies
# ---------------------------------------------------------------------------


@pytest.fixture
def spies(monkeypatch):
    """Everything an action does that a record-only action must not."""
    seen = SimpleNamespace(
        executed=[], handled=[], approvals=[], notifications=[], ws_events=[], agent_events=[], messages=[],
    )

    async def ask(**kwargs):
        seen.approvals.append(kwargs)
        return SimpleNamespace(id="approval-spy", ask_slo_id=None)  # an ApprovalRequest's, as the row of asking reads

    async def notify(**kwargs):
        seen.notifications.append(kwargs)

    async def publish(event_type, data=None, **kwargs):
        seen.ws_events.append(event_type)

    async def publish_event(event):
        seen.agent_events.append(event)
        return 0

    async def send(message):
        seen.messages.append(message)

    def handler_spy(action_type):
        async def handled(params, context, service):
            seen.handled.append(action_type)
            return {"success": True, "message": "ran"}
        return handled

    monkeypatch.setattr(approval_workflow, "create_request", ask)
    monkeypatch.setattr(notification_service, "send", notify)
    monkeypatch.setattr(event_bus, "publish", publish)
    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    monkeypatch.setattr(coordinator, "send", send)
    monkeypatch.setattr(gate, "_HANDLERS", {t: handler_spy(t) for t in gate._HANDLERS})
    return seen


def _spy_execute(agent, seen, monkeypatch) -> None:
    async def execute(action):
        seen.executed.append(action.action_type)
        action.status = "executed"
        return action

    monkeypatch.setattr(agent, "execute", execute)


def _nothing_went_out(seen) -> None:
    assert seen.executed == [] and seen.handled == [], "an action ran"
    assert seen.approvals == [], "an approval request was raised"
    assert seen.notifications == [], "a notification was sent"
    assert seen.ws_events == [] and seen.agent_events == [] and seen.messages == [], "an event went out"


def _memory(agent) -> dict[str, str]:
    memory = getattr(agent, "memory", None)
    if memory is None:
        return {}
    return {key: json.dumps(memory.get(key), sort_keys=True, default=str) for key in memory.all_keys}


# Memory an agent's loop rewrites every cycle whatever it did (checked by value instead).
_REWRITTEN_EVERY_CYCLE = {"custom-sweep": {"stats"}}


def _changed(before: dict[str, str], after: dict[str, str]) -> set[str]:
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)}


async def _one_skipped_row(
    agent_id: str, action_type: str, params: dict | None = None, service: str | None = None,
):
    """The one audit row an action only recorded leaves: outcome skipped, with the params
    (so the service and operation) a real run records."""
    entries = await audit_logger.list_entries(agent_id=agent_id)
    assert len(entries) == 1, f"expected one audit row, got {[(e.action_type, e.status) for e in entries]}"
    [entry] = entries
    assert (entry.action_type, entry.status, entry.outcome) == (action_type, "skipped", "skipped")
    assert entry.outcome_detail is None
    if params is not None:
        assert entry.input_data == json.loads(json.dumps(params, default=str))
        assert entry.service == (service or params.get("service"))
        assert entry.operation == params.get("operation")
    else:
        assert entry.service == service
    assert entry.output_data["result"] == RECORDED_ONLY_RESULT
    return entry


_ROUTINE_REPORTS = {("slo-agent", "generate_slo_report"), ("error-budget-agent", "generate_budget_report")}


def _cases(only_recorded: bool) -> list:
    return [
        pytest.param(agent_id, action_type, id=f"{agent_id}/{action_type}")
        for agent_id, (_, table) in AGENTS.items()
        for action_type in table
        if ((agent_id, action_type) not in _ROUTINE_REPORTS) == only_recorded
    ]


def _record_only_agent(agent_id: str):
    make, table = AGENTS[agent_id]
    agent = make()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="record-only")
    return agent, table


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["loop", "act"])
@pytest.mark.parametrize(("agent_id", "action_type"), _cases(only_recorded=True))
async def test_record_only_runs_nothing(spies, monkeypatch, agent_id, action_type, path):
    agent, table = _record_only_agent(agent_id)
    _spy_execute(agent, spies, monkeypatch)
    params = table[action_type]
    action = AgentAction(id=f"a-{action_type}", agent_id=agent_id, action_type=action_type,
                         description=f"Sweep {action_type}", params=params, tenant_id=get_tenant_id())
    memory = getattr(agent, "memory", None)
    if memory is not None:
        await memory.ensure_loaded()
    before = _memory(agent)
    frozen = await _frozen_for(agent_id, action_type) if action_type == "override_deployment_freeze" else []

    if path == "loop":
        async def observe():
            return {"seen": 1}

        async def reason(observations):
            return {}

        async def decide(analysis):
            return [action]

        monkeypatch.setattr(agent, "observe", observe)
        monkeypatch.setattr(agent, "reason", reason)
        monkeypatch.setattr(agent, "decide", decide)
        assert await agent.run_cycle() == []  # nothing for the scheduler to announce or audit
    else:
        result = await agent.act(action)
        assert (result.status, result.result) == ("skipped", RECORDED_ONLY_RESULT)

    _nothing_went_out(spies)
    entry = await _one_skipped_row(agent_id, action_type, params)
    assert entry.agent_id == agent_id and entry.actor_kind == "agent"
    changed = _changed(before, _memory(agent)) - _REWRITTEN_EVERY_CYCLE.get(agent_id, set())
    assert all(key.startswith(agent_base.WOULD_HAVE_PREFIX) for key in changed), (
        f"record-only changed agent memory: {sorted(changed)}"
    )
    assert agent.recent_actions_for_tenant() == []
    assert await approval_workflow.list_all() == []
    assert await storage.list_active_deploy_freezes() == frozen
    assert await storage.list_slo_proposals("pending") == []
    if isinstance(agent, CustomAgent):
        assert agent._fire_counts == {}
        assert (agent.memory.get("stats") or {}).get("total_rule_fires", 0) == 0


@pytest.mark.parametrize(("agent_id", "action_type"), _cases(only_recorded=False))
async def test_routine_reports_still_run_under_record_only(spies, monkeypatch, agent_id, action_type):
    agent, table = _record_only_agent(agent_id)
    _spy_execute(agent, spies, monkeypatch)
    action = AgentAction(id=f"a-{action_type}", agent_id=agent_id, action_type=action_type,
                         description=f"Sweep {action_type}", params=table[action_type], tenant_id=get_tenant_id())

    result = await agent.act(action)

    assert result.status == "executed" and spies.executed == [action_type]
    assert spies.approvals == []
    assert [e for e in await audit_logger.list_entries(agent_id=agent_id) if e.status == "skipped"] == []


@pytest.mark.parametrize(("agent_id", "tool_name"), list(GATE_TOOLS))
async def test_record_only_through_the_action_gate_runs_nothing(spies, agent_id, tool_name):
    await storage.save_agent_settings(get_tenant_id(), agent_id, AgentConfig(policy="record-only"), "sweep")
    tool = next(t for t in _TOOLS[agent_id]() if t.name == tool_name)
    sample = GATE_TOOLS[(agent_id, tool_name)]
    await _frozen_for(agent_id, tool_name)

    out = await tool.handler(tool.input_schema(**sample), ToolCallContext(tenant_id=get_tenant_id()))

    assert (out.executed, out.recorded_only, out.proposal) == (False, True, {})
    assert out.message == RECORDED_ONLY_RESULT
    _nothing_went_out(spies)
    entry = await _one_skipped_row(agent_id, _tool_action_type(agent_id, tool_name), service=sample["service"])
    assert entry.input_data["service"] == sample["service"]
    assert entry.output_data["action_id"] == out.action_id
    assert await approval_workflow.list_all() == []


# ---------------------------------------------------------------------------
# Refused by policy: denied or rate-limited, nothing runs and nobody is asked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("agent_id", "tool_name"), list(GATE_TOOLS))
async def test_every_write_tool_its_policy_denies_fails_and_changes_nothing(spies, monkeypatch, agent_id, tool_name):
    """Under a policy that would ask a person, a DENY for the tool's action type refuses it: call_tool answers
    "Denied by policy", nothing runs, nobody is asked, nothing changes, and its one row says it was denied."""
    from agenttel_server.agents.capabilities import capability_registry
    from agenttel_server.platform.policy import PolicyDecision, policy_engine

    await storage.save_agent_settings(get_tenant_id(), agent_id, AgentConfig(policy="require-approval"), "sweep")
    action_type = _tool_action_type(agent_id, tool_name)
    monkeypatch.setitem(policy_engine._overrides, action_type, PolicyDecision.DENY)
    frozen = await _frozen_for(agent_id, tool_name)
    slos = await storage.list_slos()
    tools_before = capability_registry.get_tools(agent_id=agent_id)
    capability_registry.register_tools(agent_id, _TOOLS[agent_id]())
    try:
        result = await capability_registry.call_tool(
            agent_id, tool_name, GATE_TOOLS[(agent_id, tool_name)], ToolCallContext(tenant_id=get_tenant_id()),
        )
    finally:
        capability_registry.register_tools(agent_id, tools_before)

    assert (result.success, result.error and result.error.message) == (False, "Denied by policy")
    _nothing_went_out(spies)
    assert await approval_workflow.list_all() == []
    assert (await storage.list_active_deploy_freezes(), await storage.list_slos()) == (frozen, slos)
    [entry] = await audit_logger.list_entries(agent_id=agent_id)
    assert (entry.action_type, entry.status, entry.outcome_detail) == (action_type, "denied", "Denied by policy")


def _rate_limit_full(agent_id: str, monkeypatch) -> None:
    """The policy engine singleton's sliding-window limit is full for ``agent_id``; put back after the test."""
    from agenttel_server.platform.policy import policy_engine

    monkeypatch.setattr(policy_engine, "_sliding_rate_limiter", policy_engine._sliding_rate_limiter)
    policy_engine.set_rate_limit(1, 3600)
    policy_engine._sliding_rate_limiter.record(agent_id)


@pytest.mark.parametrize(("agent_id", "action_type"), _cases(only_recorded=True) + _cases(only_recorded=False))
async def test_an_agents_rate_limited_action_is_denied_like_a_denied_one(spies, monkeypatch, agent_id, action_type):
    """Each core agent's act() treats a rate-limited action as a denied one: nothing runs, nobody is asked, nothing
    goes out, the action comes back denied, and it leaves one row, denied."""
    make, table = AGENTS[agent_id]
    agent = make()
    agent.config = AgentConfig(policy="auto-approve")
    _spy_execute(agent, spies, monkeypatch)
    action = AgentAction(id=f"a-{action_type}", agent_id=agent_id, action_type=action_type,
                         description=f"Sweep {action_type}", params=table[action_type], tenant_id=get_tenant_id())
    frozen = await _frozen_for(agent_id, action_type) if action_type == "override_deployment_freeze" else []
    _rate_limit_full(agent_id, monkeypatch)

    result = await agent.act(action)

    assert result.status == "denied"
    _nothing_went_out(spies)
    assert await approval_workflow.list_all() == []
    assert await storage.list_active_deploy_freezes() == frozen
    entries = await audit_logger.list_entries(agent_id=agent_id)
    assert [(e.action_type, e.status, e.outcome_detail) for e in entries] == [(action_type, "denied", "Denied by policy")]


# ---------------------------------------------------------------------------
# Controls: under a policy that acts, the same actions are seen by the same spies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("agent_id", "action_type"), _cases(only_recorded=True))
async def test_the_spies_see_an_agent_that_acts(spies, monkeypatch, agent_id, action_type):
    make, table = AGENTS[agent_id]
    agent = make()
    agent.config = AgentConfig(policy="auto-approve")
    _spy_execute(agent, spies, monkeypatch)
    action = AgentAction(id=f"a-{action_type}", agent_id=agent_id, action_type=action_type,
                         description=f"Sweep {action_type}", params=table[action_type], tenant_id=get_tenant_id())
    if action_type == "override_deployment_freeze":
        await _frozen_for(agent_id, action_type)

    await agent.act(action)

    assert spies.executed or spies.approvals or spies.notifications or spies.ws_events
    assert [e for e in await audit_logger.list_entries(agent_id=agent_id) if e.outcome == "skipped"] == []


@pytest.mark.parametrize(("agent_id", "tool_name"), list(GATE_TOOLS))
async def test_the_spies_see_the_gate_act(spies, agent_id, tool_name):
    await storage.save_agent_settings(get_tenant_id(), agent_id, AgentConfig(policy="require-approval"), "sweep")
    tool = next(t for t in _TOOLS[agent_id]() if t.name == tool_name)
    await _frozen_for(agent_id, tool_name)

    out = await tool.handler(tool.input_schema(**GATE_TOOLS[(agent_id, tool_name)]),
                             ToolCallContext(tenant_id=get_tenant_id()))

    assert not out.recorded_only
    assert spies.handled or spies.approvals


@pytest.mark.parametrize("agent_id", list(AGENTS))
async def test_the_real_observe_of_every_agent_sends_nothing_under_record_only(spies, agent_id):
    make, _ = AGENTS[agent_id]
    agent = make()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="record-only")
    memory = getattr(agent, "memory", None)
    if memory is not None:
        await memory.ensure_loaded()
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name="checkout", tier="critical", first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name="POST /pay", service_name="checkout", last_seen=now))
    await storage.record_metrics("checkout", "POST /pay", {"error_rate": 0.5, "throughput_rpm": 500.0})
    await storage.save_slo(SloDefinition(
        id=f"slo-{ULID()}", name="Pay", service_name="checkout", operation_name="POST /pay",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=30,
    ))

    await agent.observe()

    _nothing_went_out(spies)
    assert {e.outcome for e in await audit_logger.list_entries(agent_id=agent_id)} <= {"skipped"}
