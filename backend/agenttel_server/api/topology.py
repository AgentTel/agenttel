"""Service topology API — graph of services, dependencies, and health."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)

router = APIRouter()

# ------------------------------------------------------------------ #
# Agent type — derived from the agent id
# ------------------------------------------------------------------ #

def _agent_type(agent_id: str) -> str:
    """'error-budget-agent' -> 'error_budget'."""
    return agent_id.removesuffix("-agent").replace("-", "_")


# ------------------------------------------------------------------ #
# Response models
# ------------------------------------------------------------------ #


class TopologyNodeResponse(BaseModel):
    """A node in the service topology graph."""

    id: str
    name: str
    tier: str
    health_score: float | None = None
    status: str
    error_rate: float = 0.0
    p99_latency_ms: float = 0.0
    throughput_rpm: float = 0.0
    operations_count: int = 0
    has_active_incident: bool = False
    active_incident_id: str | None = None
    slo_count: int = 0
    agent_coverage: list[str] = Field(default_factory=list)
    # "service", or for something that sends no spans: "database", "messaging", "external"
    kind: str = "service"


class TopologyEdgeResponse(BaseModel):
    """An edge (dependency) in the service topology graph."""

    source: str
    target: str
    requests_per_second: float = 0.0
    error_rate: float = 0.0
    p99_latency_ms: float = 0.0
    p50_latency_ms: float = 0.0
    has_regression: bool = False


class TopologySummaryResponse(BaseModel):
    """Summary statistics for the entire topology."""

    total_services: int = 0
    total_connections: int = 0
    critical_count: int = 0
    degraded_count: int = 0
    warning_count: int = 0
    healthy_count: int = 0
    avg_health: float = 0.0


class TopologyResponse(BaseModel):
    """Full topology graph with nodes, edges, and summary."""

    nodes: list[TopologyNodeResponse] = Field(default_factory=list)
    edges: list[TopologyEdgeResponse] = Field(default_factory=list)
    summary: TopologySummaryResponse = Field(default_factory=TopologySummaryResponse)


class TopologyEdgeDetailResponse(TopologyEdgeResponse):
    """Extended edge detail with per-operation breakdown and trends."""

    top_operations: list[dict] = Field(default_factory=list)
    volume_trend: list[float] = Field(default_factory=list)
    error_trend: list[float] = Field(default_factory=list)


# ------------------------------------------------------------------ #
# Helpers
# ------------------------------------------------------------------ #


# A measured edge counts while its last window is this recent (the derive pass measures
# edges from traces once a minute, #188).
MEASURED_FRESH = timedelta(minutes=10)
# An edge only ever measured (the SDK never declared it) leaves the map this long after its
# last call; a declared one stays.
MEASURED_EXPIRY = timedelta(hours=24)


def _shown(dep: Dependency, now: datetime) -> bool:
    """Whether an edge belongs on the map: declared, or measured within MEASURED_EXPIRY."""
    return dep.declared or (dep.measured_at is not None and now - dep.measured_at <= MEASURED_EXPIRY)


def _edge_values(dep: Dependency, now: datetime) -> dict:
    """An edge's numbers: measured from traces when recent, else what the SDK declared."""
    measured = (
        dep.measured_at is not None and dep.calls and dep.window_seconds
        and now - dep.measured_at <= MEASURED_FRESH
    )
    if measured:
        error_rate = (dep.errors or 0.0) / dep.calls
        return {
            "requests_per_second": round(dep.calls / dep.window_seconds, 2),
            "error_rate": round(error_rate, 4),
            "p99_latency_ms": round(dep.p99_ms or 0.0, 1),
            "p50_latency_ms": round(dep.p50_ms or 0.0, 1),
            "has_regression": error_rate > 0.05,
        }
    # Declared by the SDK only: no request rate; p50 is still estimated (UX pass, audit D15).
    return {
        "requests_per_second": 0.0,
        "error_rate": round(dep.error_rate, 4),
        "p99_latency_ms": round(dep.avg_latency_ms, 1),
        "p50_latency_ms": round(dep.avg_latency_ms * 0.6, 1),
        "has_regression": dep.error_rate > 0.05,
    }


def _health_status(score: float | None) -> str:
    """Derive a status label from a 0-100 health score."""
    if score is None:
        return "unknown"
    if score >= 90:
        return "healthy"
    if score >= 70:
        return "warning"
    if score >= 40:
        return "degraded"
    return "critical"


