"""LLM usage month to date (UX audit E22): "Current month" was the all-time total.

    llm_usage rows ──▶ summary: total_* (all time, or since=) + month_to_date_* (from the 1st, UTC)

Every provider call is a row: one that answered (primary or fallback) with its
tokens and cost, and one that failed after its retries with none, so the
success rate can drop below 100%. A call refused at once by the paused LLM
never reached a provider and is not a row.

The budget routes answer 501 until a budget is stored (#247, test_settings_stubs.py).
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from agenttel_server.api.llm_usage import _month_start
from agenttel_server.data.storage import storage
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import LLMResponse
from agenttel_server.platform.llm.cost import compute_cost
from agenttel_server.platform.llm.killswitch import LLMDisabledError, LLMKillswitch
from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider

MODEL = "claude-sonnet-4-5"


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


async def test_month_to_date_ignores_since(client):
    await _usage(0.5, datetime.now(timezone.utc))  # not a little before now: that is last month, in a month's first minutes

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


# ---------------------------------------------------------------------------
# Rows from real calls through the resilient provider (the providers are mocks)
# ---------------------------------------------------------------------------


def _config(max_retries: int = 1) -> ResilienceConfig:
    return ResilienceConfig(
        max_retries=max_retries, base_delay=0.001, max_delay=0.01, timeout_seconds=5.0,
        circuit_breaker_threshold=10, circuit_breaker_reset_seconds=0.05,
    )


def _answering(input_tokens: int = 1000, output_tokens: int = 200) -> AsyncMock:
    provider = AsyncMock()
    provider.complete = AsyncMock(return_value=LLMResponse(
        content="ok", model=MODEL, usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
    ))
    return provider


def _failing() -> AsyncMock:
    provider = AsyncMock()
    provider.model = MODEL
    provider.complete = AsyncMock(side_effect=ConnectionRefusedError())
    return provider


async def _settled(*names: str) -> None:
    """Wait for the fire-and-forget tasks a call started (usage rows, the killswitch's write)."""
    names = names or ("record_llm_usage",)
    pending = [
        task for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__name__", "") in names and task is not asyncio.current_task()
    ]
    await asyncio.gather(*pending)


async def test_a_call_that_fails_counts_against_the_success_rate(client):
    await ResilientLLMProvider(_answering(), config=_config()).complete("sys", "hello")
    failing = _failing()
    resilient = ResilientLLMProvider(
        failing, config=_config(max_retries=3), generation=llm_base.get_provider_generation(),
    )
    try:
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")
        assert failing.complete.await_count == 3
        # The failure paused the LLM: the next call is refused without reaching a provider.
        with pytest.raises(LLMDisabledError):
            await resilient.complete("sys", "hello")
        await _settled()

        rows = await storage.list_llm_usage()
        summary = (await client.get("/api/llm/usage/summary")).json()["data"]
    finally:
        await _settled("_persist_and_broadcast")
        await LLMKillswitch()._persist_to_db()  # writes the cleared state back

    assert len(rows) == 2  # one per call, not one per retry, and none for the refused call
    failed = next(row for row in rows if not row["success"])
    assert (failed["model"], failed["input_tokens"], failed["output_tokens"]) == (MODEL, 0, 0)
    assert (failed["total_tokens"], failed["cost_usd"]) == (0, 0.0)
    assert failed["latency_ms"] > 0

    cost = compute_cost(MODEL, 1000, 200)
    assert (summary["total_calls"], summary["successful_calls"], summary["failed_calls"]) == (2, 1, 1)
    assert summary["success_rate"] == 50.0
    assert summary["total_tokens"] == 1200
    assert summary["total_cost_usd"] == pytest.approx(cost)
    assert summary["month_to_date_calls"] == 2  # calls, failed ones included
    assert summary["month_to_date_cost_usd"] == pytest.approx(cost)
    answered = next(row for row in rows if row["success"])
    assert summary["avg_latency_ms"] == pytest.approx(answered["latency_ms"])  # the retries' time left out


async def test_a_call_the_fallback_answers_is_recorded():
    resilient = ResilientLLMProvider(_failing(), fallback=_answering(400, 100), config=_config())

    await resilient.complete("sys", "hello")
    await _settled()

    rows = await storage.list_llm_usage()
    assert len(rows) == 1
    assert rows[0]["success"] is True
    assert (rows[0]["model"], rows[0]["input_tokens"], rows[0]["output_tokens"]) == (MODEL, 400, 100)
    assert rows[0]["cost_usd"] == pytest.approx(compute_cost(MODEL, 400, 100))
