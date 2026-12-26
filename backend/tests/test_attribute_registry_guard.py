"""The platform reads only agenttel.* keys the SDK registry defines.

Walks every string in the backend's source, f-strings included (their holes read as ``*``),
so a key in a prompt or a prefix list counts as much as one in ``attrs.get()``. A new key
goes in the SDK's registry first, and comes here by regenerating attribute_registry.py.
"""

from __future__ import annotations

import ast
import importlib
import re
from collections.abc import Iterable
from importlib.metadata import entry_points
from pathlib import Path

from agenttel_server.models.attribute_registry import AGENTTEL_ATTRIBUTE_TYPES
from agenttel_server.platform.self_telemetry import OWN_SPAN_ATTRIBUTES

BACKEND = Path(__file__).resolve().parents[1]
_PLUGIN_PACKAGES = {ep.module.partition(".")[0] for ep in entry_points(group="agenttel.plugins")}
# The core and the installed plugins.
SOURCE_ROOTS = (
    BACKEND / "agenttel_server",
    *(Path(importlib.import_module(top).__file__).parent for top in sorted(_PLUGIN_PACKAGES)),
)

# Old names, accepted for one release with a debug log, and what replaced each. When the
# release is out, delete the read and its line here. Never add a key to this list: add it
# to the registry instead.
ALIASES: dict[str, str] = {
    "agenttel.baseline.throughput_rpm": "agenttel.baseline.throughput_rps",
    "agenttel.decision.fallback": "agenttel.decision.fallback_available",
    "agenttel.dependency.targets": "agenttel.topology.dependencies",
    "agenttel.deploy.environment": "deployment.environment",
    "agenttel.deploy.region": "cloud.region",
    "agenttel.deploy.version": "agenttel.deployment.version",
    "agenttel.error.is_retryable": "agenttel.decision.retryable",
    "agenttel.anomaly.z_score": "agenttel.anomaly.latency_z_score",
    "agenttel.feature.flags": "feature_flag.key",
    "agenttel.genai.model": "gen_ai.request.model",
    "agenttel.genai.system": "gen_ai.system",
    "agenttel.genai.tokens_total": "gen_ai.usage.input_tokens",
    "agenttel.slo.availability_target": "agenttel.slo.target",
    "agenttel.slo.latency_target_ms": "agenttel.slo.target",
    # No key replaces these two: the calls measured from traces do.
    "agenttel.dependency.*.latency_ms": "",
    "agenttel.dependency.*.error_rate": "",
}

# Named only to leave them out of AgentTelAttributes.custom: their keys are no longer read.
DROPPED_PREFIXES = {"agenttel.capacity.", "agenttel.user."}

# agenttel.* strings that aren't span attributes.
NOT_ATTRIBUTES = {
    "agenttel.plugins",  # the plugin entry point group
    "agenttel.transport",  # an ASGI scope key
    "agenttel.deploy",  # how a deploy log names itself; agenttel.deployment.info starts with it too
}

# What AgentTel writes on its own spans (platform/self_telemetry.py), never read from ingested telemetry: named
# there alone, and in the docstrings of the module that hands out a cycle's id
OWN_SPAN_FILES = {"platform/self_telemetry.py", "platform/agent_cycle.py"}

_KEY = re.compile(r"(?<![\w.@/-])agenttel(?:\.(?:[a-z0-9_]+|\*))+\.?")


class _Strings(ast.NodeVisitor):
    """Every string in a module; an f-string is one string, with ``*`` for each hole."""

    def __init__(self) -> None:
        self.found: list[str] = []

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.found.append(node.value)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        self.found.append("".join(
            part.value if isinstance(part, ast.Constant) else "*" for part in node.values
        ))
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                self.visit(part.value)


def _keys_in(text: str) -> set[str]:
    """The agenttel.* keys in one string.

    Only a string that's nothing else can be a prefix, or the dot ends a sentence;
    a trailing ``*`` (``agenttel.baseline.*``, ``f"agenttel.slo.{name}"``) names a prefix.
    """
    keys = set()
    for key in _KEY.findall(text):
        if key.endswith(".*"):
            keys.add(key[:-1])
        else:
            keys.add(key if key == text else key.rstrip("."))
    return keys