def _compute_health_score(error_rate: float, p99_latency_ms: float) -> float:
    """Compute a 0-100 health score from error rate and latency.

    Formula:
      - Start at 100
      - Subtract up to 50 points for error rate (linear: 5% error -> 50 pts)
      - Subtract up to 50 points for p99 latency (log curve, 5000ms -> 50 pts)
    """
    error_penalty = min(50.0, error_rate * 1000.0)  # 0.05 -> 50

    if p99_latency_ms <= 0:
        latency_penalty = 0.0
    else:
        # Log scale: 100ms -> ~10, 1000ms -> ~33, 5000ms -> ~50
        latency_penalty = min(50.0, math.log10(max(1.0, p99_latency_ms)) * 14.7)

    return round(max(0.0, 100.0 - error_penalty - latency_penalty), 1)


async def _get_agent_coverage() -> dict[str, list[str]]:
    """Determine which agent types are relevant for each service.

    Since all built-in agents run globally across all services, we check
    which agents are currently running and report them as covering every
    service.  This provides an accurate view of agent coverage.
    """
    coverage: dict[str, list[str]] = {}
    running_types: list[str] = []

    for agent_info in agent_registry.list_all():
        # Platform agents only; user-defined custom agents are not listed here.
        if isinstance(agent_registry.get(agent_info.id), CustomAgent):
            continue
        if agent_info.status.value in ("running", "idle"):
            running_types.append(_agent_type(agent_info.id))

    # All services get the same global agent coverage
    # We return the running types so the caller can assign them per-service
    coverage["_global"] = sorted(running_types)
    return coverage


# ------------------------------------------------------------------ #
# GET /api/topology
# ------------------------------------------------------------------ #


@router.get(
    "",
    summary="Get service topology graph",
    description="Returns the full service topology including nodes (services), "
    "edges (dependencies), health scores, incident status, SLO counts, "
    "and agent coverage for visualization.",
)
async def get_topology() -> dict:
    """Build and return the complete service topology graph."""

    # 1. Fetch all services
    services = await storage.list_services()

    # 2. Build lookup structures
    service_names = [s.name for s in services]

    # 3. Fetch health data for all services (batch via operations + metrics)
    health_by_service: dict[str, dict] = {}
    for svc in services:
        try:
            health = await query_engine.get_service_health(svc.name)
            health_by_service[svc.name] = health
        except Exception:
            logger.debug("Failed to fetch health for %s", svc.name)

    # 4. Fetch active incidents — find which services have active incidents
    active_incidents = await storage.list_incidents(
        status="active", limit=500,
    )
    incidents_by_service: dict[str, str] = {}
    for inc in active_incidents:
        # Keep the first (most recent) active incident per service
        if inc.service_name not in incidents_by_service:
            incidents_by_service[inc.service_name] = inc.id

    # 5. Fetch SLO counts per service
    slo_counts: dict[str, int] = {}
    for name in service_names:
        try:
            count = await storage.count_slos(service_name=name)
            slo_counts[name] = count
        except Exception:
            slo_counts[name] = 0

    # 6. Compute agent coverage
    agent_coverage = await _get_agent_coverage()
    global_coverage = agent_coverage.get("_global", [])

    # 7. Build nodes
    nodes: list[TopologyNodeResponse] = []
    health_scores: list[float] = []

    for svc in services:
        health = health_by_service.get(svc.name, {})
        ops = await storage.get_operations(svc.name)

        # Aggregate error rate and latency across operations
        total_error_rate = 0.0
        max_p99 = 0.0
        total_throughput = 0.0

        for op in ops:
            total_error_rate += op.error_rate
            max_p99 = max(max_p99, op.latency_p99_ms)
            total_throughput += op.throughput_rpm

        avg_error_rate = total_error_rate / len(ops) if ops else 0.0
        operations_count = health.get("operations", len(ops))

        # Compute health score
        score = _compute_health_score(avg_error_rate, max_p99)
        status = _health_status(score)
        health_scores.append(score)

        has_incident = svc.name in incidents_by_service
        incident_id = incidents_by_service.get(svc.name)

        nodes.append(
            TopologyNodeResponse(
                id=svc.name,
                name=svc.name,
                tier=svc.tier,
                health_score=score,
                status=status,
                error_rate=round(avg_error_rate, 4),
                p99_latency_ms=round(max_p99, 1),
                throughput_rpm=round(total_throughput, 1),
                operations_count=operations_count,
                has_active_incident=has_incident,
                active_incident_id=incident_id,
                slo_count=slo_counts.get(svc.name, 0),
                agent_coverage=global_coverage,
            )
        )

    # 8. Build edges from service dependencies (measured from traces, or declared by the SDK)
    edges: list[TopologyEdgeResponse] = []
    seen_edges: set = set()
    node_ids = {n.id for n in nodes}
    now = datetime.now(timezone.utc)

    for svc in services:
        for dep in svc.dependencies:
            edge_key = (dep.source, dep.target)
            if edge_key in seen_edges or not _shown(dep, now):
                continue
            seen_edges.add(edge_key)

            # Add external dependency targets as infrastructure nodes
            if dep.target not in node_ids:
                node_ids.add(dep.target)
                nodes.append(
                    TopologyNodeResponse(
                        id=dep.target,
                        name=dep.target,
                        tier="background",
                        health_score=None,
                        status="unknown",
                        error_rate=0.0,
                        p99_latency_ms=0.0,
                        throughput_rpm=0.0,
                        operations_count=0,
                        has_active_incident=False,
                        active_incident_id=None,
                        slo_count=0,
                        agent_coverage=[],
                        kind=dep.kind if dep.kind and dep.kind != "service" else "external",
                    )
                )

            edges.append(TopologyEdgeResponse(source=dep.source, target=dep.target, **_edge_values(dep, now)))

    # 9. Compute summary
    critical_count = sum(1 for n in nodes if n.status == "critical")
    degraded_count = sum(1 for n in nodes if n.status == "degraded")
    warning_count = sum(1 for n in nodes if n.status == "warning")
    healthy_count = sum(1 for n in nodes if n.status == "healthy")
    avg_health = (
        round(sum(health_scores) / len(health_scores), 1) if health_scores else 0.0
    )

    summary = TopologySummaryResponse(
        total_services=len(nodes),
        total_connections=len(edges),
        critical_count=critical_count,
        degraded_count=degraded_count,
        warning_count=warning_count,
        healthy_count=healthy_count,
        avg_health=avg_health,
    )

    topology = TopologyResponse(
        nodes=nodes,
        edges=edges,
        summary=summary,
    )

    return {"data": topology.model_dump(), "error": None}


