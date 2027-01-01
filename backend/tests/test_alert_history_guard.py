"""Only the storage layer names the alert_history table: everything else reaches it through
``storage.record_alert_change`` and ``storage.list_alert_history``. And only the repository writes it."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import agenttel_server

ROOT = Path(agenttel_server.__file__).parent
TABLE = re.compile(r"\balert_history\b")
MAY_NAME = {
    "platform/storage/repositories/alert_history.py",
    "platform/storage/postgres.py",
    "platform/storage/schema.py",
    "platform/retention.py",
    "demo/seed.py",
}
MAY_WRITE = {"platform/storage/repositories/alert_history.py"}


def _docstrings(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _strings_naming_the_table() -> list[tuple[str, int, str]]:
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        skip = _docstrings(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
                    and TABLE.search(node.value)):
                found.append((path.relative_to(ROOT).as_posix(), node.lineno, node.value))
    return found


def test_only_storage_names_the_alert_history_table_and_only_its_repository_writes_it():
    found = _strings_naming_the_table()
    assert not [f"{path}:{line}" for path, line, _ in found if path not in MAY_NAME]
    inserts = [(path, line) for path, line, text in found if re.search(r"INSERT\s+INTO\s+alert_history\b", text)]
    assert not [f"{path}:{line}" for path, line in inserts if path not in MAY_WRITE]
