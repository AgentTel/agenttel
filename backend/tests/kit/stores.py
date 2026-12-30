"""The three telemetry stores, one at a time, and putting a scenario in one.

A test that uses ``each_store`` runs once on each: in memory, on Postgres and on ClickHouse. The store is
also the one behind ``telemetry_store``, so what goes through the proxy (ingest's passes, the agents, the SLO
reads) reads it too. ``clickhouse_store`` is in ``tests/telemetry_store/conftest.py``: such a test lives there.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import TelemetryStore
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from tests.kit.scenarios import Scenario


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def each_store(request) -> Iterator[TelemetryStore]:
    # Sync, so the async session fixtures behind it are set up outside a running loop.
    if request.param == "memory":
        store = MemoryTelemetryStore()
    elif request.param == "postgres":
        store = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        store = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


async def write(store: TelemetryStore, scenario: Scenario) -> None:
    """Everything the scenario sent, stored for its tenant."""
    await store.write_spans(scenario.tenant_id, scenario.spans)
    if scenario.metric_points:
        await store.write_metric_points(scenario.tenant_id, scenario.metric_points)
