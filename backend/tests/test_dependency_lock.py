"""The backend installs from locks: requirements.txt and requirements-dev.txt, compiled from
requirements.in and requirements-dev.in by lock.Dockerfile, pin every package with its hashes.

A floor like `fastapi>=0.115.0` let each new build pick up whatever was newest that day, and
installed it unchecked; the image also carried the tests' Docker tooling.
"""

from __future__ import annotations

import ast
import re
import sys
from importlib.metadata import PackageNotFoundError, distribution, distributions
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

BACKEND = Path(__file__).resolve().parents[1]
# Each lock and the list it's compiled from.
LOCKS = (("requirements.in", "requirements.txt"), ("requirements-dev.in", "requirements-dev.txt"))
# What the image copies and runs: everything these import has to come from requirements.txt.
IMAGE_CODE = ("agenttel_server", "alembic", "scripts")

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
        key = canonicalize_name(parsed.name)
        assert key not in pins, f"{name} pins {parsed.name} twice"
        pins[key] = (parsed, hashes)
    return pins


def _sources(name: str) -> list[Requirement]:
    return [Requirement(entry) for entry in _entries(name) if not entry.startswith("-")]


def _pinned_version(requirement: Requirement) -> str | None:
    specifiers = list(requirement.specifier)
    if len(specifiers) == 1 and specifiers[0].operator == "==" and "*" not in specifiers[0].version:
        return specifiers[0].version
    return None


def _applies(marker: Marker | None, extras: frozenset[str] = frozenset()) -> bool:
    """Whether a marker holds on this platform, for any of the extras asked for."""
    return marker is None or any(marker.evaluate({"extra": extra}) for extra in extras or {""})


def _run_commands(dockerfile: Path) -> list[str]:
    """The shell commands in a Dockerfile's RUN instructions, continuation lines joined."""
    text = re.sub(r"\\\n", " ", dockerfile.read_text())
    runs = [line.strip()[len("RUN"):] for line in text.splitlines() if re.match(r"\s*RUN\s", line)]
    return [command.strip() for run in runs for command in re.split(r"&&|\|\||;", run)]


def test_every_package_in_the_locks_is_pinned_with_its_hashes():
    for _, name in LOCKS:
        pins = _lock(name)
        assert pins, f"{name} pins nothing"
        loose = [str(r) for r, _ in pins.values() if _pinned_version(r) is None or r.url]
        unhashed = [str(r) for r, hashes in pins.values() if not hashes]
        assert loose == [], f"{name} has entries that aren't name==version: {loose}"
        assert unhashed == [], f"{name} has entries without a hash: {unhashed}"


def test_the_locks_pin_what_they_are_compiled_from():
    """A package added to a .in file, or a range moved past its pin, with no new lock is caught here."""
    for source, lock in LOCKS:
        pins = _lock(lock)
        for wanted in _sources(source):
            name = canonicalize_name(wanted.name)
            assert name in pins, f"{wanted.name} is in {source} but not in {lock}"
            version = _pinned_version(pins[name][0])
            assert wanted.specifier.contains(version, prereleases=True), (
                f"{lock} pins {wanted.name} {version}, outside {source}'s {wanted.specifier}"
            )


def test_each_lock_holds_what_its_list_needs_and_nothing_more():
    """A package dropped from a .in file, an extra added to one, or an entry added to a lock by
    hand, with no new lock, is caught here. It follows each list through the requirements of the
    packages installed here, on this platform, so it first checks they are the versions locked: where
    more is installed on top of a lock, that also catches it moving a locked package."""
    for source, lock in LOCKS:
        pins = _lock(lock)
        here = {name for name, (pin, _) in pins.items() if _applies(pin.marker)}
        needed: set[str] = set()
        drifted: dict[str, str | None] = {}
        seen: set[tuple[str, frozenset[str]]] = set()
        todo = [(canonicalize_name(r.name), frozenset(r.extras)) for r in _sources(source) if _applies(r.marker)]
        while todo:
            name, extras = todo.pop()
            if (name, extras) in seen:
                continue
            seen.add((name, extras))
            needed.add(name)
            if name not in pins:
                continue
            try:
                installed = distribution(name)
            except PackageNotFoundError:
                drifted[name] = None
                continue
            if Version(installed.version) != Version(_pinned_version(pins[name][0]) or "0"):
                drifted[name] = installed.version
                continue
            for text in installed.requires or ():
                requirement = Requirement(text)
                if _applies(requirement.marker, extras):
                    todo.append((canonicalize_name(requirement.name), frozenset(requirement.extras)))
        assert drifted == {}, f"installed here at other versions than {lock} pins: {drifted}"
        assert sorted(here - needed) == [], f"{lock} pins packages {source} doesn't need"
        assert sorted(needed - pins.keys()) == [], f"{source} needs packages {lock} doesn't pin"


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


