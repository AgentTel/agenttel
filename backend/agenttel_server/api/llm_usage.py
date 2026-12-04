"""LLM usage and cost tracking API endpoints."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query

from agenttel_server.api.response_models import (
    LlmBudgetResponse,
    LlmCostByAgentResponse,
    LlmCostByModelResponse,
    LlmCostByServiceResponse,
    LlmDailyCostResponse,
    LlmOptimizationResponse,
    LlmRecommendationsResponse,
    LlmUsageListResponse,
    LlmUsageSummaryResponse,
)
from agenttel_server.auth.dependencies import require_role
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.pagination import MAX_OFFSET

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/llm", tags=["llm-usage"])

# Secondary router for /api/llm-usage/* paths used by the v2 frontend.
# These simply delegate to the same handler functions.
llm_usage_v2_router = APIRouter(prefix="/api/llm-usage", tags=["llm-usage"])


@router.get("/usage", response_model=LlmUsageListResponse)
async def list_llm_usage(
    agent_id: str | None = Query(None),
    model: str | None = Query(None),
    since: str | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0, le=MAX_OFFSET),
):
    """List LLM usage records with optional filters."""
    records = await storage.list_llm_usage(
        agent_id=agent_id, model=model, since=since, limit=limit, offset=offset,
    )
    return {"data": records, "error": None}


def _month_start(now: datetime | None = None) -> str:
    """The 1st of the current month, 00:00 UTC, as the ISO string usage rows are compared with."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0,
    ).isoformat()


async def _summary_with_month_to_date(agent_id: str | None = None, since: str | None = None) -> dict:
    """The usage summary plus month-to-date calls and cost, and the success rate.

    ``success_rate`` is a percentage (0-100) of the summarised calls, and null
    when there were none. Month to date ignores ``since``: it always starts on
    the 1st of the current month (UTC).
    """
    summary = dict(await storage.get_llm_usage_summary(agent_id=agent_id, since=since) or {})
    total_calls = int(summary.get("total_calls") or 0)
    successful = int(summary.get("successful_calls") or 0)
    summary["success_rate"] = round(successful / total_calls * 100, 1) if total_calls else None
    return {**summary, **await _month_to_date(agent_id)}


async def _month_to_date(agent_id: str | None = None) -> dict:
    """``month_to_date_calls`` and ``month_to_date_cost_usd``, from the 1st of this month (UTC)."""
    month = await storage.get_llm_usage_summary(agent_id=agent_id, since=_month_start()) or {}
    return {
        "month_to_date_calls": int(month.get("total_calls") or 0),
        "month_to_date_cost_usd": round(float(month.get("total_cost_usd") or 0.0), 6),
    }


@router.get("/usage/summary", response_model=LlmUsageSummaryResponse)
async def get_llm_usage_summary(
    agent_id: str | None = Query(None),
    since: str | None = Query(None),
):
    """Get aggregated LLM usage summary, with month-to-date calls and cost (from the 1st, UTC)."""
    return {"data": await _summary_with_month_to_date(agent_id=agent_id, since=since), "error": None}


@router.get("/usage/by-agent", response_model=LlmCostByAgentResponse)
async def get_cost_by_agent(
    since: str | None = Query(None),
):
    """Get cost breakdown grouped by agent."""
    data = await storage.get_llm_cost_by_agent(since=since)
    return {"data": data, "error": None}


@router.get("/usage/by-model", response_model=LlmCostByModelResponse)
async def get_cost_by_model(
    since: str | None = Query(None),
):
    """Get cost breakdown grouped by model."""
    data = await storage.get_llm_cost_by_model(since=since)
    return {"data": data, "error": None}


@router.get("/usage/daily", response_model=LlmDailyCostResponse)
async def get_daily_cost(
    since: str | None = Query(None),
):
    """Get daily cost breakdown."""
    data = await storage.get_llm_daily_cost(since=since)
    return {"data": data, "error": None}


@router.get("/usage/budget", response_model=LlmBudgetResponse)
async def get_llm_budget():
    """Nothing stores a budget yet. It answered a budget of 0 beside the
    all-time spend labelled as this month's, so say so instead."""
    raise HTTPException(status_code=501, detail="LLM budgets aren't stored yet")


@router.post("/usage/budget", response_model=LlmBudgetResponse, dependencies=[Depends(require_role(Role.ADMIN))])
async def set_llm_budget(body: dict):
    """It echoed the body back and stored nothing, so the UI said "saved"."""
    raise HTTPException(status_code=501, detail="LLM budgets aren't stored yet")


