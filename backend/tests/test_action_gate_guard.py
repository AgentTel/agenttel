"""Every agent's act() goes through the one gate (platform/actions.py gate_action), on every path.

A scan, as tests/test_tenant_isolation_sweep.py sweeps routes. In each agent's act():

    each return ──▶ the gate's answer (await gate_action(...), or super().act(...)), or the action as it came
    what only the gate does ──▶ never there, called or not, by any name:
        running it (self.execute, self.record_only, self._exec*/_execute*, a handler module's act_/exec_/execute_,
        a method the class hands the gate as run=, platform/actions' runners), asking (approval_workflow.create_request),
        auditing (audit_logger.log_action) or evaluating policy (policy_engine.evaluate[_full])
      ... followed through imports (``from x import policy_engine as pe``, ``import x.policy as p``), the module's
      and the class's own names for them, ``getattr(x, "name")``, local names and lambdas
      ... and reached as the agent's by another way: super().execute, type(self).execute, BaseAgent.execute(self, …)
    a helper act() reaches ──▶ scanned the same, as deep as it goes: a method of the class it calls or names
        (what it hands the gate as before_ask= too, which runs before policy), and a function of the module it
        hands the agent to (``helper(self, action)``, whose parameter is the agent there)
    the gate's run= ──▶ the one place a runner may be named: it runs once policy lets it. Only a runner named
        (run=self._fire) or called by a lambda (run=lambda a: self._fire(a, extra)) is let through; anything else
        handed as run= (a partial, a call, the lambda's own arguments) is scanned as act() is, and a lambda whose
        callee is indexed or called (run=lambda a: self.runners[0](a)) is off the gate, as is a runner handed directly
        that way (run=self.runners[0], run=self.by_type.get(t)): what it runs isn't known
    no exceptions ──▶ what runs before policy (a before_policy= or before_ask= check) runs nothing, asks nobody and
        writes no row: it returns what the gate should write (RefusedBeforePolicy), and the gate writes it

This is the early warning. What holds at run time is the gate's own check (platform/gate_scope.py): running an
action, asking a person or writing an action's row outside the gate refuses, whatever route reached it, so this
scan doesn't chase every route (a function imported from another module, a bound or partial execute).

A class whose act() is scanned says ``audits_own_actions = True`` (the gate writes each action's row, so the
scheduler mustn't write a second). Nothing else in the agents evaluates policy: the gate is its one caller.
``BYPASSES`` below are the ways round it this must catch.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

AGENTS = Path(__file__).resolve().parents[1] / "agenttel_server" / "agents"

# What only the gate does, by the end of the name it's reached by (resolved through imports and aliases)
_GATE_ONLY_SUFFIXES = (
    "policy_engine.evaluate", "policy_engine.evaluate_full", "PolicyEngine().evaluate", "PolicyEngine().evaluate_full",
    "approval_workflow.create_request", "audit_logger.log_action",
    "run_action", "_execute_action", "execute_or_propose", "record_action_only",
)
_POLICY_SUFFIXES = _GATE_ONLY_SUFFIXES[:4]
# The agent's own ways of running an action
_SELF_RUNNERS = ("self.execute", "self.record_only")
_SELF_RUNNER_PREFIXES = ("self._exec", "self._execute", "self.execute_")
_HANDLER_PREFIXES = ("act_", "exec_", "execute_")
_RUNNER_HOOKS = {"run"}
_DYNAMIC = "<getattr>"

def _ends_with(name: str, suffix: str) -> bool:
    return name == suffix or name.endswith("." + suffix)


class _Names:
    """What a name in a module stands for: its imports, its own top-level names, a class's names, and act()'s locals."""

    def __init__(self, tree: ast.Module) -> None:
        self.imports: dict[str, str] = {}
        self.handlers: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = ("." * node.level) + (node.module or "")
                for alias in node.names:
                    self.imports[alias.asname or alias.name] = f"{module}.{alias.name}"
                    if module.endswith("handlers") and alias.name.startswith(_HANDLER_PREFIXES):
                        self.handlers.add(alias.asname or alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.imports[alias.asname or alias.name.split(".")[0]] = alias.name if alias.asname else alias.name.split(".")[0]
        self.module: dict[str, ast.expr] = {}
        self.functions: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for stmt in tree.body:
            for target, value in _assignments(stmt):
                self.module[target] = value
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.functions[stmt.name] = stmt

    def name(self, expr: ast.AST, scope: dict[str, str], depth: int = 0) -> str | None:
        """The dotted name ``expr`` stands for, or None when it isn't one."""
        if depth > 20:
            return None
        if isinstance(expr, ast.Name):
            if expr.id in scope:
                return scope[expr.id]
            if expr.id in self.handlers:
                return f"handlers.{expr.id}"
            if expr.id in self.module:
                return self.name(self.module[expr.id], {}, depth + 1) or expr.id
            return self.imports.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            owner = self.name(expr.value, scope, depth + 1)
            return f"{owner}.{expr.attr}" if owner else None
        if isinstance(expr, ast.Call):
            func = expr.func
            if isinstance(func, ast.Name) and func.id == "getattr" and len(expr.args) >= 2:
                owner = self.name(expr.args[0], scope, depth + 1)
                attr = expr.args[1]
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str) and owner:
                    return f"{owner}.{attr.value}"
                return _DYNAMIC
            inner = self.name(func, scope, depth + 1)
            return f"{inner}()" if inner else None
        if isinstance(expr, ast.Await):
            return self.name(expr.value, scope, depth + 1)
        return None