def test_one_resolution_of_both_lists_decides_every_version():
    """CI installs both locks together and tests what they pin, and some test tools hold runtime
    packages back (pytest-httpx==0.36.2 takes httpx 0.28 only). So an upgrade is resolved for both
    lists at once, and each lock starts from that: resolved on its own, the runtime lock took httpx
    0.29, and the dev lock couldn't be compiled against it."""
    compiles = [c for c in _run_commands(BACKEND / "lock.Dockerfile") if c.startswith("uv pip compile")]
    upgrading = [c for c in compiles if "$UPGRADE" in c.split()]
    assert len(upgrading) == 1 and upgrading[0] == compiles[0], compiles
    assert {"requirements.in", "requirements-dev.in"} <= set(upgrading[0].split()), upgrading[0]


def test_the_lock_command_runs_without_the_build_cache():
    """With the same files and build args, docker replays the compile from its cache and never asks
    PyPI, so asking for the same upgrade again would quietly keep the old versions."""
    commands = {(BACKEND / lock).read_text().splitlines()[1].lstrip("#").strip() for _, lock in LOCKS}
    assert len(commands) == 1, commands
    command = commands.pop()
    assert "--no-cache" in command.split(), command
    for doc in (BACKEND / "lock.Dockerfile", BACKEND.parent / "CONTRIBUTING.md"):
        assert command in doc.read_text(), f"{doc.name} doesn't give {command}"


def _imports(path: Path) -> set[str]:
    """Modules a file imports when it runs (not under `if TYPE_CHECKING:`). `from a import b`
    counts as a.b, since b may be a module that another package than a's own installs."""
    found: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
            for child in node.orelse:
                visit(child)
            return
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.update(node.module if a.name == "*" else f"{node.module}.{a.name}" for a in node.names)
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


def test_an_import_is_read_as_the_module_it_loads(tmp_path):
    source = tmp_path / "module.py"
    source.write_text(
        "from typing import TYPE_CHECKING\n"
        "from opentelemetry import sdk\n"
        "if TYPE_CHECKING:\n"
        "    import pytest\n"
        "if not TYPE_CHECKING:\n"
        "    import docker\n"
    )
    assert _imports(source) == {"typing.TYPE_CHECKING", "opentelemetry.sdk", "docker"}
    assert "opentelemetry-sdk" in _provided_by("opentelemetry.sdk", _providers())


def test_the_image_code_imports_only_what_the_runtime_lock_installs():
    """The image installs requirements.txt alone: a module its code needs from anything else,
    a test tool included, would be missing there."""
    runtime = _lock("requirements.txt").keys()
    providers = _providers()
    outside: dict[str, list[str]] = {}
    for root in IMAGE_CODE:
        for path in sorted((BACKEND / root).rglob("*.py")):
            for module in _imports(path):
                top = module.split(".")[0]
                if top in sys.stdlib_module_names or top in ("agenttel_server", "scripts"):
                    continue
                if not _provided_by(module, providers) & runtime:
                    outside.setdefault(module, []).append(str(path.relative_to(BACKEND)))
    assert outside == {}, f"imported by the image's code but not installed by requirements.txt: {outside}"


def test_the_image_installs_the_runtime_lock_with_hashes():
    """Every pip install in the image, however it's written, takes requirements.txt and its hashes."""
    commands = _run_commands(BACKEND / "Dockerfile")
    installs = [c for c in commands if re.search(r"\bpip3?\s+install\b", c)]
    assert installs, "the Dockerfile installs nothing with pip"
    for command in installs:
        assert "--require-hashes" in command.split() and re.search(r"-r\s+requirements\.txt\b", command), command
        assert "requirements-dev" not in command, command


# The OpenTelemetry API up to 1.45.1 parses a crafted traceparent in quadratic time
# (GHSA-mf5v-w3w3-f6cg); 1.45.2 fixes it. Its SDK and exporters install the API of their own version.
OTEL_API_FIXED = Version("1.45.2")
OTEL_FAMILY = ("opentelemetry-api", "opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http")


def _pyproject_lists() -> dict[str, list[Requirement]]:
    """pyproject.toml's lists of requirements: "dependencies", and each extra by its name. One quoted entry a
    line, read without tomllib, which Python 3.10 lacks."""
    text = (BACKEND / "pyproject.toml").read_text()
    project = text.split("[project]", 1)[1].split("[tool.", 1)[0]
    entry = r'^\s+"([^"]+)",\s*$'
    lists = {
        name: [Requirement(e) for e in re.findall(entry, body, re.M)]
        for name, body in re.findall(r"^([\w-]+) = \[\n(.*?)^\]", project, re.M | re.S)
    }
    # An entry outside these lists would be read as in none of them.
    assert sum(map(len, lists.values())) == len(re.findall(entry, project, re.M)), lists.keys()
    assert "dependencies" in lists, "pyproject.toml has no dependencies list"
    return lists


def _pyproject_requirements() -> list[Requirement]:
    """pyproject.toml's dependencies and extras."""
    return [requirement for requirements in _pyproject_lists().values() for requirement in requirements]


