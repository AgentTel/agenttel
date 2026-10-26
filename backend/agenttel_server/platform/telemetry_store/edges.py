"""Service edges from traces: the rule every store shares (#188).

As Jaeger's dependency graph and the OpenTelemetry Collector's servicegraph connector:

    CLIENT or PRODUCER span in A ──child──▶ SERVER or CONSUMER span in B, A != B
        └▶ an A → B call, counted by the client span's sampling weight
    a client span with no such child ──▶ a call to a leaf named by its attributes
        (LEAF_NAME_KEYS, first that's set): a database, a queue or an external API
    a child in the same service ──▶ no edge

A call failed when its client or server span is an error. Latency is the client
span's duration, what the caller waits, through the shared histogram, so every
store returns the same percentiles. Client spans are picked by their end time in
[start, end); their children may have ended up to CHILD_SLACK earlier.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from agenttel_server.models.telemetry_store import ServiceEdge
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.base import TelemetryRequestError
from agenttel_server.platform.telemetry_store.series import to_utc

CLIENT_KINDS = ("CLIENT", "PRODUCER")
SERVER_KINDS = ("SERVER", "CONSUMER")
MAX_EDGE_RANGE = timedelta(hours=1)
MAX_EDGES = 1000
CHILD_SLACK = timedelta(minutes=5)

# The attributes that name a leaf, first set wins (OTel semantic conventions; the last
# one is the pre-1.21 name of server.address).
LEAF_NAME_KEYS = (
    "peer.service", "db.namespace", "db.name", "db.system",
    "messaging.system", "server.address", "net.peer.name",
)


def edge_window(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """[start, end) in UTC; raises TelemetryRequestError for an empty range or one over an hour."""
    start, end = to_utc(start), to_utc(end)
    if end <= start:
        raise TelemetryRequestError("end must be after start")
    if end - start > MAX_EDGE_RANGE:
        raise TelemetryRequestError("service edges cover at most one hour")
    return start, end


def leaf(attributes: Mapping[str, Any]) -> tuple[str, str] | None:
    """(name, kind) of what a client span with no child called, or None when nothing names it."""
    name = next((str(value) for key in LEAF_NAME_KEYS if (value := attributes.get(key)) not in (None, "")), None)
    if name is None:
        return None
    if attributes.get("db.system") not in (None, ""):
        return name, "database"
    if attributes.get("messaging.system") not in (None, ""):
        return name, "messaging"
    return name, "external"


@dataclass
class EdgeCell:
    kind: str = "service"
    calls: float = 0.0
    errors: float = 0.0
    latency: dict[int, float] = field(default_factory=dict)


EdgeCells = dict[tuple[str, str], EdgeCell]


def add_call(
    cells: EdgeCells,
    source: str,
    callee: str | None,
    attributes: Mapping[str, Any],
    *,
    weight: float,
    failed: bool,
    duration_ms: float,
) -> None:
    """Count one client span; ``callee`` is its child's service when it has one."""
    if callee is not None:
        if callee == source:
            return
        target, kind = callee, "service"
    else:
        named = leaf(attributes)
        if named is None:
            return
        target, kind = named
    cell = cells.setdefault((source, target), EdgeCell(kind=kind))
    if kind == "service":
        cell.kind = "service"  # a target seen as a service is one, whatever else named it
    cell.calls += weight
    if failed:
        cell.errors += weight
    histogram.add(cell.latency, duration_ms, weight)


def assemble_edges(cells: EdgeCells, limit: int = MAX_EDGES) -> list[ServiceEdge]:
    """The edges, most calls first, at most ``limit``."""
    edges = [
        ServiceEdge(
            source=source, target=target, kind=cell.kind, calls=cell.calls, errors=cell.errors,
            latency_p50_ms=histogram.quantile(cell.latency, 0.5),
            latency_p99_ms=histogram.quantile(cell.latency, 0.99),
        )
        for (source, target), cell in cells.items()
        if cell.calls > 0
    ]
    edges.sort(key=lambda e: (-e.calls, e.source, e.target))
    return edges[:limit]
