"""ClickHouse for the telemetry store tests: a testcontainer, or CI's service container.

    CLICKHOUSE_TEST_URL set (CI) ──▶ use it, admin password from CLICKHOUSE_TEST_ADMIN_PASSWORD
    unset ─────────────────────────▶ start clickhouse/clickhouse-server at the pinned 26.8 patch

Never a developer's running stack: the tests use their own database
(``agenttel_test``) on their own server, and the ClickHouse store's migrations
run against it like a worker's would.
"""

from __future__ import annotations

import os
import time
import urllib.request

import pytest

CLICKHOUSE_IMAGE = "clickhouse/clickhouse-server:26.8.32.14"  # the pinned patch
ADMIN_USER = "agenttel_admin"
TEST_DATABASE = "agenttel_test"


def _wait_for_ping(url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{url}/ping", timeout=2) as response:  # noqa: S310 - test container
                if response.status == 200:
                    return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise RuntimeError(f"ClickHouse at {url} didn't answer /ping within {timeout:.0f}s")
        time.sleep(0.5)


@pytest.fixture(scope="session")
def _clickhouse():
    """(url, admin password) of a ClickHouse the tests own."""
    pytest.importorskip("clickhouse_connect")
    url = os.environ.get("CLICKHOUSE_TEST_URL")
    if url:
        yield url, os.environ.get("CLICKHOUSE_TEST_ADMIN_PASSWORD", "")
        return

    from testcontainers.core.container import DockerContainer

    password = "test-admin-password"
    container = (
        DockerContainer(CLICKHOUSE_IMAGE)
        .with_env("CLICKHOUSE_USER", ADMIN_USER)
        .with_env("CLICKHOUSE_PASSWORD", password)
        .with_env("CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT", "1")
        .with_exposed_ports(8123)
    )
    container.start()
    try:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(8123)}"
        _wait_for_ping(url)
        yield url, password
    finally:
        container.stop()


def make_clickhouse_store(pg, url: str, password: str, *, migrate: bool = True, database: str = TEST_DATABASE):
    from agenttel_server.models.telemetry_store import RetentionSettings
    from agenttel_server.platform.telemetry_store.clickhouse import ClickHouseTelemetryStore

    return ClickHouseTelemetryStore(
        pg,
        url=url,
        database=database,
        admin_user=ADMIN_USER,
        admin_password=password,
        migrate=migrate,
        retention=RetentionSettings(),
        async_insert_busy_timeout_ms=10,  # tests wait for every insert; keep that short
    )


@pytest.fixture(scope="session")
async def clickhouse_store(_clickhouse, _pg_storage):
    """One migrated ClickHouse store for the session (tests use fresh tenants)."""
    url, password = _clickhouse
    store = make_clickhouse_store(_pg_storage, url, password)
    await store.initialize()
    assert (await store.health()).ok, "the test ClickHouse store didn't connect"
    # Tests write telemetry from days ago, as on a store that has run for a while: move the
    # store's start back, or windows would start at this session's migration.
    from urllib.parse import urlsplit

    import clickhouse_connect

    parts = urlsplit(url)
    admin = await clickhouse_connect.get_async_client(
        host=parts.hostname, port=parts.port, username=ADMIN_USER, password=password, database=TEST_DATABASE,
    )
    try:
        await admin.command(
            "ALTER TABLE schema_migrations UPDATE applied_at = applied_at - INTERVAL 400 DAY "
            "WHERE 1 SETTINGS mutations_sync = 2",
        )
    finally:
        await admin.close()
    await store._connect()  # reads the start again
    yield store
    await store.close()
