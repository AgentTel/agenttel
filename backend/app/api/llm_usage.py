"""LLM usage and cost tracking API endpoints."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from app.data.storage import storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/llm", tags=["llm-usage"])


@router.get("/usage")
async def list_llm_usage(
    agent_id: str | None = Query(None),
    model: str | None = Query(None),
    since: str | None = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """List LLM usage records with optional filters."""
    records = await storage.list_llm_usage(
        agent_id=agent_id, model=model, since=since, limit=limit, offset=offset,
    )
    return {"data": records, "error": None}


@router.get("/usage/summary")
async def get_llm_usage_summary(
    agent_id: str | None = Query(None),
    since: str | None = Query(None),
):
    """Get aggregated LLM usage summary."""
    summary = await storage.get_llm_usage_summary(agent_id=agent_id, since=since)
    return {"data": summary, "error": None}


@router.get("/usage/by-agent")
async def get_cost_by_agent(
    since: str | None = Query(None),
):
    """Get cost breakdown grouped by agent."""
    data = await storage.get_llm_cost_by_agent(since=since)
    return {"data": data, "error": None}


@router.get("/usage/by-model")
async def get_cost_by_model(
    since: str | None = Query(None),
):
    """Get cost breakdown grouped by model."""
    data = await storage.get_llm_cost_by_model(since=since)
    return {"data": data, "error": None}


@router.get("/usage/daily")
async def get_daily_cost(
    since: str | None = Query(None),
):
    """Get daily cost breakdown."""
    data = await storage.get_llm_daily_cost(since=since)
    return {"data": data, "error": None}


@router.get("/usage/budget")
async def get_llm_budget():
    """Get the configured LLM usage budget and current spend."""
    from app.platform.context import get_tenant_id

    tenant_id = get_tenant_id()
    budget = await storage.get_setting("llm_budget", tenant_id=tenant_id)
    if budget is None:
        budget = {
            "monthly_budget_usd": 0,
            "alert_threshold_pct": 80,
            "hard_limit": False,
        }

    # Compute current month spend
    summary = await storage.get_llm_usage_summary()
    current_spend = summary.get("total_cost_usd", 0) if isinstance(summary, dict) else 0

    return {
        "data": {
            **budget,
            "current_month_spend_usd": round(current_spend, 4),
        },
        "error": None,
    }


@router.post("/usage/budget")
async def set_llm_budget(body: dict):
    """Set or update the LLM usage budget configuration."""
    from app.platform.context import get_tenant_id

    tenant_id = get_tenant_id()
    await storage.save_setting("llm_budget", body, tenant_id=tenant_id)
    return {"data": body, "error": None}


@router.get("/usage/by-service")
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
                "service": svc, "total_tokens": 0, "total_cost_usd": 0, "request_count": 0,
            }
        by_service[svc]["total_tokens"] += r.get("total_tokens", 0)
        by_service[svc]["total_cost_usd"] += r.get("cost_usd", 0)
        by_service[svc]["request_count"] += 1

    for entry in by_service.values():
        entry["total_cost_usd"] = round(entry["total_cost_usd"], 6)

    return {"data": list(by_service.values()), "error": None}


@router.get("/usage/recommendations")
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
                    "type": "model_downgrade",
                    "agent_id": agent_id,
                    "reason": f"Agent {agent_id} has spent ${cost:.2f} — consider a smaller model",
                    "estimated_savings_pct": 40,
                    "priority": "high" if cost > 50 else "medium",
                })

            if tokens > 100000:
                recommendations.append({
                    "type": "interval_increase",
                    "agent_id": agent_id,
                    "reason": f"Agent {agent_id} used {tokens:,} tokens — increase run interval",
                    "estimated_savings_pct": 25,
                    "priority": "medium",
                })

    if isinstance(cost_by_model, list):
        for entry in cost_by_model:
            model = entry.get("model", "")
            cost = entry.get("total_cost_usd", 0)
            if "gpt-4" in model.lower() and cost > 5:
                recommendations.append({
                    "type": "model_switch",
                    "model": model,
                    "reason": f"Model {model} costs ${cost:.2f} — a smaller model may suffice",
                    "estimated_savings_pct": 60,
                    "priority": "high",
                })

    return {"data": recommendations, "error": None}


@router.get("/optimization")
async def get_optimization_stats():
    """Get token optimization statistics for all agents.

    Returns cache hit rates, cycle skip rates, heuristic fallback rates,
    and token budget utilization per agent.
    """
    from app.platform.llm.usage_tracker import get_all_optimization_stats

    stats = get_all_optimization_stats()
    return {"data": stats, "error": None}
