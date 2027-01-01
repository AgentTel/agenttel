"""ClickHouse migrations and users. The worker role only.

    Postgres advisory lock TELEMETRY_SCHEMA_LOCK_KEY (ClickHouse has no locks or DDL transactions)
      │ CREATE DATABASE, schema_migrations
      │ each migrations/NNNN_*.sql not yet recorded: every statement (all IF NOT EXISTS,
      │   so a half-applied file reruns safely), then a row in schema_migrations
      │ every start: REMOVE TTL from each PARTITION_EXPIRY table that still has one
      │ users, every start: agenttel_ingest (INSERT on the raw tables), agenttel_reader
      ▼   (SELECT, readonly = 2, limits it can't raise); passwords from platform_secrets
    done

A failing statement raises MigrationError naming the file and the statement:
on a reachable ClickHouse that's a bug, so startup stops (decision 2A).
Never edit an applied file; add a new one.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agenttel_server.platform.storage.postgres import advisory_lock

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
# Next to SCHEMA_LOCK_KEY (7264801) and the SLI index lock (7264803).
TELEMETRY_SCHEMA_LOCK_KEY = 7264802

INGEST_USER = "agenttel_ingest"
READER_USER = "agenttel_reader"
READER_PROFILE = "agenttel_reader_profile"
RAW_TABLES = ("spans", "logs", "metric_points", "k8s_metric_points", "k8s_events")
# The tables the retention run expires (store.apply_retention), and the RetentionSettings field each
# follows: it drops every partition (a UTC day; a month for sli_hour and metric_points_hour) that
# ends before now less that many days. They carry no TTL. ClickHouse works out a part's expiry from
# the TTL when it writes the part, and keeps it; a day's parts stop merging once the day is over, so
# a changed TTL never reached the parts already there: data written under a longer retention
# outlived a shorter one, and data written under a shorter one was dropped before a longer one said.
PARTITION_EXPIRY = {
    "spans": "raw_days",
    "metric_points": "raw_days",
    "k8s_metric_points": "raw_days",
    "logs": "log_days",
    "k8s_events": "log_days",
    "sli_minute": "minute_rollup_days",
    "sli_hour": "hourly_rollup_days",
    "metric_points_hour": "hourly_rollup_days",
}

# Reader limits: agents get 10 s, the UI may ask for 30; the rest are caps.
# GROUP BY and ORDER BY spill to disk at half the memory cap, so a busy tenant's trace
# list (grouping an hour of spans by trace) finishes slower instead of failing.
READER_PROFILE_SETTINGS = """readonly = 2,
    max_execution_time = 10 MAX 30,
    max_memory_usage = 536870912 MAX 536870912,
    max_bytes_before_external_group_by = 268435456,
    max_bytes_before_external_sort = 268435456,
    max_result_rows = 100000 MAX 100000,
    result_overflow_mode = 'throw' CONST,
    max_threads = 2 MAX 2"""

_HAS_TTL = re.compile(r"\sTTL\s")  # in system.tables.engine_full; the settings are lower case
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PASSWORD = re.compile(r"^[A-Za-z0-9_-]{16,}$")
_FILE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


class MigrationError(RuntimeError):
    """A migration statement failed on a reachable ClickHouse."""

    def __init__(self, file: str, statement: str, cause: Exception) -> None:
        first_line = statement.strip().splitlines()[0][:120]
        super().__init__(f"ClickHouse migration {file} failed at: {first_line} ({cause})")
        self.file = file
        self.statement = statement


def identifier(value: str) -> str:
    """``value`` if it's a plain SQL identifier; DDL can't take bound parameters."""
    if not _IDENTIFIER.match(value):
        raise ValueError(f"{value!r} is not a plain identifier")
    return value


def migration_files() -> list[tuple[int, Path]]:
    files = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        match = _FILE.match(path.name)
        if match is None:
            raise ValueError(f"Migration file {path.name} isn't named NNNN_name.sql")
        files.append((int(match.group(1)), path))
    return files


def statements(sql: str, *, database: str, admin_user: str) -> list[str]:
    """A migration file's statements, with the database and definer filled in."""
    rendered = sql.replace("${DATABASE}", identifier(database)).replace("${ADMIN_USER}", identifier(admin_user))
    parts = re.split(r";[ \t]*$", rendered, flags=re.MULTILINE)
    result = []
    for part in parts:
        code = "\n".join(line for line in part.splitlines() if not line.strip().startswith("--")).strip()
        if code:
            result.append(code)
    return result


