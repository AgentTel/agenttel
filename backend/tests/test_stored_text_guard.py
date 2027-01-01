"""One cleaner for text written to Postgres: storable_text (platform/stored_text.py).

Fails on a cleaner of its own anywhere in the core or an installed plugin: a ``.replace`` of a NUL, or a str
constant holding a surrogate code point or a surrogate range written as a regex writes it (``\\ud800``). A
docstring may name them. ``api/odd_input.py`` refuses such text at the door rather than cleaning it.
"""

from __future__ import annotations

import ast
import importlib
import re
from importlib.metadata import entry_points
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CORE = BACKEND / "agenttel_server"
_PLUGIN_PACKAGES = {ep.module.partition(".")[0] for ep in entry_points(group="agenttel.plugins")}
# The core and the installed plugins.
SOURCE_ROOTS = (
    CORE,
    *(Path(importlib.import_module(top).__file__).parent for top in sorted(_PLUGIN_PACKAGES - {"agenttel_server"})),
)
ALLOWED = (CORE / "platform" / "stored_text.py", CORE / "api" / "odd_input.py")

_SURROGATE = re.compile("[\ud800-\udfff]")
_SURROGATE_ESCAPE = re.compile(r"\\ud[89a-f]", re.IGNORECASE)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                found.add(id(first.value))
    return found


def _cleaners(tree: ast.AST) -> list[int]:
    """The lines of ``tree`` that clean text for Postgres on their own."""
    docstrings = _docstrings(tree)
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "replace"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and "\x00" in node.args[0].value
        ) or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
            and (_SURROGATE.search(node.value) or _SURROGATE_ESCAPE.search(node.value))
        ):
            lines.append(node.lineno)
    return sorted(set(lines))


def _scanned() -> list[tuple[Path, Path]]:
    """Each file scanned, with the folder its name is shown from."""
    return sorted(
        (path, root.parent) for root in SOURCE_ROOTS for path in root.rglob("*.py") if path not in ALLOWED
    )


_KINDS = (
    '"""A docstring may say \\x00 and \\\\ud800."""\n'
    'a = text.replace("\\x00", "")\n'
    'b = re.compile("[\\\\ud800-\\\\udbff]")\n'
    'c = "\\udc00"\n'
    'd = f"x{y}\\ud83d"\n'
    'e = text.replace(NUL, "")\n'
    'f = "\\\\UD9FF"\n'
    'g = b"\\x00"\n'
)


def test_only_stored_text_cleans_text_for_postgres():
    # It finds each kind of cleaner, and none in a docstring, a bytes constant or a name.
    assert _cleaners(ast.parse(_KINDS)) == [2, 3, 4, 5, 7]
    # It can't pass by reading nothing: the core is scanned, and only the two files it allows are left out.
    scanned = _scanned()
    assert (CORE / "platform" / "notifications.py", BACKEND) in scanned
    assert len(scanned) > 100

    found = [
        f"{path.relative_to(shown_from)}:{line}"
        for path, shown_from in scanned
        for line in _cleaners(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    ]
    assert not found, (
        "text cleaned for Postgres outside platform/stored_text.py: use storable_text (or storable_name for a "
        "service or operation name) from agenttel_server.platform.stored_text instead:\n  " + "\n  ".join(found)
    )
    assert all(path.exists() for path in ALLOWED)
