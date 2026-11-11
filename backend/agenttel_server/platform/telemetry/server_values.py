"""Server-computed values first, SDK values second.

The streaming pipeline writes ``computed_*`` metrics from the spans themselves;
the AgentTel SDK reports its own values as span attributes. Readers ask for the
plain name (``error_rate``, ``latency_p50_ms``, ``latency_p99_ms`` and their baselines) and get the
server's value when it has one, else the SDK's. Plain OpenTelemetry apps have
only server values; SDK users see no change until the server has data.

The latency pipeline writes 0 to mean "no spans in the window", so a zero computed
p50 or p99 counts as absent. A zero error rate is a real measurement.

``server_first`` is what a reader asks when it shows a value or decides on one: the
server's, else the SDK's, else None for no figure, never a 0 that reads as a measurement.

Pure functions, no imports from the rest of the platform: storage repositories
and agents can both use them.
"""

from __future__ import annotations

from collections.abc import Mapping

# plain name -> server-computed metric
SERVER_METRICS: dict[str, str] = {
    "error_rate": "computed_error_rate",
    "latency_p50_ms": "computed_latency_p50_ms",
    "latency_p95_ms": "computed_latency_p95_ms",
    "latency_p99_ms": "computed_latency_p99_ms",
    "throughput_rpm": "computed_throughput_rpm",
    "baseline_error_rate": "computed_baseline_error_rate",
    "baseline_latency_p99_ms": "computed_baseline_latency_p99_ms",
}
_ZERO_MEANS_ABSENT = frozenset({"computed_latency_p50_ms", "computed_latency_p95_ms", "computed_latency_p99_ms"})
# No request takes 0 ms: a latency percentile of 0, from the SDK or a stored row, is no figure.
LATENCIES = frozenset({"latency_p50_ms", "latency_p95_ms", "latency_p99_ms"})


def _server_value(metrics: Mapping[str, float], name: str) -> float | None:
    source = SERVER_METRICS.get(name)
    if source is None:
        return None
    value = metrics.get(source)
    if value is None or (source in _ZERO_MEANS_ABSENT and value == 0):
        return None
    return float(value)


def server_first(metrics: Mapping[str, float] | None, name: str) -> float | None:
    """``name``'s server-computed value if present, else the SDK's, else None: no figure.

    A latency percentile of 0 is no figure from either source.
    """
    if not metrics:
        return None
    server = _server_value(metrics, name)
    if server is not None:
        return server
    value = metrics.get(name)
    if value is None or (name in LATENCIES and value == 0):
        return None
    return float(value)


def operation_figure(operation: object, name: str) -> float | None:
    """``name`` of an operation as ``storage.get_operations`` gives it, which has put the server's
    figure first already, or None: a latency it holds as 0 is one it never had."""
    return server_first({name: getattr(operation, name)}, name)


def prefer_server(metrics: Mapping[str, float] | None, name: str, default: float = 0.0) -> float:
    """``server_first``, with ``default`` for no figure."""
    value = server_first(metrics, name)
    return default if value is None else value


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
