"""SLO kinds stay in one place: a guard over the code that measures, in the style of
test_telemetry_boundary.py.

A latency SLO's target is milliseconds. Passed where an objective belongs, it gives no number at
1 ms or more (``burn_rate`` returns None, reading as "no data"), and under 1 ms a plausible wrong
one. So the maths after ``definition.sli_counts`` reads ``slo.objective``, and asks what kind of
SLO it has nowhere: a new kind then has one place to go.

    ast of each file ──▶ a kind branch, a .target where an objective belongs ──▶ fails, naming the line
    every plugin's package, installed ones too (plugin_sources) ──▶ a .target where an objective belongs, the same
"""

from __future__ import annotations

import ast
import importlib
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.slo.windows import alert_windows
from tests.telemetry_store.conformance.plugins import installed

PACKAGE = Path(__file__).resolve().parents[1] / "agenttel_server"

# No .target at all, and no kind branch.
MEASURING = [
    "platform/slo/windows.py", "platform/slo/reads.py", "platform/slo/measure.py", "platform/slo/charts.py",
    "platform/slo/status.py", "platform/slo/drill.py", "platform/slo/moment.py",
]
# These read the target to show it, but neither do its maths nor branch on the kind.
SHOWING = ["platform/report.py", "platform/service_summary.py", "agents/slo/budget.py"]
# This has its own business with kinds (a tool's text and refusals), but does no maths on a target.
NO_TARGET_MATHS = ["agents/slo/tools.py"]

MATHS = frozenset({
    "bad_ratio", "burn_rate", "budget_remaining", "burn_rows", "burn_alerts", "may_fire_early", "budget_minutes_remaining",
    "slice_status", "WindowWalk", "allowed_bad", "can_fire", "budget_left_at", "ratio_met",
})
# Reads a target as what it is, by the SLO's kind, and gives the share of requests that met it: that may go in.
TO_A_SHARE = frozenset({"observed_share"})


