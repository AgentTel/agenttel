"""Parallel metric fetching for agent observe() methods.

Replaces sequential nested ``for svc / for op`` loops with a
semaphore-bounded ``asyncio.gather`` so that per-operation metric
fetches run concurrently.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any


async def gather_operation_metrics(
    services: list[Any],
    get_operations: Callable[..., Coroutine[Any, Any, list[Any]]],
    get_metrics: Callable[..., Coroutine[Any, Any, Any]],
    max_concurrency: int = 20,
) -> list[dict]:
    """Fetch metrics for all operations across all services in parallel.

    Args:
        services: List of service objects (must have ``.name`` and
            ``.tier`` attributes).
        get_operations: ``async fn(service_name) -> list[operation]``
            where each operation has a ``.name`` attribute.
        get_metrics: ``async fn(service_name, operation_name) -> dict | None``.
        max_concurrency: Maximum concurrent metric-fetch tasks
            (``asyncio.Semaphore`` limit).

    Returns:
        List of dicts, each containing at minimum::

            {"service": str, "service_tier": str, "operation": str, "span_kind": str, ...metric fields}

        Entries where *get_metrics* returned ``None`` are filtered out.
    """
    if not services:
        return []

    semaphore = asyncio.Semaphore(max_concurrency)

    # Phase 1 -- collect (service, operation) pairs.
    # get_operations is typically fast (one call per service), so we run
    # these sequentially to avoid overwhelming discovery endpoints.
    tasks_input: list[tuple[str, str, str, str]] = []  # (svc_name, svc_tier, op_name, span_kind)
    for svc in services:
        operations = await get_operations(svc.name)
        for op in operations:
            tasks_input.append((svc.name, svc.tier, op.name, getattr(op, "span_kind", "")))

    if not tasks_input:
        return []

    # Phase 2 -- fan out metric fetches with bounded concurrency.
    async def _fetch(svc_name: str, svc_tier: str, op_name: str, kind: str) -> dict | None:
        async with semaphore:
            metrics = await get_metrics(svc_name, op_name)
            if metrics is None:
                return None
            return {
                "service": svc_name,
                "service_tier": svc_tier,
                "operation": op_name,
                "span_kind": kind,
                **metrics,
            }

    raw_results = await asyncio.gather(
        *(_fetch(s, t, o, k) for s, t, o, k in tasks_input)
    )

    # Filter out None entries (operations with no metrics).
    return [r for r in raw_results if r is not None]