def _assignments(stmt: ast.stmt) -> Iterator[tuple[str, ast.expr]]:
    if isinstance(stmt, ast.Assign) and stmt.value is not None:
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                yield target.id, stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and isinstance(stmt.target, ast.Name):
        yield stmt.target.id, stmt.value


def _is_gate_name(name: str | None) -> bool:
    return name is not None and (_ends_with(name, "gate_action") or name == "super().act")


def _gate_calls(node: ast.AST, names: _Names, scope: dict[str, str]) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call) and _is_gate_name(names.name(n.func, scope))]


class _Class:
    def __init__(self, cls: ast.ClassDef, names: _Names) -> None:
        self.cls = cls
        self.names = names
        self.methods = {
            m.name: m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        # The class's own names: ``go = execute`` makes self.go self.execute
        self.aliases: dict[str, str] = {}
        for stmt in cls.body:
            for target, value in _assignments(stmt):
                if isinstance(value, ast.Name):  # its own method or one it inherits
                    self.aliases[f"self.{target}"] = f"self.{value.id}"
        # What it hands the gate as run=: its runners, which only the gate may call
        self.runners: set[str] = set()
        for method in self.methods.values():
            for call in _gate_calls(method, names, {}):
                for kw in call.keywords:
                    if kw.arg == "run":
                        # A lambda's runner is the function it calls (run=lambda a: self._fire(a, now=True))
                        value = kw.value
                        if isinstance(value, ast.Lambda) and isinstance(value.body, ast.Call):
                            value = value.body.func
                        runner = self.resolve(names.name(value, {}))
                        if runner:
                            self.runners.add(runner)

    def resolve(self, name: str | None) -> str | None:
        name = _as_the_agent(name)
        seen = 0
        while name in self.aliases and seen < 10:
            name, seen = self.aliases[name], seen + 1
        return name

    def gate_only(self, name: str | None) -> bool:
        name = self.resolve(name)
        if name is None:
            return False
        if name == _DYNAMIC or name.startswith("handlers."):
            return True
        if name in _SELF_RUNNERS or name in self.runners or name.startswith(_SELF_RUNNER_PREFIXES):
            return True
        return any(_ends_with(name, suffix) for suffix in _GATE_ONLY_SUFFIXES)


def _as_the_agent(name: str | None) -> str | None:
    """The agent's own, however it's reached: ``super().execute`` and ``type(self).execute`` are ``self.execute``
    (``super().act`` stays the gate's: the parent's act(), which the scan checks in its own class)."""
    if name is None or name == "super().act":
        return name
    for prefix in ("super().", "type()."):
        if name.startswith(prefix):
            return "self." + name.removeprefix(prefix)
    return name


def _hooks(node: ast.AST, names: _Names, scope: dict[str, str]) -> set[int]:
    """The ids of the runner handed to the gate as its run=, the one place a runner may be named: a name or a
    dotted chain of them (``run=self._fire``), or one a lambda calls (``run=lambda a: self._fire(a)``), not that
    call's arguments. Anything else handed as run= is scanned, a callee indexed or called (``self.runners[0]``,
    ``self.pick()``) too."""
    hooked: set[int] = set()
    for call in _gate_calls(node, names, scope):
        for kw in call.keywords:
            if kw.arg not in _RUNNER_HOOKS:
                continue
            runner = kw.value
            if isinstance(runner, ast.Lambda) and isinstance(runner.body, ast.Call) and _plain(runner.body.func):
                hooked |= {id(runner), id(runner.body)} | {id(sub) for sub in ast.walk(runner.body.func)}
            elif _plain(runner):
                hooked |= {id(sub) for sub in ast.walk(runner)}
    return hooked


def _picked_runners(node: ast.AST, names: _Names, scope: dict[str, str]) -> Iterator[ast.expr]:
    """Each runner handed as run= that's picked as it runs, not named: indexed or called, handed directly
    (``run=self.runners[0]``, ``run=self.by_type.get(t)``) or as a lambda's callee (``lambda a: self.runners[0](a)``).
    A lambda calling anything else is scanned as act() is (_hooks)."""
    for call in _gate_calls(node, names, scope):
        for kw in call.keywords:
            runner = kw.value
            if kw.arg not in _RUNNER_HOOKS:
                continue
            if isinstance(runner, ast.Lambda):
                if isinstance(runner.body, ast.Call) and not _plain(runner.body.func):
                    yield runner
            elif isinstance(runner, (ast.Subscript, ast.Call)) or (isinstance(runner, ast.Attribute) and not _plain(runner)):
                yield runner


def _plain(node: ast.AST) -> bool:
    """A name or a dotted chain of them (``self._fire``, ``handlers.fire``): nothing indexed or called in it."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return isinstance(node, ast.Name)


def _takes_the_agent(call: ast.Call, scope: dict[str, str]) -> bool:
    return any(isinstance(arg, ast.Name) and scope.get(arg.id, arg.id) == "self" for arg in call.args)


def _called_as_the_agent(call: ast.Call, scope: dict[str, str]) -> str | None:
    """``BaseAgent.execute(self, action)``: the agent's method, called through its class."""
    func = call.func
    if (
        isinstance(func, ast.Attribute) and call.args and isinstance(call.args[0], ast.Name)
        and scope.get(call.args[0].id, call.args[0].id) == "self"
        and not (isinstance(func.value, ast.Name) and scope.get(func.value.id, func.value.id) == "self")
    ):
        return f"self.{func.attr}"
    return None


def _locals(function: ast.AST, names: _Names, base: dict[str, str] | None = None) -> dict[str, str]:
    """act()'s own names for things: ``run = self.execute``. ``base``: the names it has from its caller (a module
    function's parameter that is the agent)."""
    scope: dict[str, str] = dict(base or {})
    for node in ast.walk(function):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target, value in _assignments(node):
                resolved = names.name(value, scope)
                if resolved:
                    scope[target] = resolved
        elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            resolved = names.name(node.value, scope)
            if resolved:
                scope[node.target.id] = resolved
    return scope


def _gate_only_uses(
    function: ast.AST, owner: _Class, at: str, seen: set[str], *, base: dict[str, str] | None = None, current: str = "act",
) -> list[str]:
    """What only the gate does, used in ``function`` or a helper it reaches."""
    names = owner.names
    scope = _locals(function, names, base)
    hooks = _hooks(function, names, scope)
    problems = [f"{at} hands the gate a runner it picks as it runs" for _ in _picked_runners(function, names, scope)]
    for node in ast.walk(function):
        if id(node) in hooks or not isinstance(node, (ast.Name, ast.Attribute, ast.Call)):
            continue
        if isinstance(node, ast.Call):
            through_class = _called_as_the_agent(node, scope)
            if through_class and owner.gate_only(through_class):
                problems.append(f"{at} uses {through_class} itself")
            if not (isinstance(node.func, ast.Name) and node.func.id == "getattr"):
                continue
        name = owner.resolve(names.name(node, scope))
        if owner.gate_only(name) and not _inside_reported(node, function, owner, scope, hooks):
            problems.append(f"{at} uses {name} itself")
    # Helpers it reaches: as deep as they go
    for node in ast.walk(function):
        if id(node) in hooks:
            continue
        if isinstance(node, ast.Call):
            target = names.name(node.func, scope)
            if isinstance(node.func, ast.Name) and node.func.id in names.functions and _takes_the_agent(node, scope):
                helper = names.functions[node.func.id]
                key = f"module:{helper.name}"
                if key in seen:
                    continue
                seen.add(key)
                as_agent = {
                    param.arg: "self" for arg, param in zip(node.args, helper.args.args)
                    if isinstance(arg, ast.Name) and scope.get(arg.id, arg.id) == "self"
                }
                problems += _gate_only_uses(helper, owner, f"{at} -> {helper.name}", seen, base=as_agent, current=helper.name)
                continue
            name = owner.resolve(_called_as_the_agent(node, scope) or target)
        elif isinstance(node, ast.Attribute):
            name = owner.resolve(names.name(node, scope))  # a method named, not called: before_ask=, a callback
        else:
            continue
        if not name or not name.startswith("self."):
            continue
        helper_name = name.removeprefix("self.")
        if helper_name in seen or helper_name not in owner.methods:
            continue
        seen.add(helper_name)
        problems += _gate_only_uses(
            owner.methods[helper_name], owner, f"{at} -> {helper_name}", seen, current=helper_name,
        )
    return sorted(set(problems))


def _inside_reported(node: ast.AST, function: ast.AST, owner: _Class, scope: dict[str, str], hooks: set[int]) -> bool:
    """Whether a name already reported as a whole holds this node (``policy_engine`` within ``policy_engine.evaluate``)."""
    for parent in ast.walk(function):
        if (
            isinstance(parent, ast.Attribute) and parent.value is node and id(parent) not in hooks
            and owner.gate_only(owner.resolve(owner.names.name(parent, scope)))
        ):
            return True
    return False


def _returns(function: ast.AST) -> Iterator[ast.Return]:
    """act()'s own returns, not those of a function defined inside it."""
    stack = list(ast.iter_child_nodes(function))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Return):
            yield node
        stack.extend(ast.iter_child_nodes(node))


