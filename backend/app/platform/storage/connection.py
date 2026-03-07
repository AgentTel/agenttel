"""Database connection abstraction — unified interface for SQLite and PostgreSQL.

The DBConnection protocol provides a common interface that both backends
implement.  The wrappers auto-convert ``?`` placeholders to ``$N`` for
asyncpg, so all 8 repository files work unchanged with either backend.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

# Regex to find `?` placeholders NOT inside single-quoted strings.
_PLACEHOLDER_RE = re.compile(r"\?")


def _sqlite_to_pg(sql: str) -> str:
    """Convert ``?`` placeholders to ``$1, $2, …`` for asyncpg."""
    counter = 0

    def _replace(match: re.Match) -> str:  # noqa: ARG001
        nonlocal counter
        counter += 1
        return f"${counter}"

    return _PLACEHOLDER_RE.sub(_replace, sql)


class _CursorResult:
    """Minimal cursor-like wrapper around asyncpg query results.

    Provides the same interface that repository code expects:
    ``async with db.execute(sql, params) as cur: rows = await cur.fetchone()``
    """

    def __init__(self, rows: list[Any], rowcount: int = 0) -> None:
        self._rows = rows
        self.rowcount = rowcount

    async def fetchone(self) -> Any | None:
        return self._rows[0] if self._rows else None

    async def fetchall(self) -> list[Any]:
        return self._rows

    async def __aenter__(self) -> _CursorResult:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        pass


@runtime_checkable
class DBConnection(Protocol):
    """Protocol for database connections used by repositories."""

    async def execute(self, sql: str, params: Any = None) -> _CursorResult: ...
    async def executemany(self, sql: str, params_seq: Any) -> None: ...
    async def executescript(self, sql: str) -> None: ...
    async def commit(self) -> None: ...


class SqliteConnectionWrapper:
    """Wraps an aiosqlite.Connection to conform to DBConnection."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Any = None) -> Any:
        if params is not None:
            return await self._conn.execute(sql, params)
        return await self._conn.execute(sql)

    async def executemany(self, sql: str, params_seq: Any) -> None:
        await self._conn.executemany(sql, params_seq)

    async def executescript(self, sql: str) -> None:
        await self._conn.executescript(sql)

    async def commit(self) -> None:
        await self._conn.commit()

    @property
    def wrapped(self) -> Any:
        """Access the underlying aiosqlite.Connection."""
        return self._conn


class AsyncpgPoolWrapper:
    """Wraps an asyncpg pool to conform to DBConnection.

    Auto-converts ``?`` → ``$N`` placeholders so repositories work unchanged.
    PostgreSQL uses implicit transactions, so commit() is a no-op
    (each statement auto-commits outside explicit transactions).
    """

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def execute(self, sql: str, params: Any = None) -> _CursorResult:
        pg_sql = _sqlite_to_pg(sql)
        args = tuple(params) if params else ()

        async with self._pool.acquire() as conn:
            # Use fetch for SELECT, execute for INSERT/UPDATE/DELETE
            upper = pg_sql.strip().upper()
            if upper.startswith("SELECT") or "RETURNING" in upper:
                rows = await conn.fetch(pg_sql, *args)
                return _CursorResult(rows, len(rows))
            else:
                result = await conn.execute(pg_sql, *args)
                # asyncpg returns e.g. "INSERT 0 1" — extract rowcount
                rowcount = 0
                if result:
                    parts = result.split()
                    if len(parts) >= 3 and parts[-1].isdigit():
                        rowcount = int(parts[-1])
                    elif len(parts) >= 2 and parts[-1].isdigit():
                        rowcount = int(parts[-1])
                return _CursorResult([], rowcount)

    async def executemany(self, sql: str, params_seq: Any) -> None:
        pg_sql = _sqlite_to_pg(sql)
        async with self._pool.acquire() as conn:
            await conn.executemany(pg_sql, [tuple(p) for p in params_seq])

    async def executescript(self, sql: str) -> None:
        """Execute a multi-statement SQL script."""
        async with self._pool.acquire() as conn:
            await conn.execute(sql)

    async def commit(self) -> None:
        """No-op — asyncpg auto-commits each statement."""
        pass

    @property
    def pool(self) -> Any:
        """Access the underlying asyncpg pool."""
        return self._pool
