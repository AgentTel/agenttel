"""The ClickHouse telemetry store. The only package that imports ``clickhouse_connect`` (import-linter)."""

from agenttel_server.platform.telemetry_store.clickhouse.migrate import MigrationError
from agenttel_server.platform.telemetry_store.clickhouse.store import ClickHouseTelemetryStore

__all__ = ["ClickHouseTelemetryStore", "MigrationError"]
