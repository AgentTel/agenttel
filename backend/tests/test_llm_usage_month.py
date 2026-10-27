"""LLM usage month to date (UX audit E22): "Current month" was the all-time total.

    llm_usage rows ──▶ summary: total_* (all time, or since=) + month_to_date_* (from the 1st, UTC)
                   ──▶ budget:  current_month_spend_usd = month_to_date_cost_usd
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api.llm_usage import _month_start
from agenttel_server.data.storage import storage


async def _usage(cost: float, created_at: datetime, *, success: bool = True) -> None:
    await storage.save_llm_usage({
        "id": f"u-{uuid.uuid4().hex[:12]}", "agent_id": "slo-agent", "model": "m", "provider": "p",
        "input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "cost_usd": cost,
        "latency_ms": 100.0, "success": success, "created_at": created_at.isoformat(),
    })


def test_the_month_starts_on_the_first_at_midnight_utc():
    assert _month_start(datetime(2026, 3, 15, 13, 5, tzinfo=timezone.utc)) == "2026-03-01T00:00:00+00:00"
    # 00:30 on 1 March in UTC+2 is still 28 February in UTC
    plus_two = timezone(timedelta(hours=2))
    assert _month_start(datetime(2026, 3, 1, 0, 30, tzinfo=plus_two)) == "2026-02-01T00:00:00+00:00"


async def test_month_to_date_leaves_out_last_months_calls(client):
    month_start = datetime.fromisoformat(_month_start())
    await _usage(5.0, month_start - timedelta(seconds=1))  # the last second of last month
    await _usage(0.25, month_start)
    await _usage(0.5, datetime.now(timezone.utc))

    summary = (await client.get("/api/llm/usage/summary")).json()["data"]

    assert summary["total_calls"] == 3
    assert summary["total_cost_usd"] == pytest.approx(5.75)
    assert summary["month_to_date_calls"] == 2
    assert summary["month_to_date_cost_usd"] == pytest.approx(0.75)
    assert summary["success_rate"] == 100.0

    for path in ("/api/llm/usage/budget", "/api/llm-usage/budget"):
        budget = (await client.get(path)).json()["data"]
        assert budget["current_month_spend_usd"] == pytest.approx(0.75), path


async def test_month_to_date_ignores_since(client):
    await _usage(0.5, datetime.now(timezone.utc) - timedelta(minutes=5))

    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    summary = (await client.get("/api/llm/usage/summary", params={"since": future})).json()["data"]

    assert summary["total_calls"] == 0
    assert summary["month_to_date_calls"] == 1


async def test_success_rate_is_null_without_calls(client):
    summary = (await client.get("/api/llm/usage/summary")).json()["data"]

    assert summary["total_calls"] == 0
    assert summary["success_rate"] is None
    assert (summary["month_to_date_calls"], summary["month_to_date_cost_usd"]) == (0, 0.0)


async def test_success_rate_counts_failed_calls(client):
    now = datetime.now(timezone.utc)
    for success in (True, True, True, False):
        await _usage(0.01, now, success=success)

    assert (await client.get("/api/llm/usage/summary")).json()["data"]["success_rate"] == 75.0
