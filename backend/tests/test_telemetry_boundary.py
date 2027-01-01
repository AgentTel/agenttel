"""Telemetry is read and written only through the telemetry store.

Three static guards over the core and any installed plugins:
- no SQL naming a telemetry table outside the store and storage layers
- no ClickHouse client import outside the ClickHouse store
- every read of a time range from the store passes the caller's ``now``, so the store plans the
  range against the clock it was built from (telemetry_store/series.py), never its own

The import-linter contract in ``.importlinter`` covers the core package too;
this test also covers installed plugins, which import-linter doesn't load.
"""

from __future__ import annotations

import ast
import importlib
import re
from importlib.metadata import entry_points
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def _plugin_packages() -> list[Path]:
    """The source folder of each installed plugin's top-level package."""
    tops = {ep.module.partition(".")[0] for ep in entry_points(group="agenttel.plugins")}
    return [Path(importlib.import_module(top).__file__).parent for top in sorted(tops)]


# The core and the installed plugins (their tests and scripts aside).
PACKAGES = [BACKEND / "agenttel_server", *_plugin_packages()]
SKIPPED_PARTS = {"tests", "scripts"}
_TABLES = r"(spans|telemetry_events|metrics_timeseries|metrics_rollups|k8s_metric_points|k8s_events)"
TELEMETRY_SQL = re.compile(
    # Upper-case keywords, or SQL shapes in any case; prose like "split into spans" matches neither.
    rf"\b(FROM|INTO|UPDATE|JOIN|TABLE)\s+{_TABLES}\b"
    rf"|(?i:\b(?:from|join|update)\s+{_TABLES}\s+(?:where|as|join|group|order|limit|set|on|inner|left)\b)"
    rf"|(?i:\b(?:insert\s+into|delete\s+from)\s+{_TABLES}\b)"
    rf"|(?i:\b(?:create|alter|drop|truncate)\s+table\s+(?:if\s+(?:not\s+)?exists\s+)?{_TABLES}\b)",
)
SQL_ALLOWED = ("agenttel_server/platform/storage/", "agenttel_server/platform/telemetry_store/")
CLICKHOUSE_IMPORT = re.compile(r"^\s*(import|from)\s+clickhouse_connect\b", re.MULTILINE)
CLICKHOUSE_ALLOWED = ("agenttel_server/platform/telemetry_store/clickhouse/",)
# The store's reads that plan a range by its age: each takes the caller's now.
RANGE_READS = frozenset({
    "sli_series", "sli_breakdown", "sli_window", "sli_window_start", "sli_inside", "sli_first_request",
    "sli_last_bucket", "sli_retention_horizon", "sli_held_from", "span_retention_horizon", "metric_series",
    "find_spans", "count_spans", "k8s_metric_values", "k8s_events", "service_workloads", "k8s_pod_workloads",
    "k8s_workload_events", "k8s_metric_series", "service_clusters",
})
STORES = ("agenttel_server/platform/telemetry_store/",)


def _sources():
    for package in PACKAGES:
        if package.exists():
            yield from (p for p in package.rglob("*.py") if not SKIPPED_PARTS & set(p.parts))


def _relative(path: Path) -> str:
    return path.relative_to(BACKEND).as_posix() if path.is_relative_to(BACKEND) else path.as_posix()


def test_no_telemetry_sql_outside_the_stores():
    offenders = [
        f"{_relative(p)}: {m.group(0)}"
        for p in _sources()
        if not _relative(p).startswith(SQL_ALLOWED)
        for m in TELEMETRY_SQL.finditer(p.read_text())
    ]
    assert offenders == [], "query telemetry through TelemetryStore instead:\n" + "\n".join(offenders)


def test_no_clickhouse_client_outside_the_clickhouse_store():
    offenders = [
        _relative(p) for p in _sources()
        if not _relative(p).startswith(CLICKHOUSE_ALLOWED) and CLICKHOUSE_IMPORT.search(p.read_text())
    ]
    assert offenders == [], "only the ClickHouse telemetry store may import clickhouse_connect:\n" + "\n".join(offenders)


def test_the_sql_guard_catches_sql_in_any_case_and_skips_prose():
    for sql in ("SELECT * FROM spans", "select * from spans where tenant_id = $1",
                "insert into telemetry_events (id) values ($1)", "Delete From metrics_timeseries",
                "alter table spans add column x int", "SELECT 1 FROM spans s JOIN x",
                "INSERT INTO k8s_metric_points (id) VALUES ($1)", "SELECT uid FROM k8s_events"):
        assert TELEMETRY_SQL.search(sql), sql
    for prose in ("split a request into spans", "reads from spans that ended", "the spans table"):
        assert not TELEMETRY_SQL.search(prose), prose


def _store_reads_without_now(tree: ast.AST) -> list[int]:
    """Lines calling ``telemetry_store.<range read>`` (or ``….telemetry_store.<range read>``) with no ``now=``."""
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in RANGE_READS):
            continue
        receiver = node.func.value
        named = receiver.id if isinstance(receiver, ast.Name) else receiver.attr if isinstance(receiver, ast.Attribute) else ""
        if named == "telemetry_store" and not any(keyword.arg == "now" for keyword in node.keywords):
            found.append(node.lineno)
    return found


def test_every_range_read_passes_the_callers_now():
    """A 7-day window built from the caller's now and planned against the store's, read a moment later,
    starts just over 7 days back: whole hours from up to 59 minutes before it, or past a 7-day retention,
    the next whole hour. One read sees one clock."""
    offenders = [
        f"{_relative(p)}:{line}"
        for p in _sources()
        if not _relative(p).startswith(STORES)
        for line in _store_reads_without_now(ast.parse(p.read_text(), filename=str(p)))
    ]
    assert offenders == [], "pass the now the range was built from (now=...):\n" + "\n".join(offenders)


def test_the_now_guard_finds_a_read_without_one():
    tree = ast.parse(
        "await telemetry_store.sli_window(t, keys, now - w, now)\n"
        "await self.telemetry_store.sli_series(t, keys, a, b, step)\n"
        "await telemetry_store.sli_window(t, keys, now - w, now, now=now)\n"
        "await telemetry_store.history_start(t)\n"
        "await sli_window(t, keys, now - w, now, now=now)\n",
    )
    assert _store_reads_without_now(tree) == [1, 2]