# ------------------------------------------------------------------ #
# GET /api/topology/edge/{source}/{target}
# ------------------------------------------------------------------ #


@router.get(
    "/edge/{source}/{target}",
    summary="Get edge detail between two services",
    description="Returns detailed dependency information between two services "
    "including per-operation breakdown and 24-hour volume/error trends.",
)
async def get_edge_detail(source: str, target: str) -> dict:
    """Return detailed metrics for the dependency edge source -> target."""

    # 1. Find the dependency
    source_service = await storage.get_service(source)
    if source_service is None:
        raise HTTPException(
            status_code=404, detail=f"Source service '{source}' not found"
        )

    dep = None
    for d in source_service.dependencies:
        if d.target == target and _shown(d, datetime.now(timezone.utc)):
            dep = d
            break

    if dep is None:
        raise HTTPException(
            status_code=404,
            detail=f"No dependency edge found from '{source}' to '{target}'",
        )

    # 2. Get operations for the source service and find those calling the target
    operations = await storage.get_operations(source)

    # Build top operations sorted by throughput (rps), max 10
    top_ops: list[dict] = []
    for op in operations:
        rps = round(op.throughput_rpm / 60.0, 2) if op.throughput_rpm > 0 else 0.0
        top_ops.append({"operation": op.name, "rps": rps})

    top_ops.sort(key=lambda x: x["rps"], reverse=True)
    top_ops = top_ops[:10]

    # 3. Generate 24 hourly trend buckets
    #    Use actual timeseries data if available, otherwise generate
    #    synthetic trends based on current metrics.
    volume_trend: list[float] = []
    error_trend: list[float] = []

    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)

    try:
        # Hourly SLI buckets for the source service over the last day. Use them
        # once at least half the hours have traffic.
        key = OperationKey(source, None)
        series = (await telemetry_store.sli_series(
            get_tenant_id(), [key], since, now, timedelta(hours=1),
        ))[key]
        hours = series.buckets[-24:]
        if sum(1 for b in hours if b.total > 0) >= 12:
            volume_trend = [round(b.total / 60.0, 1) for b in hours]
            error_trend = [round(b.errors / b.total, 4) if b.total > 0 else 0.0 for b in hours]
    except Exception:
        logger.debug("SLI series unavailable for %s -> %s, using current values", source, target)

    # If no timeseries data, fill 24 buckets with current values
    if not volume_trend:
        current_throughput = sum(op.throughput_rpm for op in operations)
        volume_trend = [round(current_throughput, 1)] * 24

    if not error_trend:
        avg_error = (
            sum(op.error_rate for op in operations) / len(operations) if operations else 0.0
        )
        error_trend = [round(avg_error, 4)] * 24

    values = _edge_values(dep, now)
    if not values["requests_per_second"] and operations:
        # Not measured from traces: the source's throughput, as before.
        values["requests_per_second"] = round(sum(op.throughput_rpm for op in operations) / 60.0, 2)
    detail = TopologyEdgeDetailResponse(
        source=dep.source,
        target=dep.target,
        **values,
        top_operations=top_ops,
        volume_trend=volume_trend,
        error_trend=error_trend,
    )

    return {"data": detail.model_dump(), "error": None}
