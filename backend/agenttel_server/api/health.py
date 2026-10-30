"""Health scoring API endpoints."""

from __future__ import annotations

import contextlib
import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import (
    HealthScoreDetailResponse,
    HealthScoresResponse,
    HealthSummaryResponse,
    HealthTrendResponse,
)
from agenttel_server.auth.dependencies import get_current_user, is_platform_admin
from agenttel_server.auth.models import UserResponse
from agenttel_server.core.health import health_scorer
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.plugins import loaded_plugins

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get(
    "/detail",
    response_model=dict,
    summary="Detailed platform health (requires auth)",
    description="Any signed-in user: the status, version, each store's status and backend, and "
    "when the caller's telemetry history starts. The platform admin also gets the install's "
    "numbers: table counts, Redis, tenants, agents, LLM, scheduler, ingestion and plugins.",
)
async def health_detail(user: UserResponse = Depends(get_current_user)) -> dict:
    """Authenticated detailed health check. No answer carries an exception's text: it goes to the log.

    ``history_from``: when the caller's tenant's telemetry history starts, null when it
    has none or the store can't answer.
    """
    from agenttel_server.config import settings
    from agenttel_server.platform.llm.base import llm_configured
    from agenttel_server.platform.llm.killswitch import get_killswitch

    db_ok = False
    try:
        async with storage.db.execute("SELECT 1") as cur:
            row = await cur.fetchone()
            db_ok = row is not None and row[0] == 1
    except Exception:
        db_ok = False

    # Telemetry may live in another store (ClickHouse): its outage degrades the
    # platform (no new SLIs, ingest answers 503) without taking the UI down.
    from agenttel_server.platform.telemetry_store import telemetry_store

    try:
        store_health = await telemetry_store.health()
        if not store_health.ok:
            logger.warning("Telemetry store unavailable: %s", store_health.detail)
        telemetry = {"status": "connected" if store_health.ok else "unavailable", "backend": store_health.backend}
    except Exception:
        logger.warning("Telemetry store health check failed", exc_info=True)
        telemetry = {"status": "unavailable", "backend": settings.telemetry_store}

    history_from = None
    if telemetry["status"] == "connected":
        try:
            start = await telemetry_store.history_start(get_tenant_id())
            history_from = start.isoformat() if start is not None else None
        except Exception:
            logger.warning("Telemetry history start unavailable for /api/health/detail", exc_info=True)

    # status() has no side effects; is_disabled would consume the cooldown probe.
    killswitch = get_killswitch().status()
    configured = llm_configured()
    llm_down = configured and killswitch["disabled"]

    from agenttel_server import __version__

    detail: dict = {
        "status": "ok" if db_ok and not llm_down and telemetry["status"] == "connected" else "degraded",
        "version": __version__,
        "telemetry_store": telemetry,
        "history_from": history_from,
        "database": {
            "status": "connected" if db_ok else "unavailable",
            "backend": settings.storage_backend,
        },
    }
    if is_platform_admin(user):
        await _add_install_detail(detail, killswitch, configured, llm_down)
    return detail


async def _add_install_detail(detail: dict, killswitch: dict, configured: bool, llm_down: bool) -> None:
    """What only the platform admin sees: numbers across every tenant, and how the install runs."""
    from agenttel_server.agents.registry import agent_registry
    from agenttel_server.agents.scheduler import agent_scheduler
    from agenttel_server.config import settings
    from agenttel_server.platform.ingest_stats import ingest_stats
    from agenttel_server.platform.redis_client import redis_client
    from agenttel_server.platform.retention import retention_policy

    all_agents = agent_registry.list_all()
    running = agent_registry.running_agents

    redis_ok = redis_client.available
    if redis_ok:
        try:
            await redis_client.client.ping()
        except Exception:
            redis_ok = False

    tenant_count = 0
    try:
        tenants = await storage.list_tenants()
        tenant_count = len(tenants)
    except Exception:
        pass

    table_counts: dict[str, int] = {}
    with contextlib.suppress(Exception):
        table_counts = await retention_policy.get_table_sizes(storage.db)

    llm_model = settings.llm_model
    llm_effort = settings.llm_reasoning_effort or None
    if settings.llm_provider == "anthropic":
        from agenttel_server.platform.llm.anthropic import DEFAULT_EFFORT, DEFAULT_MODEL

        llm_model = llm_model or DEFAULT_MODEL
        llm_effort = llm_effort or DEFAULT_EFFORT

    detail["database"]["table_counts"] = table_counts
    detail.update({
        "redis": {
            "status": "connected" if redis_ok else "unavailable",
            "configured": bool(settings.redis_url),
        },
        "tenants": {"count": tenant_count},
        "agents": {"total": len(all_agents), "running": len(running)},
        "llm": {
            "provider": settings.llm_provider,
            "model": llm_model or None,
            "effort": llm_effort,
            "configured": configured,
            "mode": "llm" if configured and not llm_down else "heuristic-fallback",
            # Its reason can hold the provider's error text.
            "killswitch": {"disabled": killswitch["disabled"], "disabled_at": killswitch["disabled_at"]},
        },
        "scheduler": {"running": agent_scheduler.is_running},
        "ingestion": await ingest_stats.get_stats() if ingest_stats else {},
        "plugins": [
            {"name": p.name, "version": p.version, "builtin": p.builtin}
            for p in loaded_plugins()
        ],
    })


