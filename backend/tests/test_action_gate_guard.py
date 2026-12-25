"""Every agent's act() goes through the one gate (platform/actions.py gate_action).

A scan, as tests/test_tenant_isolation_sweep.py sweeps routes: a new agent whose act() runs an
action itself, asks for approval itself or evaluates policy itself fails here, and so does one that
forgets ``audits_own_actions`` (the gate writes each action's row, so the scheduler mustn't write
a second). Nothing else in the agents evaluates policy: the gate is its one caller.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

AGENTS = Path(__file__).resolve().parents[1] / "agenttel_server" / "agents"

# What only the gate does: an act() that calls one of these does it beside the gate.
_GATE_ONLY = {
    ("self", "execute"),
    ("self", "record_only"),
    ("policy_engine", "evaluate"),
    ("policy_engine", "evaluate_full"),
    ("approval_workflow", "create_request"),
    ("audit_logger", "log_action"),
}


def _calls(node: ast.AST) -> Iterable[ast.Call]:
    return (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _is_gate(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name) and func.id == "gate_action":
        return True
    if isinstance(func, ast.Attribute) and func.attr == "gate_action":
        return True
    # super().act(...): the parent's act(), which the scan checks in its own class
    return (
        isinstance(func, ast.Attribute) and func.attr == "act" and isinstance(func.value, ast.Call)
        and isinstance(func.value.func, ast.Name) and func.value.func.id == "super"
    )


def _owner_and_name(call: ast.Call) -> tuple[str, str] | None:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return func.value.id, func.attr
    return None


def _audits_own(cls: ast.ClassDef) -> bool:
    for stmt in cls.body:
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if isinstance(stmt, ast.AnnAssign) else []
        value = getattr(stmt, "value", None)
        if any(isinstance(t, ast.Name) and t.id == "audits_own_actions" for t in targets):
            return isinstance(value, ast.Constant) and value.value is True
    return False


def acts_off_the_gate(source: str, where: str) -> list[str]:
    """What's wrong with each act() in ``source``: one that doesn't go through the gate, does what only
    the gate does, or whose class doesn't say it audits its own actions."""
    problems: list[str] = []
    for cls in (n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.ClassDef)):
        for method in cls.body:
            if not (isinstance(method, ast.AsyncFunctionDef) and method.name == "act"):
                continue
            if any(getattr(d, "id", getattr(d, "attr", "")) == "abstractmethod" for d in method.decorator_list):
                continue  # BaseAgent's: each agent's own is scanned
            at = f"{where}:{method.lineno} {cls.name}.act"
            calls = list(_calls(method))
            if not any(_is_gate(c) for c in calls):
                problems.append(f"{at} doesn't go through gate_action")
            for call in calls:
                pair = _owner_and_name(call)
                if pair in _GATE_ONLY:
                    problems.append(f"{at} calls {pair[0]}.{pair[1]} itself")
            if not _audits_own(cls):
                problems.append(f"{at}: {cls.name} doesn't set audits_own_actions = True")
    return problems


def policy_evaluated_outside_the_gate(source: str, where: str) -> list[str]:
    return [
        f"{where}:{call.lineno}"
        for call in _calls(ast.parse(source))
        if _owner_and_name(call) in {("policy_engine", "evaluate"), ("policy_engine", "evaluate_full")}
    ]


def sweep(root: Path, *, allowed_evaluations: set[str] = frozenset()) -> list[str]:
    """Every problem under ``root``: act() off the gate, and policy evaluated anywhere but the gate, except
    files in ``allowed_evaluations`` (paths relative to ``root``), each with a reason where it's listed."""
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        source = path.read_text()
        problems += acts_off_the_gate(source, rel)
        if rel not in allowed_evaluations:
            problems += [f"{p} evaluates policy outside the gate" for p in policy_evaluated_outside_the_gate(source, rel)]
    return problems


def test_every_core_agents_act_goes_through_the_gate():
    assert sweep(AGENTS) == []


def test_the_sweep_finds_every_built_in_agents_act():
    """It sees the agents it guards: a scan that found nothing would pass for nothing."""
    found = {
        path.relative_to(AGENTS).as_posix()
        for path in AGENTS.rglob("*.py")
        if "async def act(" in path.read_text()
    }
    assert {"slo/agent.py", "error_budget/agent.py", "custom/agent.py"} <= found


_OFF_THE_GATE = '''
class NewAgent(BaseAgent):
    async def act(self, action):
        decision = policy_engine.evaluate(action, self.config.policy)
        if decision == PolicyDecision.AUTO_APPROVE:
            return await self.execute(action)
        return action
'''

_ON_THE_GATE = '''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        return await gate_action(self, action, run=self._run)
'''


def test_a_new_agent_whose_act_runs_without_the_gate_fails_the_sweep():
    problems = acts_off_the_gate(_OFF_THE_GATE, "new/agent.py")
    assert any("doesn't go through gate_action" in p for p in problems)
    assert any("calls self.execute itself" in p for p in problems)
    assert any("calls policy_engine.evaluate itself" in p for p in problems)
    assert any("audits_own_actions" in p for p in problems)
    assert policy_evaluated_outside_the_gate(_OFF_THE_GATE, "new/agent.py") == ["new/agent.py:4"]


def test_a_new_agent_on_the_gate_passes():
    assert acts_off_the_gate(_ON_THE_GATE, "new/agent.py") == []
