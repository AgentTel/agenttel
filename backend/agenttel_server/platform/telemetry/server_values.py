"""Server-computed values first, SDK values second.

The streaming pipeline writes ``computed_*`` metrics from the spans themselves;
the AgentTel SDK reports its own values as span attributes. Readers ask for the
plain name (``error_rate``, ``latency_p50_ms``, ``latency_p99_ms`` and their baselines) and get the
server's value when it has one, else the SDK's. Plain OpenTelemetry apps have
only server values; SDK users see no change until the server has data.

The latency pipeline writes 0 to mean "no spans in the window", so a zero computed
p50 or p99 counts as absent. A zero error rate is a real measurement.

Pure functions, no imports from the rest of the platform: storage repositories
and agents can both use them.
"""

from __future__ import annotations

from collections.abc import Mapping

# plain name -> server-computed metric
SERVER_METRICS: dict[str, str] = {
    "error_rate": "computed_error_rate",
    "latency_p50_ms": "computed_latency_p50_ms",
    "latency_p99_ms": "computed_latency_p99_ms",
    "throughput_rpm": "computed_throughput_rpm",
    "baseline_error_rate": "computed_baseline_error_rate",
    "baseline_latency_p99_ms": "computed_baseline_latency_p99_ms",
}
_ZERO_MEANS_ABSENT = frozenset({"computed_latency_p50_ms", "computed_latency_p99_ms"})


def _server_value(metrics: Mapping[str, float], name: str) -> float | None:
    source = SERVER_METRICS.get(name)
    if source is None:
        return None
    value = metrics.get(source)
    if value is None or (source in _ZERO_MEANS_ABSENT and value == 0):
        return None
    return float(value)


def prefer_server(metrics: Mapping[str, float] | None, name: str, default: float = 0.0) -> float:
    """``name``'s server-computed value if present, else the SDK's, else ``default``."""
    if not metrics:
        return default
    server = _server_value(metrics, name)
    if server is not None:
        return server
    value = metrics.get(name)
    return default if value is None else float(value)


def with_server_values(metrics: Mapping[str, float] | None) -> dict[str, float] | None:
    """A copy of ``metrics`` whose plain names hold server values where they exist."""
    if metrics is None:
        return None
    resolved = dict(metrics)
    for name in SERVER_METRICS:
        server = _server_value(metrics, name)
        if server is not None:
            resolved[name] = server
    return resolved
