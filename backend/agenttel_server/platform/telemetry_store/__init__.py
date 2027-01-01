"""The telemetry store: spans, logs, metric points and the SLI series.

    from agenttel_server.platform.telemetry_store import telemetry_store

``telemetry_store`` is a proxy (the same pattern as ``storage``): startup sets
the real store with ``set_backend()``, tests swap in ``MemoryTelemetryStore``.
Which store is used comes from ``TELEMETRY_STORE``.
"""

from __future__ import annotations

import functools
import inspect
import time
from typing import Any

from agenttel_server.platform import prometheus
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryRetentionError,
    TelemetryStore,
    TelemetryStoreUnavailableError,
)


class _NotConfigured:
    """Placeholder until startup sets a store: every call says why it failed."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            "Telemetry store not initialized: call create_telemetry_store() and "
            "telemetry_store.set_backend() first",
        )


# Write latency by signal; every other call is only counted when it fails.
_WRITE_SIGNALS = {
    "write_spans": "spans",
    "write_logs": "logs",
    "write_metric_points": "metric_points",
    "write_k8s_metric_points": "k8s_metric_points",
    "write_k8s_events": "k8s_events",
}


def _measured(name: str, method: Any) -> Any:
    """``method`` with the store metrics: write latency, and failures by kind."""
    signal = _WRITE_SIGNALS.get(name)

    @functools.wraps(method)
    async def call(*args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        try:
            return await method(*args, **kwargs)
        except TelemetryStoreUnavailableError:
            prometheus.STORE_ERRORS.labels("unavailable").inc()
            raise
        except TelemetryQueryLimitError:
            prometheus.STORE_ERRORS.labels("query_limit").inc()
            raise
        except TelemetryRetentionError as exc:
            # A retention run tries every step, then raises once: each kind of store error it met counts
            # once, as when the first one stopped the run.
            for kind in exc.kinds:
                prometheus.STORE_ERRORS.labels(kind).inc()
            raise
        finally:
            if signal:
                prometheus.STORE_WRITE_SECONDS.labels(signal).observe(time.perf_counter() - started)

    return call


class TelemetryStoreProxy:
    """Delegates to the active ``TelemetryStore``, measuring its calls (platform/prometheus.py)."""

    def __init__(self, backend: Any) -> None:
        object.__setattr__(self, "_backend", backend)

    def set_backend(self, backend: Any) -> None:
        object.__setattr__(self, "_backend", backend)

    @property
    def backend(self) -> Any:
        return object.__getattribute__(self, "_backend")

    def __setattr__(self, name: str, value: Any) -> None:
        # A value set here would outlive set_backend() (and a test's monkeypatch undo).
        raise AttributeError(f"set {name!r} on telemetry_store.backend, not on the proxy")

    def __getattr__(self, name: str) -> Any:
        attr = getattr(object.__getattribute__(self, "_backend"), name)
        if not name.startswith("_") and inspect.iscoroutinefunction(attr):
            return _measured(name, attr)
        return attr

    def __repr__(self) -> str:
        return f"TelemetryStoreProxy(backend={type(self.backend).__name__})"


telemetry_store: Any = TelemetryStoreProxy(_NotConfigured())


def create_telemetry_store(storage_backend: Any, *, migrate: bool = True) -> TelemetryStore:
    """The store named by ``TELEMETRY_STORE``, built on the platform's Postgres storage.

    ``migrate``: this process owns schema work (index builds, migrations); only the worker role does.
    """
    from agenttel_server.config import settings

    kind = settings.telemetry_store.lower()
    if kind == "postgres":
        from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore

        # Retention runs (platform/retention.py), so raw spans older than this are gone.
        return PostgresTelemetryStore(
            storage_backend, build_index=migrate, retention_days=settings.retention_raw_days,
        )
    if kind == "clickhouse":
        from agenttel_server.models.telemetry_store import RetentionSettings
        from agenttel_server.platform.telemetry_store.clickhouse import ClickHouseTelemetryStore

        return ClickHouseTelemetryStore(
            storage_backend,
            url=settings.clickhouse_url,
            database=settings.clickhouse_database,
            admin_user=settings.clickhouse_admin_user,
            admin_password=settings.clickhouse_admin_password,
            migrate=migrate,
            retention=RetentionSettings(
                raw_days=settings.retention_raw_days,
                log_days=settings.retention_event_days,
                minute_rollup_days=settings.retention_rollup_days,
            ),
            async_insert_busy_timeout_ms=settings.clickhouse_async_insert_busy_timeout_ms,
            connector_limit=settings.ingest_max_inflight or None,  # the writer's pool only
        )
    if kind == "memory":
        from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore

        return MemoryTelemetryStore()
    raise RuntimeError(
        f"Unknown TELEMETRY_STORE {settings.telemetry_store!r}; use 'postgres' or 'clickhouse'",
    )


__all__ = [
    "TelemetryQueryLimitError",
    "TelemetryRequestError",
    "TelemetryStore",
    "TelemetryStoreProxy",
    "TelemetryStoreUnavailableError",
    "create_telemetry_store",
    "telemetry_store",
]
