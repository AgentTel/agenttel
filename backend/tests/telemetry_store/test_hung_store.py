"""A store that has hung: it accepts a connection and never answers. A read gives up in time.

The agents read one after another, and a hung read used to wait out the client's 300 s default.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from agenttel_server.platform.telemetry_store.base import TelemetryStoreUnavailableError
from agenttel_server.platform.telemetry_store.clickhouse.store import (
    READER_SEND_RECEIVE_TIMEOUT_SEC,
    ClickHouseTelemetryStore,
    _map_error,
)


@pytest.fixture
async def hung_port():
    held = []

    async def accept_and_say_nothing(reader, writer):
        held.append(writer)
        await reader.read()

    server = await asyncio.start_server(accept_and_say_nothing, "127.0.0.1", 0)
    yield server.sockets[0].getsockname()[1]
    for writer in held:
        writer.close()
    server.close()


def _store(port: int) -> ClickHouseTelemetryStore:
    store = object.__new__(ClickHouseTelemetryStore)
    store._host, store._port, store._secure = "127.0.0.1", port, False
    return store


async def test_a_client_gives_up_on_a_store_that_never_answers(hung_port):
    """What ``send_receive_timeout`` buys, on the real client: this one has a second of it."""
    started = time.monotonic()
    with pytest.raises(Exception) as caught:
        await _store(hung_port)._client("u", "p", None, send_receive_timeout=1)

    assert time.monotonic() - started < 15
    assert isinstance(_map_error(caught.value), TelemetryStoreUnavailableError)


async def test_only_the_reader_is_opened_with_the_short_timeout(monkeypatch):
    import clickhouse_connect

    seen = []

    async def client(**kwargs):
        seen.append(kwargs)
        return object()

    monkeypatch.setattr(clickhouse_connect, "get_async_client", client)
    store = _store(8123)
    await store._client("ingest", "p", "db", connector_limit=4)
    await store._client("reader", "p", "db", send_receive_timeout=READER_SEND_RECEIVE_TIMEOUT_SEC)

    assert "send_receive_timeout" not in seen[0]
    assert seen[1]["send_receive_timeout"] == READER_SEND_RECEIVE_TIMEOUT_SEC


def test_the_timeout_is_just_over_what_the_server_allows_a_reader():
    from agenttel_server.platform.telemetry_store.clickhouse.migrate import READER_PROFILE_SETTINGS

    assert "max_execution_time = 10 MAX 30" in READER_PROFILE_SETTINGS
    assert 30 < READER_SEND_RECEIVE_TIMEOUT_SEC <= 40


async def test_a_read_that_times_out_reads_as_unavailable():
    class Reader:
        async def query(self, *_a, **_k):
            raise TimeoutError("timed out")

    store = object.__new__(ClickHouseTelemetryStore)
    store._reader = Reader()

    with pytest.raises(TelemetryStoreUnavailableError):
        await store._query("SELECT 1", {})