async def ttl_removals(admin: Any, database: str) -> list[str]:
    """REMOVE TTL for each PARTITION_EXPIRY table that still has one: 0001 created them with one.

    A change to table metadata only: no part is rewritten, and the expiry each part kept stops
    counting. Asked first, since REMOVE TTL fails on a table without one, so it reruns safely.
    """
    db = identifier(database)
    rows = (await admin.query(
        "SELECT name, engine_full FROM system.tables WHERE database = {db:String} AND name IN {names:Array(String)}",
        parameters={"db": db, "names": list(PARTITION_EXPIRY)},
    )).result_rows
    return [f"ALTER TABLE {db}.{identifier(name)} REMOVE TTL" for name, engine in sorted(rows) if _HAS_TTL.search(engine)]


def user_statements(*, database: str, ingest_password: str, reader_password: str) -> list[str]:
    """Create or update the two users; idempotent, so it runs on every worker start."""
    db = identifier(database)
    for password in (ingest_password, reader_password):
        if not _PASSWORD.match(password):  # passwords go into DDL text, so only safe characters
            raise ValueError("ClickHouse user passwords must be URL-safe random strings")
    sql = [
        f"CREATE USER IF NOT EXISTS {INGEST_USER} IDENTIFIED WITH sha256_password BY '{ingest_password}'",
        f"ALTER USER {INGEST_USER} IDENTIFIED WITH sha256_password BY '{ingest_password}'",
        *(f"GRANT INSERT ON {db}.{table} TO {INGEST_USER}" for table in RAW_TABLES),
        f"CREATE SETTINGS PROFILE IF NOT EXISTS {READER_PROFILE} SETTINGS {READER_PROFILE_SETTINGS}",
        f"ALTER SETTINGS PROFILE {READER_PROFILE} SETTINGS {READER_PROFILE_SETTINGS}",
        f"CREATE USER IF NOT EXISTS {READER_USER} IDENTIFIED WITH sha256_password BY '{reader_password}' "
        f"SETTINGS PROFILE '{READER_PROFILE}'",
        f"ALTER USER {READER_USER} IDENTIFIED WITH sha256_password BY '{reader_password}' "
        f"SETTINGS PROFILE '{READER_PROFILE}'",
        f"GRANT SELECT ON {db}.* TO {READER_USER}",
    ]
    return sql


async def run_migrations(
    admin: Any,
    pg_pool: Any,
    *,
    database: str,
    admin_user: str,
    ingest_password: str,
    reader_password: str,
) -> list[str]:
    """Apply pending migrations and the users under the Postgres lock; returns the files applied."""
    db = identifier(database)
    applied_now: list[str] = []
    async with pg_pool.acquire() as conn, advisory_lock(conn, TELEMETRY_SCHEMA_LOCK_KEY):
        await admin.command(f"CREATE DATABASE IF NOT EXISTS {db}")
        await admin.command(
            f"CREATE TABLE IF NOT EXISTS {db}.schema_migrations "
            "(version UInt32, name String, applied_at DateTime('UTC')) ENGINE = MergeTree ORDER BY version",
        )
        done = {row[0] for row in (await admin.query(f"SELECT version FROM {db}.schema_migrations")).result_rows}
        for version, path in migration_files():
            if version in done:
                continue
            for statement in statements(path.read_text(), database=db, admin_user=admin_user):
                try:
                    await admin.command(statement)
                except Exception as exc:
                    raise MigrationError(path.name, statement, exc) from exc
            await admin.insert(
                f"{db}.schema_migrations", [[version, path.name, datetime.now(timezone.utc)]],
                column_names=["version", "name", "applied_at"],
            )
            applied_now.append(path.name)
            logger.info("ClickHouse migration %s applied", path.name)
        for statement in await ttl_removals(admin, db):
            try:
                await admin.command(statement)
            except Exception as exc:
                raise MigrationError("ttl removal", statement, exc) from exc
            logger.info("ClickHouse: %s (the retention run drops its old partitions)", statement)
        for statement in user_statements(
            database=db, ingest_password=ingest_password, reader_password=reader_password,
        ):
            try:
                await admin.command(statement)
            except Exception as exc:
                # Only the code: the statement and the server's message can hold a password.
                cause = RuntimeError(f"ClickHouse error code {getattr(exc, 'code', None)}")
                raise MigrationError("users", statement.split(" BY ")[0], cause) from None
    return applied_now