@router.get("/usage/by-service", response_model=LlmCostByServiceResponse)
async def get_cost_by_service(
    since: str | None = Query(None),
):
    """Get LLM cost breakdown grouped by service context."""
    records = await storage.list_llm_usage(since=since, limit=1000, offset=0)
    by_service: dict[str, dict] = {}
    for r in records:
        ctx = r.get("context")
        if isinstance(ctx, dict):
            svc = ctx.get("service", "unknown")
        else:
            svc = r.get("service_context", "unknown")
        if svc not in by_service:
            by_service[svc] = {
                "service_name": svc, "total_tokens": 0, "total_cost_usd": 0, "call_count": 0,
            }
        by_service[svc]["total_tokens"] += r.get("total_tokens", 0)
        by_service[svc]["total_cost_usd"] += r.get("cost_usd", 0)
        by_service[svc]["call_count"] += 1

    for entry in by_service.values():
        entry["total_cost_usd"] = round(entry["total_cost_usd"], 6)

    return {"data": list(by_service.values()), "error": None}


@router.get("/usage/recommendations", response_model=LlmRecommendationsResponse)
async def get_llm_recommendations():
    """Get cost optimization recommendations based on usage patterns."""
    cost_by_agent = await storage.get_llm_cost_by_agent()
    cost_by_model = await storage.get_llm_cost_by_model()

    recommendations: list[dict] = []

    if isinstance(cost_by_agent, list):
        for entry in cost_by_agent:
            agent_id = entry.get("agent_id", "")
            cost = entry.get("total_cost_usd", 0)
            tokens = entry.get("total_tokens", 0)

            if cost > 10:
                recommendations.append({
                    "id": f"rec-downgrade-{agent_id}",
                    "type": "model_downgrade",
                    "title": f"Switch {agent_id} to a smaller model",
                    "description": f"Agent {agent_id} has spent ${cost:.2f} — consider a smaller model for routine checks without quality loss.",
                    "estimated_savings_usd": round(cost * 0.4, 2),
                })

            if tokens > 100000:
                recommendations.append({
                    "id": f"rec-interval-{agent_id}",
                    "type": "interval_increase",
                    "title": f"Increase {agent_id} loop interval",
                    "description": f"Agent {agent_id} used {tokens:,} tokens — increasing the run interval reduces token consumption.",
                    "estimated_savings_usd": round(cost * 0.25, 2) if cost > 0 else 5,
                })

    if isinstance(cost_by_model, list):
        for entry in cost_by_model:
            model = entry.get("model", "")
            cost = entry.get("total_cost_usd", 0)
            if "gpt-4" in model.lower() and cost > 5:
                recommendations.append({
                    "id": f"rec-switch-{model}",
                    "type": "caching",
                    "title": f"Optimize {model} usage",
                    "description": f"Model {model} costs ${cost:.2f} — a smaller model or prompt caching may suffice.",
                    "estimated_savings_usd": round(cost * 0.6, 2),
                })

    return {"data": recommendations, "error": None}


@router.get("/optimization", response_model=LlmOptimizationResponse)
async def get_optimization_stats():
    """Get token optimization statistics for all agents.

    Returns cache hit rates, cycle skip rates, heuristic fallback rates
    and tokens sent, per agent, counted in this process since it started.
    """
    from agenttel_server.platform.llm.usage_tracker import get_all_optimization_stats

    stats = get_all_optimization_stats()
    return {"data": stats, "error": None}


# ---------------------------------------------------------------------------
# v2 alias routes — the frontend calls /api/llm-usage/budget etc.
# These delegate to the same handler logic registered above.
# ---------------------------------------------------------------------------

@llm_usage_v2_router.get(
    "/budget",
    response_model=LlmBudgetResponse,
    summary="Get LLM usage budget (v2 alias)",
)
async def get_llm_budget_v2():
    return await get_llm_budget()


@llm_usage_v2_router.post(
    "/budget",
    response_model=LlmBudgetResponse,
    summary="Set LLM usage budget (v2 alias)",
    dependencies=[Depends(require_role(Role.ADMIN))],
)
async def set_llm_budget_v2(body: dict):
    return await set_llm_budget(body)


@llm_usage_v2_router.get(
    "/by-service",
    response_model=LlmCostByServiceResponse,
    summary="LLM cost by service (v2 alias)",
)
async def get_cost_by_service_v2(since: str | None = Query(None)):
    return await get_cost_by_service(since=since)


@llm_usage_v2_router.get(
    "/recommendations",
    response_model=LlmRecommendationsResponse,
    summary="LLM recommendations (v2 alias)",
)
async def get_llm_recommendations_v2():
    return await get_llm_recommendations()