def _off_the_gate_returns(method: ast.AsyncFunctionDef, owner: _Class, at: str) -> list[str]:
    names = owner.names
    scope = _locals(method, names)
    problems: list[str] = []
    for ret in _returns(method):
        value = ret.value
        if value is None or isinstance(value, (ast.Name, ast.Constant)):
            continue  # the action as it came, or nothing
        call = value.value if isinstance(value, ast.Await) else value
        if isinstance(call, ast.Call) and _is_gate_name(names.name(call.func, scope)):
            continue
        problems.append(f"{at}:{ret.lineno} returns something other than the gate's answer")
    return problems


def _audits_own(cls: ast.ClassDef) -> bool:
    for stmt in cls.body:
        for target, value in _assignments(stmt):
            if target == "audits_own_actions":
                return isinstance(value, ast.Constant) and value.value is True
    return False


def acts_off_the_gate(source: str, where: str) -> list[str]:
    """What's wrong with each act() in ``source``: a path that doesn't go through the gate, anything only the gate
    does, there or in a helper it calls, or a class that doesn't say it audits its own actions."""
    tree = ast.parse(source)
    names = _Names(tree)
    problems: list[str] = []
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        owner = _Class(cls, names)
        for method in cls.body:
            if not (isinstance(method, ast.AsyncFunctionDef) and method.name == "act"):
                continue
            if any(getattr(d, "id", getattr(d, "attr", "")) == "abstractmethod" for d in method.decorator_list):
                continue  # BaseAgent's: each agent's own is scanned
            at = f"{where}:{method.lineno} {cls.name}.act"
            if not _gate_calls(method, names, _locals(method, names)):
                problems.append(f"{at} doesn't go through gate_action")
            problems += _off_the_gate_returns(method, owner, at)
            problems += _gate_only_uses(method, owner, at, {"act"})
            if not _audits_own(cls):
                problems.append(f"{at}: {cls.name} doesn't set audits_own_actions = True")
    return problems