@router.get(
    "/services",
    response_model=HealthScoresResponse,
    summary="Get all service health scores",
    description="Return composite health scores for all registered services.",
)
async def all_service_health() -> dict:
    """Return health scores for all registered services."""
    scores = await health_scorer.compute_all_scores()
    data = [hs.model_dump() for hs in scores.values()]
    return {"data": data, "error": None}


@router.get(
    "/scores",
    response_model=HealthScoresResponse,
    summary="Get all service health scores (alias)",
    description="Alias for GET /api/health/services — returns composite health "
    "scores for all registered services. This path matches the canonical "
    "spec definition.",
)
async def all_service_health_alias() -> dict:
    """Alias route: ``/api/health/scores`` → same result as ``/api/health/services``."""
    return await all_service_health()


@router.get(
    "/services/{service_name}",
    response_model=HealthScoreDetailResponse,
    summary="Get service health score",
    description="Return the composite health score with component breakdown "
    "for a single service. Reading it records nothing: the trend comes from the "
    "worker's hourly snapshots.",
)
async def service_health(service_name: str) -> dict:
    """Health score with component breakdown for a single service. A read writes
    nothing; the worker's hourly pass (``snapshot_all_tenants``) records the trend."""
    svc = await storage.get_service(service_name)
    if svc is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    score = await health_scorer.compute_score(service_name)
    return {"data": score.model_dump(), "error": None}


@router.get(
    "/services/{service_name}/trend",
    response_model=HealthTrendResponse,
    summary="Get service health trend",
    description="Return the health score trend for a service over the specified "
    "time window (default 24 hours, max 720 hours): the snapshots the worker "
    "records every hour.",
)
async def service_health_trend(
    service_name: str,
    hours: int = Query(default=24, ge=1, le=720),
) -> dict:
    """Return health score trend over the specified time window."""
    svc = await storage.get_service(service_name)
    if svc is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    trend = await health_scorer.get_health_trend(service_name, hours=hours)
    return {"data": trend, "error": None}


@router.get(
    "/summary",
    response_model=HealthSummaryResponse,
    summary="Get platform health summary",
    description="Return platform-wide health summary including average score, "
    "worst and best services, and counts by health status.",
)
async def platform_health_summary() -> dict:
    """Platform-wide health summary: avg score, worst services, counts by status."""
    scores = await health_scorer.compute_all_scores()

    if not scores:
        return {
            "data": {
                "total_services": 0,
                "average_score": 0.0,
                "status_counts": {},
                "worst_services": [],
                "best_services": [],
            },
            "error": None,
        }

    all_scores = list(scores.values())

    avg_score = sum(hs.overall_score for hs in all_scores) / len(all_scores)

    status_counts: dict[str, int] = {}
    for hs in all_scores:
        status_counts[hs.status] = status_counts.get(hs.status, 0) + 1

    sorted_by_score = sorted(all_scores, key=lambda h: h.overall_score)
    worst = [
        {"service_name": h.service_name, "score": h.overall_score, "status": h.status}
        for h in sorted_by_score[:5]
    ]
    best = [
        {"service_name": h.service_name, "score": h.overall_score, "status": h.status}
        for h in reversed(sorted_by_score[-5:])
    ]

    return {
        "data": {
            "total_services": len(all_scores),
            "average_score": round(avg_score, 2),
            "status_counts": status_counts,
            "worst_services": worst,
            "best_services": best,
        },
        "error": None,
    }
