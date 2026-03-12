"""Database connection abstraction — unified interface for SQLite and PostgreSQL.

The DBConnection protocol provides a common interface that both backends
implement.  The wrappers auto-convert ``?`` placeholders to ``$N`` for
asyncpg, so all 8 repository files work unchanged with either backend.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


def _sqlite_to_pg(sql: str) -> str:
    """Convert ``?`` placeholders to ``$1, $2, …`` for asyncpg.

    Also rewrites SQLite-specific functions to PostgreSQL equivalents:
      - GROUP_CONCAT(DISTINCT x) → string_agg(DISTINCT x, ',')
      - GROUP_CONCAT(x)          → string_agg(x, ',')

    Skips ``?`` inside single-quoted string literals so that
    LIKE patterns and embedded text are preserved.
    """
    import re
    sql = re.sub(
        r"GROUP_CONCAT\(DISTINCT\s+(\w+)\)",
        r"string_agg(DISTINCT \1::text, ',')",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"GROUP_CONCAT\((\w+)\)",
        r"string_agg(\1::text, ',')",
        sql,
        flags=re.IGNORECASE,
    )
    result: list[str] = []
    counter = 0
    in_string = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'" and not in_string:
            in_string = True
            result.append(ch)
        elif ch == "'" and in_string:
            if i + 1 < len(sql) and sql[i + 1] == "'":
                result.append("''")
                i += 2
                continue
            in_string = False
            result.append(ch)
        elif ch == "?" and not in_string:
            counter += 1
            result.append(f"${counter}")
        else:
            result.append(ch)
        i += 1
    return "".join(result)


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


class _DualResult:
    """Wraps a coroutine to support both ``await expr`` and ``async with expr``.

    aiosqlite's ``Connection.execute()`` returns an object that works with
    both ``cursor = await conn.execute(sql)`` and
    ``async with conn.execute(sql) as cursor:``.  This class provides the
    same dual interface for the asyncpg pool wrapper so all existing
    repository code works unchanged.
    """

    def __init__(self, coro: Any) -> None:
        self._coro = coro

    def __await__(self) -> Any:
        return self._coro.__await__()

    async def __aenter__(self) -> _CursorResult:
        self._result = await self._coro
        return self._result

    async def __aexit__(self, *exc: Any) -> None:
        pass


@runtime_checkable
class DBConnection(Protocol):
    """Protocol for database connections used by repositories."""

    async def execute(self, sql: str, params: Any = None) -> _CursorResult: ...
    async def executemany(self, sql: str, params_seq: Any) -> None: ...
    async def executescript(self, sql: str) -> None: ...
    async def commit(self) -> None: ...


class _TransactionWrapper:
    """Wraps a single asyncpg connection inside a transaction."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Any = None) -> _DualResult:
        return _DualResult(self._do_execute(sql, params))

    async def _do_execute(self, sql: str, params: Any = None) -> _CursorResult:
        pg_sql = _sqlite_to_pg(sql)
        args = tuple(params) if params else ()
        upper = pg_sql.strip().upper()
        if upper.startswith(("SELECT", "WITH")) or "RETURNING" in upper:
            rows = await self._conn.fetch(pg_sql, *args)
            return _CursorResult(rows, len(rows))
        else:
            result = await self._conn.execute(pg_sql, *args)
            rowcount = 0
            if result:
                try:
                    parts = result.split()
                    if parts[-1].isdigit():
                        rowcount = int(parts[-1])
                except (IndexError, ValueError):
                    pass
            return _CursorResult([], rowcount)

    async def executemany(self, sql: str, params_seq: Any) -> None:
        pg_sql = _sqlite_to_pg(sql)
        await self._conn.executemany(pg_sql, [tuple(p) for p in params_seq])

    async def executescript(self, sql: str) -> None:
        await self._conn.execute(sql)

    async def commit(self) -> None:
        pass  # Transaction handles commit/rollback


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

    @contextlib.asynccontextmanager
    async def transaction(self):
        """SQLite implicit transaction -- yields self."""
        yield self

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

    def execute(self, sql: str, params: Any = None) -> _DualResult:
        """Execute a query and return a dual-purpose result.

        Supports both ``cursor = await db.execute(sql)`` and
        ``async with db.execute(sql) as cursor:`` patterns.
        """
        return _DualResult(self._do_execute(sql, params))

    async def _do_execute(self, sql: str, params: Any = None) -> _CursorResult:
        pg_sql = _sqlite_to_pg(sql)
        args = tuple(params) if params else ()

        async with self._pool.acquire() as conn:
            # Use fetch for SELECT/WITH (CTEs), execute for INSERT/UPDATE/DELETE
            upper = pg_sql.strip().upper()
            if upper.startswith(("SELECT", "WITH")) or "RETURNING" in upper:
                rows = await conn.fetch(pg_sql, *args)
                return _CursorResult(rows, len(rows))
            else:
                result = await conn.execute(pg_sql, *args)
                # asyncpg returns e.g. "INSERT 0 1" — extract rowcount
                rowcount = 0
                if result:
                    try:
                        parts = result.split()
                        if parts[-1].isdigit():
                            rowcount = int(parts[-1])
                    except (IndexError, ValueError):
                        logger.debug("Could not parse rowcount from: %s", result)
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

    @contextlib.asynccontextmanager
    async def transaction(self):
        """Execute multiple statements in a single ACID transaction."""
        async with self._pool.acquire() as conn, conn.transaction():
            yield _TransactionWrapper(conn)

    @property
    def pool(self) -> Any:
        """Access the underlying asyncpg pool."""
        return self._pool
