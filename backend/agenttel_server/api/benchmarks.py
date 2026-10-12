"""SRE benchmarks endpoint — industry standards for SLO targets."""

from __future__ import annotations

from fastapi import APIRouter

from agenttel_server.core.benchmarks import get_all_benchmarks

router = APIRouter()


@router.get(
    "",
    response_model=dict,
    summary="Get SRE industry benchmarks",
    description="Return industry-standard SRE benchmarks for availability, "
    "latency, burn rate thresholds, and SLO frameworks. Used by the "
    "frontend to contextualize agent SLO proposals against best practices.",
)
async def benchmarks() -> dict:
    return {"data": get_all_benchmarks(), "error": None}
