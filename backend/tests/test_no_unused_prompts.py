"""Every template with fields that an agent's prompts.py defines is used.

An unused .format() template with {service} or {operation} in its instruction text would put span names
outside the fenced data block the moment someone wired it in; the ones in use carry telemetry as data.
"""

from __future__ import annotations

import ast
import re
import string
from pathlib import Path

import pytest

PACKAGE = Path(__file__).parents[1] / "agenttel_server"
PROMPT_FILES = sorted((PACKAGE / "agents").glob("*/prompts.py"))
SOURCES = {path: path.read_text() for path in PACKAGE.rglob("*.py")}


def _templates(path: Path) -> list[str]:
    """The module's string constants with a {field} to fill in."""
    tree = ast.parse(path.read_text())
    return [
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        and any(field for _, field, _, _ in string.Formatter().parse(node.value.value))
        for target in node.targets if isinstance(target, ast.Name) and target.id.isupper()
    ]


def _uses(name: str, path: Path) -> int:
    """How often ``name`` is read: in other modules, or in its own past its definition and __all__."""
    word = re.compile(rf"\b{name}\b")
    elsewhere = sum(len(word.findall(text)) for other, text in SOURCES.items() if other != path)
    own = SOURCES[path]
    own_reads = len(word.findall(own)) - len(re.findall(rf"^{name}\s*=", own, re.M)) - own.count(f'"{name}"')
    return elsewhere + own_reads


@pytest.mark.parametrize("path", PROMPT_FILES, ids=lambda p: p.parent.name)
def test_every_template_is_used(path):
    assert [name for name in _templates(path) if _uses(name, path) == 0] == []
