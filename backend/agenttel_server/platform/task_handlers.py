"""Built-in task handlers for common background operations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

# Type alias matching TaskHandler
ProgressCallback = Callable[[float], Coroutine[Any, Any, None]]


async def metrics_rollup_handler(
    task_id: str,
    params: dict,
    update_progress: ProgressCallback,
) -> dict:
    """Compact raw timeseries into pre-aggregated rollups (#54).

    params:
        resolution: rollup bucket size — one of "1m", "5m", "15m", "1h", "6h", "1d".
                    Default "1m".

    Calls MetricsAggregator.rollup which reads metrics_timeseries via
    TimescaleDB time_bucket and upserts metrics_rollups for the bucket.
    """
    from agenttel_server.platform.metrics import metrics_aggregator

    resolution = params.get("resolution", "1m")
    logger.info("metrics_rollup: starting task %s (resolution=%s)", task_id, resolution)
    await update_progress(0.1)
    buckets = await metrics_aggregator.rollup(resolution)
    await update_progress(1.0)
    return {"resolution": resolution, "buckets_written": buckets}


async def report_generation_handler(
    task_id: str,
    params: dict,
    update_progress: ProgressCallback,
) -> dict:
    """Generate a report (placeholder).

    Simulates multi-step report generation: data collection, analysis,
    formatting.
    """
    logger.info("report_generation: starting for task %s", task_id)
    report_type = params.get("report_type", "summary")

    await update_progress(0.2)
    await asyncio.sleep(0.01)  # data collection

    await update_progress(0.6)
    await asyncio.sleep(0.01)  # analysis

    await update_progress(0.9)
    await asyncio.sleep(0.01)  # formatting

    return {
        "report_type": report_type,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sections": ["overview", "metrics", "recommendations"],
    }


async def cleanup_handler(
    task_id: str,
    params: dict,
    update_progress: ProgressCallback,
) -> dict:
    """Run data cleanup and retention (placeholder).

    In production this would delete old metrics, expired incidents, etc.
    """
    logger.info("cleanup: starting for task %s", task_id)
    retention_days = params.get("retention_days", 30)

    await update_progress(0.3)
    await asyncio.sleep(0.01)

    await update_progress(0.7)
    await asyncio.sleep(0.01)

    await update_progress(1.0)

    return {
        "retention_days": retention_days,
        "cleaned": True,
    }


def register_builtin_handlers(task_queue: object) -> None:
    """Register all built-in task handlers on the given TaskQueue instance."""
    from agenttel_server.platform.task_queue import TaskQueue

    assert isinstance(task_queue, TaskQueue)
    task_queue.register_handler("metrics_rollup", metrics_rollup_handler)
    task_queue.register_handler("report_generation", report_generation_handler)
    task_queue.register_handler("cleanup", cleanup_handler)
