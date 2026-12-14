"""Service topology API — graph of services, dependencies, and health."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.api.time_range import requested_range
from agenttel_server.core.health import health_scorer, status_from_score
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.service_summary import summarize_services
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.time_range import TimeRange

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
    """A node in the service topology graph.

    A service's status and numbers are its summary over the range (platform/service_summary.py),
    as on the Services pages and the Report. ``error_rate`` and ``p99_latency_ms`` are 0 when
    the range had no requests (``requests_per_second`` 0) and ``throughput_rpm`` is
    ``requests_per_second`` × 60. A node for something that sends no spans has status "unknown".
    """

    id: str
    name: str
    tier: str
    health_score: float | None = None
    status: str
    status_since: datetime | None = None
    error_rate: float = 0.0
    p99_latency_ms: float = 0.0
    throughput_rpm: float = 0.0
    requests_per_second: float | None = None
    requests: float | None = None  # how many over the range, as the summary has it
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
    # How many calls the measured window held; null when traces haven't shown the edge lately
    requests: float | None = None
    error_rate: float = 0.0
    p99_latency_ms: float = 0.0
    p50_latency_ms: float = 0.0
    has_regression: bool = False
    # Measured from traces within MEASURED_FRESH (the numbers above are measured, not declared)
    seen: bool = False
    # Named by the SDK (agenttel.dependency.*); an edge only ever seen in traces is not
    declared: bool = True
    # When traces last showed a call on this edge; null if they never have
    last_seen: datetime | None = None


class TopologySummaryResponse(BaseModel):
    """Summary statistics for the entire topology.

    ``status_counts``: services by status (zeros left out). The four ``*_count`` fields
    count the health score's bands (critical, degraded, warning, healthy).
    """

    total_services: int = 0
    total_connections: int = 0
    critical_count: int = 0
    degraded_count: int = 0
    warning_count: int = 0
    healthy_count: int = 0
    avg_health: float = 0.0
    status_counts: dict[str, int] = Field(default_factory=dict)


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
# edges from traces once a minute).
MEASURED_FRESH = timedelta(minutes=10)
# An edge only ever measured (the SDK never declared it) leaves the map this long after its
# last call; a declared one stays.
MEASURED_EXPIRY = timedelta(hours=24)


def _shown(dep: Dependency, now: datetime) -> bool:
    """Whether an edge belongs on the map: declared, or measured within MEASURED_EXPIRY."""
    return dep.declared or (dep.measured_at is not None and now - dep.measured_at <= MEASURED_EXPIRY)


def _edge_values(dep: Dependency, now: datetime) -> dict:
    """An edge's numbers (measured from traces when recent, else what the SDK declared) and
    where they came from."""
    seen = bool(
        dep.measured_at is not None and dep.calls and dep.window_seconds
        and now - dep.measured_at <= MEASURED_FRESH
    )
    source = {"seen": seen, "declared": dep.declared, "last_seen": dep.measured_at}
    if seen:
        error_rate = (dep.errors or 0.0) / dep.calls
        return {
            "requests_per_second": round(dep.calls / dep.window_seconds, 2),
            "requests": dep.calls,
            "error_rate": round(error_rate, 4),
            "p99_latency_ms": round(dep.p99_ms or 0.0, 1),
            "p50_latency_ms": round(dep.p50_ms or 0.0, 1),
            "has_regression": error_rate > 0.05,
            **source,
        }
    # Declared by the SDK only: no request rate; p50 is still estimated.
    return {
        "requests_per_second": 0.0,
        "error_rate": round(dep.error_rate, 4),
        "p99_latency_ms": round(dep.avg_latency_ms, 1),
        "p50_latency_ms": round(dep.avg_latency_ms * 0.6, 1),
        "has_regression": dep.error_rate > 0.05,
        **source,
    }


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
    "and agent coverage for visualization. A service's status and numbers are its "
    "summary over the range (from/to or window, default the last hour).",
)
async def get_topology(time_range: TimeRange = Depends(requested_range)) -> dict:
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

    # 7. Build nodes. Status, numbers and health are each service's summary (the Services pages
    # and the Report read the same one; its health is the shared scorer's, judged against the
    # range's requests), so they never disagree.
    scores = await health_scorer.compute_all_scores()
    summaries = await summarize_services(services, time_range, scores=scores)
    nodes: list[TopologyNodeResponse] = []
    health_scores: list[float] = []
    health_bands: dict[str, int] = {}

    for svc in services:
        health = health_by_service.get(svc.name, {})
        service_summary = summaries[svc.name]
        operations_count = (
            health["operations"] if "operations" in health else len(await storage.get_operations(svc.name))
        )

        score = service_summary.health_score
        if score is not None:
            health_scores.append(score)
            band = status_from_score(score)
            health_bands[band] = health_bands.get(band, 0) + 1

        has_incident = svc.name in incidents_by_service
        incident_id = incidents_by_service.get(svc.name)

        nodes.append(
            TopologyNodeResponse(
                id=svc.name,
                name=svc.name,
                tier=svc.tier,
                health_score=score,
                status=service_summary.status,
                status_since=service_summary.status_since,
                error_rate=service_summary.error_rate or 0.0,
                p99_latency_ms=service_summary.p99_ms or 0.0,
                throughput_rpm=round((service_summary.requests_per_second or 0.0) * 60, 1),
                requests_per_second=service_summary.requests_per_second,
                requests=service_summary.requests,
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
    avg_health = (
        round(sum(health_scores) / len(health_scores), 1) if health_scores else 0.0
    )
    status_counts: dict[str, int] = {}
    for s in summaries.values():
        status_counts[s.status] = status_counts.get(s.status, 0) + 1

    summary = TopologySummaryResponse(
        total_services=len(nodes),
        total_connections=len(edges),
        critical_count=health_bands.get("critical", 0),
        degraded_count=health_bands.get("degraded", 0),
        warning_count=health_bands.get("warning", 0),
        healthy_count=health_bands.get("healthy", 0),
        avg_health=avg_health,
        status_counts=status_counts,
    )

    topology = TopologyResponse(
        nodes=nodes,
        edges=edges,
        summary=summary,
    )

    return {"data": topology.model_dump(mode="json"), "error": None}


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
            get_tenant_id(), [key], since, now, timedelta(hours=1), all_spans=True, now=now,  # a service's traffic, not an SLI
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

    return {"data": detail.model_dump(mode="json"), "error": None}