def policy_evaluated_outside_the_gate(source: str, where: str) -> list[str]:
    """Each place a module names the policy engine's evaluate, by any name: only the gate may."""
    tree = ast.parse(source)
    names = _Names(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            name = names.name(node, {})
            if name and any(_ends_with(name, suffix) for suffix in _POLICY_SUFFIXES):
                found.append(f"{where}:{node.lineno}")
    return sorted(set(found), key=lambda at: int(at.rsplit(":", 1)[1]))


def sweep(root: Path, *, allowed_evaluations: Iterable[str] = frozenset()) -> list[str]:
    """Every problem under ``root``: act() off the gate, and policy evaluated anywhere but the gate, except
    files in ``allowed_evaluations`` (paths relative to ``root``), each with a reason where it's listed."""
    allowed = set(allowed_evaluations)
    problems: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        source = path.read_text()
        problems += acts_off_the_gate(source, rel)
        if rel not in allowed:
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


_HEAD = '''
from agenttel_server.platform.actions import gate_action
from agenttel_server.platform.policy import policy_engine
'''

_ON_THE_GATE = _HEAD + '''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        asked = await self._read(action)
        if asked is None:
            return action
        return await gate_action(self, action, run=self._fire, before_ask=self._stamp)

    async def _read(self, action):
        return await storage.read(action.id)

    async def _fire(self, action):
        await audit_logger.log_action(agent_id=self.id)
        return action

    async def _stamp(self, action):
        return None
'''

# Ways round the gate the scan must catch, each with what it must say.
BYPASSES = {
    "no gate at all": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        return await self.execute(action)
''', ["doesn't go through gate_action", "uses self.execute itself"]),
    "a branch that runs it beside the gate": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        if action.params.get("urgent"):
            await self.execute(action)
            return action
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "a return of something else": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        if action.params.get("urgent"):
            return await self.helper(action)
        return await gate_action(self, action)
''', ["returns something other than the gate's answer"]),
    "the policy engine imported by another name": ('''
from agenttel_server.platform.policy import policy_engine as pe

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        if pe.evaluate(action, "auto-approve") == "auto-approve":
            pass
        return await gate_action(self, action)
''', ["uses agenttel_server.platform.policy.policy_engine.evaluate itself"]),
    "a module imported whole": ('''
import agenttel_server.platform.approval as appr

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await appr.approval_workflow.create_request(agent_id=self.id)
        return await gate_action(self, action)
''', ["uses agenttel_server.platform.approval.approval_workflow.create_request itself"]),
    "a module-level name for it": ('''
from agenttel_server.platform.audit import audit_logger
write_row = audit_logger.log_action

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await write_row(agent_id=self.id)
        return await gate_action(self, action)
''', ["uses agenttel_server.platform.audit.audit_logger.log_action itself"]),
    "a local name for it": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        go = self.execute
        await go(action)
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "getattr": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await getattr(self, "exe" + "cute")(action)
        return await gate_action(self, action)
''', ["uses <getattr> itself"]),
    "a class-level name for it": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True
    go = execute

    async def act(self, action):
        await self.go(action)
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "its runner called directly": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        if action.params.get("urgent"):
            await self._fire(action)
            return action
        return await gate_action(self, action, run=self._fire)

    async def _fire(self, action):
        return action
''', ["uses self._fire itself"]),
    "a helper that writes the row": ('''
from agenttel_server.platform.audit import audit_logger

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await self._note(action)
        return await gate_action(self, action)

    async def _note(self, action):
        await self._deeper(action)

    async def _deeper(self, action):
        await audit_logger.log_action(agent_id=self.id)
''', ["act -> _note -> _deeper uses agenttel_server.platform.audit.audit_logger.log_action itself"]),
    "a lambda": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        later = lambda: self.record_only(action)
        await later()
        return await gate_action(self, action)
