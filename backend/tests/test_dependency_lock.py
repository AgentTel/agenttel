"""The backend installs from locks: requirements.txt and requirements-dev.txt, compiled from
requirements.in and requirements-dev.in by lock.Dockerfile, pin every package with its hashes.

A floor like `fastapi>=0.115.0` let each new build pick up whatever was newest that day, and
installed it unchecked; the image also carried the tests' Docker tooling.
"""

from __future__ import annotations

import ast
import re
import sys
from importlib.metadata import distributions
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

BACKEND = Path(__file__).resolve().parents[1]

# Installed for the tests only: never in the image.
TEST_ONLY = {
    "testcontainers", "docker", "pytest", "pytest-asyncio", "pytest-httpx", "pytest-timeout",
    "ruff", "import-linter",
}


def _entries(name: str) -> list[str]:
    """A requirements file's entries, each with its continuation lines joined and comments dropped."""
    text = (BACKEND / name).read_text()
    joined = re.sub(r"\\\n", " ", text)
    entries = (line.split("#", 1)[0].strip() for line in joined.splitlines())
    return [entry for entry in entries if entry]


def _lock(name: str) -> dict[str, tuple[Requirement, frozenset[str]]]:
    """A lock's pins: canonical name -> (requirement, its hashes)."""
    pins: dict[str, tuple[Requirement, frozenset[str]]] = {}
    for entry in _entries(name):
        requirement, *options = re.split(r"\s+(?=--)", entry)
        hashes = frozenset(o.removeprefix("--hash=") for o in options if o.startswith("--hash=sha256:"))
        assert len(hashes) == len(options), f"{name}: {entry[:80]} has an option other than --hash"
        parsed = Requirement(requirement)
        pins[canonicalize_name(parsed.name)] = (parsed, hashes)
    return pins


def _sources(name: str) -> list[Requirement]:
    return [Requirement(entry) for entry in _entries(name) if not entry.startswith("-")]


def _pinned_version(requirement: Requirement) -> str | None:
    specifiers = list(requirement.specifier)
    if len(specifiers) == 1 and specifiers[0].operator == "==" and "*" not in specifiers[0].version:
        return specifiers[0].version
    return None


def test_every_package_in_the_locks_is_pinned_with_its_hashes():
    for name in ("requirements.txt", "requirements-dev.txt"):
        pins = _lock(name)
        assert pins, f"{name} pins nothing"
        loose = [str(r) for r, _ in pins.values() if _pinned_version(r) is None or r.url]
        unhashed = [str(r) for r, hashes in pins.values() if not hashes]
        assert loose == [], f"{name} has entries that aren't name==version: {loose}"
        assert unhashed == [], f"{name} has entries without a hash: {unhashed}"


def test_the_locks_pin_what_they_are_compiled_from():
    """An edit to a .in file with no new lock is caught here."""
    for source, lock in (("requirements.in", "requirements.txt"), ("requirements-dev.in", "requirements-dev.txt")):
        pins = _lock(lock)
        for wanted in _sources(source):
            name = canonicalize_name(wanted.name)
            assert name in pins, f"{wanted.name} is in {source} but not in {lock}"
            version = _pinned_version(pins[name][0])
            assert wanted.specifier.contains(version, prereleases=True), (
                f"{lock} pins {wanted.name} {version}, outside {source}'s {wanted.specifier}"
            )


def test_a_package_in_both_locks_has_the_same_pin_and_hashes():
    """pip installs both files together, so they must agree."""
    runtime, dev = _lock("requirements.txt"), _lock("requirements-dev.txt")
    differ = {
        name: (str(runtime[name][0].specifier), str(dev[name][0].specifier))
        for name in runtime.keys() & dev.keys()
        if runtime[name][0].specifier != dev[name][0].specifier or runtime[name][1] != dev[name][1]
    }
    assert differ == {}


def test_test_tools_are_not_in_the_runtime_lock():
    runtime = _lock("requirements.txt")
    assert sorted(TEST_ONLY & runtime.keys()) == []
    dev = _lock("requirements-dev.txt")
    assert {"testcontainers", "docker", "pytest"} <= dev.keys()


def _imports(path: Path) -> set[str]:
    """Modules a file imports when it runs (not under `if TYPE_CHECKING:`)."""
    found: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(ast.parse(path.read_text(encoding="utf-8")))
    return found


def _providers() -> dict[str, set[str]]:
    """Module path ("google/genai", "jose") -> the installed distributions whose files hold it."""
    providers: dict[str, set[str]] = {}
    for dist in distributions():
        name = canonicalize_name(dist.metadata["Name"])
        for file in dist.files or ():
            parts = file.parts
            if parts and parts[0].endswith((".dist-info", ".data")) or ".." in parts:
                continue
            stem = parts[:-1] + (parts[-1].removesuffix(".py"),) if parts[-1].endswith(".py") else parts[:-1]
            for depth in range(1, min(len(stem), 4) + 1):
                providers.setdefault("/".join(stem[:depth]), set()).add(name)
    return providers


def _provided_by(module: str, providers: dict[str, set[str]]) -> set[str]:
    """The distributions holding a module, by its longest path that one holds."""
    parts = module.split(".")
    for depth in range(len(parts), 0, -1):
        path = "/".join(parts[:depth])
        if path in providers:
            return providers[path]
    return set()


def test_the_server_imports_only_what_the_runtime_lock_installs():
    """The image installs requirements.txt alone: a module the server needs from anything else,
    a test tool included, would be missing there."""
    runtime = _lock("requirements.txt").keys()
    providers = _providers()
    outside: dict[str, list[str]] = {}
    for path in sorted((BACKEND / "agenttel_server").rglob("*.py")):
        for module in _imports(path):
            top = module.split(".")[0]
            if top in sys.stdlib_module_names or top == "agenttel_server":
                continue
            if not _provided_by(module, providers) & runtime:
                outside.setdefault(module, []).append(str(path.relative_to(BACKEND)))
    assert outside == {}, f"imported by the server but not installed by requirements.txt: {outside}"


def test_the_image_installs_the_runtime_lock_with_hashes():
    dockerfile = (BACKEND / "Dockerfile").read_text()
    installs = [line for line in dockerfile.splitlines() if re.match(r"RUN\s+pip install", line)]
    assert installs, "the Dockerfile installs nothing with pip"
    for line in installs:
        assert "--require-hashes" in line and "-r requirements.txt" in line, line
        assert "requirements-dev" not in line, line
