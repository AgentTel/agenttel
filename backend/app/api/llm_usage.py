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


@router.get("/optimization")
async def get_optimization_stats():
    """Get token optimization statistics for all agents.

    Returns cache hit rates, cycle skip rates, heuristic fallback rates,
    and token budget utilization per agent.
    """
    from app.platform.llm.usage_tracker import get_all_optimization_stats

    stats = get_all_optimization_stats()
    return {"data": stats, "error": None}