def _installs(requirements: list[Requirement]) -> set[str]:
    """The distributions installing these brings, followed through the requirements of what's installed here."""
    found: set[str] = set()
    seen: set[tuple[str, frozenset[str]]] = set()
    todo = [(canonicalize_name(r.name), frozenset(r.extras)) for r in requirements if _applies(r.marker)]
    while todo:
        name, extras = todo.pop()
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        found.add(name)
        try:
            installed = distribution(name)
        except PackageNotFoundError:
            continue
        for text in installed.requires or ():
            requirement = Requirement(text)
            if _applies(requirement.marker, extras):
                todo.append((canonicalize_name(requirement.name), frozenset(requirement.extras)))
    return found


def test_pyproject_and_requirements_in_agree_on_each_package_both_name():
    """`pip install -e .` takes pyproject.toml's dependencies, the image requirements.in's (through its lock).
    A package requirements.in names is a runtime dependency in pyproject.toml too, not only an extra's, at the
    same range and extras, and pyproject.toml installs nothing requirements.in leaves out."""
    lists = _pyproject_lists()
    runtime = {canonicalize_name(r.name): r for r in lists["dependencies"]}
    image = {canonicalize_name(r.name): r for r in _sources("requirements.in")}
    only_in_an_extra = sorted(
        f"{canonicalize_name(r.name)} [{extra}]" for extra, requirements in lists.items() if extra != "dependencies"
        for r in requirements if canonicalize_name(r.name) in image.keys() - runtime.keys()
    )
    assert only_in_an_extra == [], "runtime packages in requirements.in that pyproject.toml has only in an extra"
    def terms(r: Requirement) -> tuple:
        return r.specifier, r.extras, r.marker

    differ = {
        name: (str(r), str(image[name])) for name, r in runtime.items() if name in image and terms(r) != terms(image[name])
    }
    assert differ == {}, "pyproject.toml and requirements.in differ: (pyproject.toml, requirements.in)"
    assert sorted(runtime.keys() - image.keys()) == [], "pyproject.toml installs packages requirements.in doesn't"


def test_an_install_from_pyproject_has_every_package_the_server_imports():
    """The OpenTelemetry SDK once sat under pyproject.toml's dev extra only: installed without it, the server
    traced nothing. What the package's code imports has to come from pyproject.toml's dependencies."""
    installs = _installs(_pyproject_lists()["dependencies"])
    providers = _providers()
    outside: dict[str, list[str]] = {}
    for path in sorted((BACKEND / "agenttel_server").rglob("*.py")):
        for module in _imports(path):
            top = module.split(".")[0]
            if top in sys.stdlib_module_names or top == "agenttel_server":
                continue
            if not _provided_by(module, providers) & installs:
                outside.setdefault(module, []).append(str(path.relative_to(BACKEND)))
    assert outside == {}, f"imported by agenttel_server but not installed by pyproject.toml's dependencies: {outside}"


def test_no_opentelemetry_api_with_the_traceparent_advisory_can_be_installed():
    """The runtime lock pins a fixed API, as does the dev lock if it pins one at all, and every list that
    names the API, its SDK or an exporter keeps the affected releases out, so neither a new lock nor an
    install from pyproject.toml can bring one back."""
    assert "opentelemetry-api" in _lock("requirements.txt"), "requirements.txt leaves out opentelemetry-api"
    for _, lock in LOCKS:
        # The dev lock is compiled against requirements.txt, so the API it installs may be only there.
        if pinned := _lock(lock).get("opentelemetry-api"):
            version = Version(_pinned_version(pinned[0]))
            assert version >= OTEL_API_FIXED, f"{lock} pins opentelemetry-api {version}"
    locked = _pinned_version(_lock("requirements.txt")["opentelemetry-api"][0])
    lists = {
        "requirements.in": _sources("requirements.in"),
        "requirements-dev.in": _sources("requirements-dev.in"),
        "pyproject.toml": _pyproject_requirements(),
        "traffic-generator": [
            Requirement(line) for line in (BACKEND.parent / "examples/traffic-generator/requirements.txt")
            .read_text().splitlines() if line.strip() and not line.startswith("#")
        ],
    }
    named: dict[str, set[str]] = {}
    for source, requirements in lists.items():
        for requirement in requirements:
            name = canonicalize_name(requirement.name)
            if name not in OTEL_FAMILY:
                continue
            named.setdefault(source, set()).add(name)
            # Every release up to 1.45.1 is affected, so the range needs a floor at the fix, not only to
            # leave 1.45.1 out.
            floors = [
                Version(clause.version) for clause in requirement.specifier
                if clause.operator in (">=", ">", "==", "~=", "===") and "*" not in clause.version
            ]
            assert floors and max(floors) >= OTEL_API_FIXED, f"{source} allows {name} before {OTEL_API_FIXED}"
            if name == "opentelemetry-api":
                assert requirement.specifier.contains(locked), f"{source} leaves out the locked API {locked}"
    assert "opentelemetry-api" in named["requirements.in"] and "opentelemetry-api" in named["pyproject.toml"]
    # The SDK and OTLP exporter are runtime packages: AgentTel traces its own agents with them.
    assert {"opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http"} <= named["requirements.in"]
    assert {"opentelemetry-sdk", "opentelemetry-exporter-otlp-proto-http"} <= named["traffic-generator"]
