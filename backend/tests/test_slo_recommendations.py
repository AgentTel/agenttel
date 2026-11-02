"""SLO agent recommendations from 14 days of SLI (#103, #104, #105, #106).

    14 days of hourly traffic ──▶ baseline_histories ──▶ analyze_baseline_shifts
        last 7 days 20 %+ better  ──▶ recommend_target_adjustment (tighten)
        last 7 days 10 %+ worse   ──▶ slo_risk_warning (loosen)
    both auto-run (safe actions): audit, event, in-app notification, memory "recommendations"

Each test runs real agent cycles on the heuristic path (no LLM).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.models.slo import SloType
from agenttel_server.models.telemetry_store import OperationKey
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic


async def _two_weeks(store, *, before: dict, after: dict) -> None:
    """One weighted batch per hour for 14 days: ``before`` the first 7, ``after`` the last 7."""
    now = datetime.now(timezone.utc)
    for hours_ago in range(2, 14 * 24):
        shape = after if hours_ago < 7 * 24 else before
        await write_traffic(
            store, SERVICE, OPERATION, requests=1000, errors=1000 * shape.get("error_rate", 0.0),
            latency_ms=shape.get("latency_ms", 100.0), at=now - timedelta(hours=hours_ago, minutes=30),
        )


def _recommendations(agent: SloAgent, slo_id: str) -> list[dict]:
    return [r for r in agent.memory.get("recommendations", []) if r.get("slo_id") == slo_id]


async def test_a_better_week_recommends_a_tighter_target(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.99)
    await _two_weeks(memory_telemetry_store, before={"error_rate": 0.004}, after={"error_rate": 0.001})

    actions = await agent.run_cycle()

    tighten = [a for a in actions if a.action_type == "recommend_target_adjustment"]
    assert len(tighten) == 1 and tighten[0].status == "executed"
    assert tighten[0].params["direction"] == "tighten"
    assert tighten[0].params["new_target"] > slo.target
    [rec] = _recommendations(agent, slo.id)
    assert rec["direction"] == "tighten" and rec["old_target"] == slo.target


async def test_a_worse_week_warns_when_the_target_no_longer_fits(heuristic_slo_agent, memory_telemetry_store):
    """p99 100 -> 150 ms, over a 120 ms threshold: half the window over it, so the budget's spent."""
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.LATENCY, 120.0)
    await _two_weeks(memory_telemetry_store, before={"latency_ms": 100.0}, after={"latency_ms": 150.0})

    actions = await agent.run_cycle()

    warnings = [a for a in actions if a.action_type == "slo_risk_warning"]
    assert len(warnings) == 1 and warnings[0].status == "executed"
    assert warnings[0].params["slo_id"] == slo.id
    assert 195 <= warnings[0].params["suggested_target"] <= 210  # histogram p99 is within ~2 %
    [rec] = _recommendations(agent, slo.id)
    assert rec["direction"] == "loosen" and rec["old_target"] == 120.0 and rec["new_target"] > 120.0


async def test_a_worse_week_that_still_fits_the_target_is_not_a_warning(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    await save_slo(SloType.LATENCY, 300.0)  # 150 ms x 1.35 still fits
    await _two_weeks(memory_telemetry_store, before={"latency_ms": 100.0}, after={"latency_ms": 150.0})

    actions = await agent.run_cycle()

    assert not [a for a in actions if a.action_type == "slo_risk_warning"]


async def test_a_recommendation_is_made_once_not_every_cycle(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.99)
    await _two_weeks(memory_telemetry_store, before={"error_rate": 0.004}, after={"error_rate": 0.001})

    first = await agent.run_cycle()
    again = await agent.run_cycle()
    after_restart = await restarted(agent).run_cycle()

    made = [a for a in first + again + after_restart if a.action_type == "recommend_target_adjustment"]
    assert len(made) == 1
    assert len(_recommendations(agent, slo.id)) == 1


async def test_a_steady_two_weeks_recommends_nothing(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.99)
    await _two_weeks(memory_telemetry_store, before={"error_rate": 0.002}, after={"error_rate": 0.002})

    actions = await agent.run_cycle()

    assert not [a for a in actions if a.action_type in ("recommend_target_adjustment", "slo_risk_warning")]



async def test_the_insights_tab_lists_the_recommendation(heuristic_slo_agent, memory_telemetry_store, client):
    """#117: the tab's endpoint was shadowed by /{agent_id}/insights and got the wrong data."""
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.99)
    await _two_weeks(memory_telemetry_store, before={"error_rate": 0.004}, after={"error_rate": 0.001})
    await agent.run_cycle()

    data = (await client.get("/api/agents/slo-agent/trends")).json()["data"]

    [adjustment] = data["target_adjustments"]
    assert adjustment["slo_id"] == slo.id and adjustment["direction"] == "tighten"
    assert adjustment["current_target"] == 0.99 and adjustment["recommended_target"] > 0.99
    assert adjustment["reasoning"]
    assert [s["direction"] for s in data["baseline_shifts"]] == ["tighten"]
    # The agent page's own insights are still served at /insights.
    from agenttel_server.agents.registry import agent_registry

    registered_here = agent_registry.get(agent.id) is None
    if registered_here:
        agent_registry.register(agent)
    try:
        assert "burn_sparklines" in (await client.get("/api/agents/slo-agent/insights")).json()["data"]
    finally:
        if registered_here:
            agent_registry.unregister(agent.id)


async def test_trends_serve_the_figures_the_detectors_found(client, memory_telemetry_store, monkeypatch):
    """The route read keys the detectors never returned, so every growth row read 0."""
    await seed_operation(history=False)
    start = datetime(2026, 10, 1, tzinfo=timezone.utc)
    history = [
        {
            "timestamp": (start + timedelta(hours=hour)).isoformat(),
            "throughput_rpm": 100.0 + hour,
            "error_rate": {9: 0.03, 3: 0.001}.get(hour % 24, 0.01),
        }
        for hour in range(14 * 24)
    ]

    async def histories(*_args, **_kwargs):
        return {OperationKey(SERVICE, OPERATION): history}

    monkeypatch.setattr("agenttel_server.platform.slo.reads.baseline_histories", histories)

    data = (await client.get("/api/agents/slo-agent/trends")).json()["data"]

    [growth] = data["growth_trends"]
    assert growth["current_throughput_rpm"] == pytest.approx(435)
    assert growth["projected_throughput_rpm_30d"] == pytest.approx(1155)
    assert growth["growth_rate_pct_monthly"] == pytest.approx(165.5, abs=0.1)  # 168 a week on 435, over 30 days
    assert growth["impact_description"]
    [seasonal] = data["seasonal_patterns"]
    assert seasonal["daily_peak_hours_utc"] == [9]
    assert seasonal["reasoning"]
