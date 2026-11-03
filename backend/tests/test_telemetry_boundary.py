"""Telemetry is read and written only through the telemetry store.

Two static guards over the core and any installed plugins:
- no SQL naming a telemetry table outside the store and storage layers
- no ClickHouse client import outside the ClickHouse store

The import-linter contract in ``.importlinter`` covers the core package too;
this test also covers installed plugins, which import-linter doesn't load.
"""

from __future__ import annotations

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
_TABLES = r"(spans|telemetry_events|metrics_timeseries|metrics_rollups)"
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
                "alter table spans add column x int", "SELECT 1 FROM spans s JOIN x"):
        assert TELEMETRY_SQL.search(sql), sql
    for prose in ("split a request into spans", "reads from spans that ended", "the spans table"):
        assert not TELEMETRY_SQL.search(prose), prose