def keys_read(roots: Iterable[Path]) -> dict[str, str]:
    """Each agenttel.* key in the source under ``roots``, with one place it appears."""
    found: dict[str, str] = {}
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "tests" in path.relative_to(root).parts:
                continue
            strings = _Strings()
            strings.visit(ast.parse(path.read_text()))
            for text in strings.found:
                for key in _keys_in(text):
                    found.setdefault(key, str(path))
    return found


def _known(key: str) -> bool:
    if key.endswith("."):
        names = (*AGENTTEL_ATTRIBUTE_TYPES, *ALIASES)
        return key in DROPPED_PREFIXES or any(name.startswith(key) for name in names)
    return key in AGENTTEL_ATTRIBUTE_TYPES or key in ALIASES or key in NOT_ATTRIBUTES


def _own(key: str, where: str) -> bool:
    """One of AgentTel's own span attributes, where it may be named."""
    root = BACKEND / "agenttel_server"
    return key in OWN_SPAN_ATTRIBUTES and Path(where).is_relative_to(root) and (
        Path(where).relative_to(root).as_posix() in OWN_SPAN_FILES
    )


def unknown_keys(roots: Iterable[Path]) -> dict[str, str]:
    return {key: where for key, where in keys_read(roots).items() if not _known(key) and not _own(key, where)}


def test_agenttels_own_span_attributes_are_named_only_where_it_writes_them():
    """Each is in no other file (keys_read keeps one place per key, so every file is read here), and none is a
    key the SDK registry defines, so its spans can't be mistaken for an app's."""
    root = BACKEND / "agenttel_server"
    named_in: dict[str, set[str]] = {}
    for path in sorted(root.rglob("*.py")):
        for key in keys_read_in(path):
            if key in OWN_SPAN_ATTRIBUTES:
                named_in.setdefault(key, set()).add(path.relative_to(root).as_posix())
    assert set(named_in) == set(OWN_SPAN_ATTRIBUTES)
    assert all(files <= OWN_SPAN_FILES for files in named_in.values()), named_in
    assert not OWN_SPAN_ATTRIBUTES & set(AGENTTEL_ATTRIBUTE_TYPES)
    assert not OWN_SPAN_ATTRIBUTES & set(ALIASES)


def keys_read_in(path: Path) -> set[str]:
    strings = _Strings()
    strings.visit(ast.parse(path.read_text()))
    return {key for text in strings.found for key in _keys_in(text)}


def test_every_agenttel_key_the_platform_reads_is_in_the_registry():
    assert unknown_keys(SOURCE_ROOTS) == {}


def test_the_guard_fails_on_an_unknown_key(tmp_path):
    (tmp_path / "reader.py").write_text(
        'A = attrs.get("agenttel.capacity.utilization")\n'
        'B = attrs.get(f"agenttel.madeup.{name}.value")\n'
        'C = ("agenttel.madeup_prefix.",)\n'
        'PROMPT = "Check agenttel.madeup.in_a_prompt when it fires."\n'
        'FINE = attrs.get("agenttel.slo.target"), "agenttel_server.models", "see agenttel.slo.target."\n',
    )
    assert set(unknown_keys([tmp_path])) == {
        "agenttel.capacity.utilization",
        "agenttel.madeup.*.value",
        "agenttel.madeup_prefix.",
        "agenttel.madeup.in_a_prompt",
    }


def test_the_tests_own_folders_are_not_scanned(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_reader.py").write_text('A = "agenttel.madeup.key"\n')
    assert unknown_keys([tmp_path]) == {}


def test_every_alias_is_still_read():
    """An alias nothing reads any more comes off the list, so the list can't grow stale."""
    assert set(ALIASES) - set(keys_read(SOURCE_ROOTS)) == set()


def test_aliases_name_a_replacement_the_registry_or_otel_defines():
    for old, new in ALIASES.items():
        assert old not in AGENTTEL_ATTRIBUTE_TYPES, f"{old} is a registry key, not an alias"
        if new.startswith("agenttel."):
            assert new in AGENTTEL_ATTRIBUTE_TYPES, f"{old} points at {new}, which isn't in the registry"
