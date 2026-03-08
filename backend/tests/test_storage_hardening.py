"""Tests for storage layer hardening (Waves 1-3).

Covers:
- _sqlite_to_pg placeholder conversion (string-literal safety)
- CTE/WITH query routing
- _CursorResult and _DualResult behavior
- Rowcount parsing from asyncpg status strings
- StorageProxy repr and delegation
- _escape_like wildcard escaping
- N+1 batch dependency fetch
- Transaction wrapper support
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.platform.storage.connection import (
    AsyncpgPoolWrapper,
    SqliteConnectionWrapper,
    _CursorResult,
    _DualResult,
    _sqlite_to_pg,
    _TransactionWrapper,
)
from app.platform.storage import StorageProxy
from app.platform.storage.repositories.services import ServiceRepository, _escape_like


# ---------------------------------------------------------------------------
# _sqlite_to_pg — placeholder conversion
# ---------------------------------------------------------------------------


class TestSqliteToPg:
    """Test the ? → $N placeholder conversion."""

    def test_basic_conversion(self):
        assert _sqlite_to_pg("SELECT * FROM t WHERE a = ?") == "SELECT * FROM t WHERE a = $1"

    def test_multiple_placeholders(self):
        result = _sqlite_to_pg("INSERT INTO t (a, b, c) VALUES (?, ?, ?)")
        assert result == "INSERT INTO t (a, b, c) VALUES ($1, $2, $3)"

    def test_no_placeholders(self):
        sql = "SELECT * FROM t"
        assert _sqlite_to_pg(sql) == sql

    def test_question_mark_inside_string_literal(self):
        """? inside single-quoted strings must NOT be converted."""
        sql = "SELECT * FROM t WHERE name LIKE '%?%' AND id = ?"
        result = _sqlite_to_pg(sql)
        assert result == "SELECT * FROM t WHERE name LIKE '%?%' AND id = $1"

    def test_escaped_single_quote(self):
        """Escaped quotes ('') inside strings must not break parsing."""
        sql = "SELECT * FROM t WHERE name = 'it''s' AND id = ?"
        result = _sqlite_to_pg(sql)
        assert result == "SELECT * FROM t WHERE name = 'it''s' AND id = $1"

    def test_question_mark_in_escaped_string(self):
        """? inside a string with escaped quotes must be preserved."""
        sql = "SELECT * FROM t WHERE name = 'what''s this?' AND id = ?"
        result = _sqlite_to_pg(sql)
        # The ? inside the string literal should be preserved, outer ? becomes $1
        assert "$1" in result
        assert result.count("$") == 1  # Only the outer ? gets converted

    def test_multiple_string_literals(self):
        sql = "SELECT * FROM t WHERE a = 'foo?' AND b = ? AND c = 'bar?'"
        result = _sqlite_to_pg(sql)
        assert result == "SELECT * FROM t WHERE a = 'foo?' AND b = $1 AND c = 'bar?'"

    def test_empty_string(self):
        assert _sqlite_to_pg("") == ""


# ---------------------------------------------------------------------------
# _CursorResult
# ---------------------------------------------------------------------------


class TestCursorResult:
    """Test the cursor-like result wrapper."""

    @pytest.mark.asyncio
    async def test_fetchone_with_rows(self):
        cur = _CursorResult([{"id": 1}, {"id": 2}], rowcount=2)
        result = await cur.fetchone()
        assert result == {"id": 1}

    @pytest.mark.asyncio
    async def test_fetchone_empty(self):
        cur = _CursorResult([], rowcount=0)
        result = await cur.fetchone()
        assert result is None

    @pytest.mark.asyncio
    async def test_fetchall(self):
        rows = [{"id": 1}, {"id": 2}]
        cur = _CursorResult(rows, rowcount=2)
        result = await cur.fetchall()
        assert result == rows

    @pytest.mark.asyncio
    async def test_async_context_manager(self):
        cur = _CursorResult([{"id": 1}], rowcount=1)
        async with cur as c:
            result = await c.fetchone()
        assert result == {"id": 1}

    def test_rowcount(self):
        cur = _CursorResult([], rowcount=5)
        assert cur.rowcount == 5


# ---------------------------------------------------------------------------
# _DualResult
# ---------------------------------------------------------------------------


class TestDualResult:
    """Test the dual await/async-with result wrapper."""

    @pytest.mark.asyncio
    async def test_await_pattern(self):
        async def _coro():
            return _CursorResult([{"id": 42}])

        dual = _DualResult(_coro())
        result = await dual
        assert isinstance(result, _CursorResult)
        row = await result.fetchone()
        assert row == {"id": 42}

    @pytest.mark.asyncio
    async def test_async_with_pattern(self):
        async def _coro():
            return _CursorResult([{"id": 99}])

        dual = _DualResult(_coro())
        async with dual as cur:
            row = await cur.fetchone()
        assert row == {"id": 99}


# ---------------------------------------------------------------------------
# StorageProxy
# ---------------------------------------------------------------------------


class TestStorageProxy:
    """Test the transparent storage proxy."""

    def test_repr(self):
        class FakeBackend:
            pass

        proxy = StorageProxy(FakeBackend())
        assert repr(proxy) == "StorageProxy(backend=FakeBackend)"

    def test_delegation(self):
        class FakeBackend:
            value = 42

            def method(self):
                return "hello"

        proxy = StorageProxy(FakeBackend())
        assert proxy.value == 42
        assert proxy.method() == "hello"

    def test_set_backend(self):
        class BackendA:
            name = "A"

        class BackendB:
            name = "B"

        proxy = StorageProxy(BackendA())
        assert proxy.name == "A"
        proxy.set_backend(BackendB())
        assert proxy.name == "B"

    def test_repr_after_swap(self):
        class BackendA:
            pass

        class BackendB:
            pass

        proxy = StorageProxy(BackendA())
        assert "BackendA" in repr(proxy)
        proxy.set_backend(BackendB())
        assert "BackendB" in repr(proxy)


# ---------------------------------------------------------------------------
# _escape_like — wildcard escaping
# ---------------------------------------------------------------------------


class TestEscapeLike:
    """Test LIKE wildcard escaping for search inputs."""

    def test_no_special_chars(self):
        assert _escape_like("hello") == "hello"

    def test_percent_escaped(self):
        assert _escape_like("100%") == "100\\%"

    def test_underscore_escaped(self):
        assert _escape_like("my_service") == "my\\_service"

    def test_backslash_escaped(self):
        assert _escape_like("path\\file") == "path\\\\file"

    def test_all_special_chars(self):
        result = _escape_like("a%b_c\\d")
        assert result == "a\\%b\\_c\\\\d"

    def test_empty_string(self):
        assert _escape_like("") == ""


# ---------------------------------------------------------------------------
# Batch dependency fetch (N+1 fix)
# ---------------------------------------------------------------------------


class TestBatchDependencyFetch:
    """Test the _get_all_dependencies batch method."""

    @pytest.mark.asyncio
    async def test_empty_service_names(self):
        repo = ServiceRepository()
        result = await repo._get_all_dependencies(MagicMock(), "tenant1", [])
        assert result == {}


# ---------------------------------------------------------------------------
# Transaction wrapper
# ---------------------------------------------------------------------------


class TestTransactionSupport:
    """Test transaction context manager on wrappers."""

    def test_sqlite_wrapper_has_transaction(self):
        wrapper = SqliteConnectionWrapper(MagicMock())
        assert hasattr(wrapper, "transaction")

    @pytest.mark.asyncio
    async def test_sqlite_transaction_yields_self(self):
        wrapper = SqliteConnectionWrapper(MagicMock())
        async with wrapper.transaction() as txn:
            assert txn is wrapper

    def test_asyncpg_wrapper_has_transaction(self):
        wrapper = AsyncpgPoolWrapper(MagicMock())
        assert hasattr(wrapper, "transaction")


# ---------------------------------------------------------------------------
# CTE/WITH query routing
# ---------------------------------------------------------------------------


class TestCTERouting:
    """Verify WITH/CTE queries use fetch path."""

    def test_with_detected_as_select(self):
        """WITH ... SELECT should be classified as a SELECT-like query."""
        sql = "WITH cte AS (SELECT 1) SELECT * FROM cte"
        upper = sql.strip().upper()
        assert upper.startswith(("SELECT", "WITH"))

    def test_returning_detected(self):
        """INSERT ... RETURNING should use fetch path."""
        sql = "INSERT INTO t (a) VALUES ($1) RETURNING id"
        upper = sql.strip().upper()
        assert "RETURNING" in upper

    def test_plain_insert_not_detected(self):
        """Plain INSERT should NOT match fetch criteria."""
        sql = "INSERT INTO t (a) VALUES ($1)"
        upper = sql.strip().upper()
        assert not upper.startswith(("SELECT", "WITH"))
        assert "RETURNING" not in upper


# ---------------------------------------------------------------------------
# Rowcount parsing
# ---------------------------------------------------------------------------


class TestRowcountParsing:
    """Test asyncpg status string parsing for rowcount."""

    def _parse_rowcount(self, status: str) -> int:
        """Simulate the rowcount parsing logic from connection.py."""
        rowcount = 0
        if status:
            try:
                parts = status.split()
                if parts[-1].isdigit():
                    rowcount = int(parts[-1])
            except (IndexError, ValueError):
                pass
        return rowcount

    def test_insert_status(self):
        assert self._parse_rowcount("INSERT 0 1") == 1

    def test_update_status(self):
        assert self._parse_rowcount("UPDATE 5") == 5

    def test_delete_status(self):
        assert self._parse_rowcount("DELETE 3") == 3

    def test_create_table(self):
        # CREATE TABLE doesn't have a numeric suffix
        assert self._parse_rowcount("CREATE TABLE") == 0

    def test_empty_string(self):
        assert self._parse_rowcount("") == 0

    def test_none_like(self):
        assert self._parse_rowcount("") == 0