def _is_target(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "target"


def target_reads(tree: ast.AST) -> list[int]:
    return [node.lineno for node in ast.walk(tree) if _is_target(node)]


def _given(argument: ast.AST) -> Iterator[ast.AST]:
    """What an argument is made of, but for what goes into a share of good requests."""
    if isinstance(argument, ast.Call) and _called(argument) in TO_A_SHARE:
        return
    yield argument
    for child in ast.iter_child_nodes(argument):
        yield from _given(child)


def _called(node: ast.Call) -> str:
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def target_in_maths(tree: ast.AST) -> list[int]:
    """A .target given to the maths, or taken away from 1: the inline form of a burn rate."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if _called(node) in MATHS:
                arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
                found.extend(sub.lineno for argument in arguments for sub in _given(argument) if _is_target(sub))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub) and _is_target(node.right):
            found.append(node.lineno)
    return found


def kind_branches(tree: ast.AST) -> list[int]:
    """A SloType.X anywhere, or a comparison with an slo_type."""
    found = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "SloType"
            and node.attr.isupper()
        ) or isinstance(node, ast.Compare) and any(
            isinstance(sub, ast.Attribute) and sub.attr == "slo_type"
            for side in (node.left, *node.comparators) for sub in ast.walk(side)
        ):
            found.append(node.lineno)
    return found


def _tree(relative: str) -> ast.AST:
    return ast.parse((PACKAGE / relative).read_text(), filename=relative)


@pytest.mark.parametrize("path", MEASURING)
def test_the_maths_never_reads_a_target(path):
    assert target_reads(_tree(path)) == [], f"{path} reads .target: use .objective, and sli_counts for the threshold"


@pytest.mark.parametrize("path", MEASURING + SHOWING)
def test_no_kind_branches_outside_definition(path):
    assert kind_branches(_tree(path)) == [], f"{path} branches on the kind of SLO: that goes in platform/slo/definition.py"


@pytest.mark.parametrize("path", MEASURING + SHOWING + NO_TARGET_MATHS)
def test_no_target_goes_into_the_maths(path):
    assert target_in_maths(_tree(path)) == [], f"{path} does maths on a target: use slo.objective"


def plugin_sources(module_name: str) -> tuple[Path, list[Path]]:
    """The folder and Python files of the plugin whose entry point is in ``module_name``.

        a module of its own              that file
        in a package                     the whole of its outermost package (below a namespace one): the entry
                                         point may sit in a sub-package, away from its maths
        built in (agenttel_server.…)     its agent's package, not the whole server
    """
    module = importlib.import_module(module_name)
    if not module.__package__:
        return Path(module.__file__).parent, [Path(module.__file__)]
    if module_name.startswith("agenttel_server."):
        root = Path(module.__file__).parent
    else:
        parts = module.__package__.split(".")
        outer = next(
            package for package in (importlib.import_module(".".join(parts[:end])) for end in range(1, len(parts) + 1))
            if package.__file__ is not None
        )
        root = Path(outer.__file__).parent
    return root, sorted(root.rglob("*.py"))


def targets_in_plugin(module_name: str) -> list[str]:
    """Where the plugin whose entry point is in ``module_name`` does maths on a target: file and line."""
    root, sources = plugin_sources(module_name)
    assert sources
    return [f"{path.relative_to(root)}:{line}" for path in sources for line in target_in_maths(ast.parse(path.read_text()))]


@pytest.mark.parametrize("name", installed())
def test_no_target_goes_into_a_plugins_maths(name):
    assert targets_in_plugin(installed()[name]) == [], f"the {name} plugin does maths on a target: use slo.objective"


@pytest.mark.parametrize(("source", "check", "lines"), [
    ("x = slo.target", target_reads, [1]),
    ("x = slo.objective", target_reads, []),
    ("burn_rate(counts, slo.target)", target_in_maths, [1]),
    ("burn_rate(counts, objective=slo.target)", target_in_maths, [1]),
    ("burn_rate(counts, slo.objective)", target_in_maths, []),
    ("burn_rate(counts, float(slo.target))", target_in_maths, [1]),
    ("budget_left_at(slo.objective, observed_share(kind, slo.target, window))", target_in_maths, []),
    ("budget_left_at(slo.target, observed_share(kind, slo.target, window))", target_in_maths, [1]),
    ("x = 1.0 - slo.target", target_in_maths, [1]),
    ("x = 1 - slo.target", target_in_maths, [1]),
    ("x = slo.target - 1", target_in_maths, []),
    ("show(slo.target)", target_in_maths, []),
    ("if slo.slo_type == SloType.LATENCY:\n    pass", kind_branches, [1, 1]),
    ("if kind.slo_type != other:\n    pass", kind_branches, [1]),
    ("x = {SloType.LATENCY: 1}", kind_branches, [1]),
    ("x = row.slo_type", kind_branches, []),
    ("x = SloType(row)", kind_branches, []),
])
def test_the_guard_finds_what_it_says(source, check, lines):
    assert check(ast.parse(source)) == lines


# --- The alert table: the one list its readers follow -----------------------------------------------


def test_the_alert_rows_are_fastest_first():
    # measure.early_windows takes row 0 as the fastest.
    rows = alert_windows(BURN_RATE_ALERT_WINDOWS)
    assert [row.long for row in rows] == sorted(row.long for row in rows)
    assert [row.threshold for row in rows] == sorted((row.threshold for row in rows), reverse=True)


def test_each_rows_short_window_is_a_twelfth_of_its_long_one():
    for row in alert_windows(BURN_RATE_ALERT_WINDOWS):
        assert row.long / row.short == 12


def test_the_rows_have_known_severities():
    assert {row["severity"] for row in BURN_RATE_ALERT_WINDOWS} <= {"critical", "high", "medium"}


# A row of the table as a prompt states one: "burn_rate >= 14.4x over 1h and 5m".
_STATED_ROW = re.compile(r"burn_rate >= ([\d.]+)x over ([\d.]+)h and ([\d.]+)m")
_TABLE = {
    (float(row["burn_rate"]), float(row["long_window_hours"]), float(row["short_window_minutes"]))
    for row in BURN_RATE_ALERT_WINDOWS
}


def states_the_one_table_or_none(text: str) -> bool:
    """A prompt that states the alert table states every row of it, and no row it doesn't have."""
    stated = {tuple(float(n) for n in match) for match in _STATED_ROW.findall(text)}
    return not stated or stated == _TABLE


def _row(burn: float, long: float, short: float) -> str:
    return f"burn_rate >= {burn:g}x over {long:g}h and {short:g}m"


def _prompts() -> dict[str, str]:
    """Every prompt the agents' prompt modules hold, by name, as the model is sent it."""
    found: dict[str, str] = {}
    for path in sorted((PACKAGE / "agents").glob("*/prompts.py")):
        module = importlib.import_module(f"agenttel_server.agents.{path.parent.name}.prompts")
        found.update({f"{module.__name__}.{name}": value for name, value in vars(module).items() if isinstance(value, str) and name.isupper()})
    return found


def test_a_prompt_that_states_the_alert_table_states_the_one_table():
    prompts = _prompts()
    assert "agenttel_server.agents.slo.prompts.SLO_DECISION_PROMPT" in prompts  # the scan reads the prompts
    assert [name for name, text in prompts.items() if not states_the_one_table_or_none(text)] == []


@pytest.mark.parametrize(("text", "holds"), [
    ("no table here", True),
    ("\n".join(_row(*row) for row in sorted(_TABLE)), True),
    ("\n".join(_row(*row) for row in sorted(_TABLE)[1:]), False),  # a row left out
    ("\n".join([*(_row(*row) for row in sorted(_TABLE)), _row(99, 1, 5)]), False),  # a row it doesn't have
])
def test_the_table_check_finds_what_it_says(text, holds):
    assert states_the_one_table_or_none(text) is holds