''', ["uses self.record_only itself"]),
    "a handler module's runner": ('''
from agenttel_server.agents.slo.handlers import execute_burn_rate_alert as fire

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await fire(action)
        return await gate_action(self, action)
''', ["uses handlers.fire itself"]),
    "the gate's runners": ('''
from agenttel_server.platform import actions

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await actions.run_action(action)
        return await gate_action(self, action)
''', ["uses agenttel_server.platform.actions.run_action itself"]),
    "before_ask that runs it": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        return await gate_action(self, action, before_ask=self._first)

    async def _first(self, action):
        await self.execute(action)
''', ["act -> _first uses self.execute itself"]),
    "super().execute": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await super().execute(action)
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "the base class's execute, handed the agent": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await BaseAgent.execute(self, action)
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "type(self).execute": ('''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await type(self).execute(self, action)
        return await gate_action(self, action)
''', ["uses self.execute itself"]),
    "a module function handed the agent": ('''
async def _go(agent, action):
    await agent.execute(action)


class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await _go(self, action)
        return await gate_action(self, action)
''', ["act -> _go uses self.execute itself"]),
    "a module function that asks": ('''
from agenttel_server.platform.approval import approval_workflow


async def _ask(action, agent):
    await approval_workflow.create_request(agent_id=agent.id)


class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await _ask(action, self)
        return await gate_action(self, action)
''', ["act -> _ask uses agenttel_server.platform.approval.approval_workflow.create_request itself"]),
    "no audits_own_actions": ('''
class NewAgent(BaseAgent):
    async def act(self, action):
        return await gate_action(self, action)
''', ["doesn't set audits_own_actions = True"]),
}


