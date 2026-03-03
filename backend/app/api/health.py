"""Health scoring API endpoints."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.core.health import health_scorer
from app.data.storage import storage

router = APIRouter()


@router.get(
    "/services",
    response_model=dict,
    summary="Get all service health scores",
    description="Return composite health scores for all registered services.",
)
async def all_service_health() -> dict:
    """Return health scores for all registered services."""
    scores = await health_scorer.compute_all_scores()
    data = {name: hs.model_dump() for name, hs in scores.items()}
    return {"data": data, "error": None}


@router.get(
    "/services/{service_name}",
    response_model=dict,
    summary="Get service health score",
    description="Return the composite health score with component breakdown "
    "for a single service. Persists a snapshot for trend tracking.",
)
async def service_health(service_name: str) -> dict:
    """Return health score with component breakdown for a single service."""
    svc = await storage.get_service(service_name)
    if svc is None:
        raise HTTPException(status_code=404, detail=f"Service {service_name} not found")

    score = await health_scorer.compute_score(service_name)
    # Persist a snapshot for trend tracking
    await health_scorer.save_snapshot(score)
    return {"data": score.model_dump(), "error": None}


@router.get(
    "/services/{service_name}/trend",
    response_model=dict,
    summary="Get service health trend",
    description="Return the health score trend for a service over the specified "
    "time window (default 24 hours, max 720 hours).",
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
    response_model=dict,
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