def test_a_new_agent_on_the_gate_passes():
    assert acts_off_the_gate(_ON_THE_GATE, "new/agent.py") == []


@pytest.mark.parametrize("way", sorted(BYPASSES))
def test_each_way_round_the_gate_fails_the_sweep(way):
    source, said = BYPASSES[way]
    problems = acts_off_the_gate(_HEAD + source, "new/agent.py")
    for words in said:
        assert any(words in p for p in problems), (way, problems)


@pytest.mark.parametrize("source", [
    "from agenttel_server.platform.policy import policy_engine as pe\nx = pe.evaluate\n",
    "import agenttel_server.platform.policy as p\np.policy_engine.evaluate_full(a, 'x')\n",
    "from agenttel_server.platform import policy\npolicy.policy_engine.evaluate(a, 'x')\n",
])
def test_policy_evaluated_by_any_name_is_found(source):
    assert policy_evaluated_outside_the_gate(source, "m.py") == ["m.py:2"]


@pytest.mark.parametrize("runner", [
    "run=self._fire",
    "run=lambda a: self._fire(a, True)",
])
def test_a_runner_named_or_called_by_a_lambda_is_let_through(runner):
    source = _HEAD + f'''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        return await gate_action(self, action, {runner})

    async def _fire(self, action, now=False):
        return await self.execute(action)
'''
    assert acts_off_the_gate(source, "x/agent.py") == []


@pytest.mark.parametrize("runner", [
    "run=functools.partial(run_action, handler=None)",
    "run=lambda a: self._fire(self.execute(a))",
    "run=(lambda a: run_action(a)) if action.params else None",
    "run=lambda a: self.runners[0](a)",
    "run=lambda a: self.pick(a)(a)",
    "run=lambda a: self.by_type[a.action_type](a)",
    "run=self.runners[0]",
    "run=self.by_type.get(action.action_type)",
    "run=self.pick(action)",
])
def test_anything_else_handed_as_run_is_scanned(runner):
    source = _HEAD + f'''
import functools
from agenttel_server.platform.actions import run_action

class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        return await gate_action(self, action, {runner})

    async def _fire(self, action):
        return action
'''
    assert acts_off_the_gate(source, "x/agent.py") != []


def test_a_helper_before_policy_that_writes_a_row_is_off_the_gate():
    """No call is let through before policy: a check that writes its own row is flagged, as one that runs is."""
    source = _HEAD + '''
class ErrorBudgetAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        await self._override_asks_about(action)
        return await gate_action(self, action)

    async def _override_asks_about(self, action):
        await self._run_failed(action)
        await self.execute(action)

    async def _run_failed(self, action):
        await audit_logger.log_action(agent_id=self.id)
'''
    assert acts_off_the_gate(source, "x/agent.py") == [
        "x/agent.py:8 ErrorBudgetAgent.act -> _override_asks_about -> _run_failed uses audit_logger.log_action itself",
        "x/agent.py:8 ErrorBudgetAgent.act -> _override_asks_about uses self.execute itself",
    ]


def test_a_runner_a_lambda_calls_is_a_runner_everywhere_else_in_act():
    """Handed to the gate through a lambda, the runner is the gate's: called directly elsewhere in act(), it's off it."""
    source = _HEAD + '''
class NewAgent(BaseAgent):
    audits_own_actions = True

    async def act(self, action):
        if action.params.get("now"):
            await self._fire(action, True)
        return await gate_action(self, action, run=lambda a: self._fire(a, False))

    async def _fire(self, action, now):
        return action
'''
    assert acts_off_the_gate(source, "x/agent.py") != []
