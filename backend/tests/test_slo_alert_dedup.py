"""A burn alert fires once per long window, across restarts too (#107).

The dedup key (alert_fired_<slo>_<severity>) is agent memory, which lives in
Postgres since runtime PR b1a; before, a restart forgot it and the same alert
fired again within minutes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import SloType
from tests.sli_traffic import OPERATION, SERVICE, restarted, save_slo, seed_operation, write_traffic


async def _burning(store) -> None:
    """2 % errors all hour against 0.1 % allowed: a 20x burn, a critical page."""
    now = datetime.now(timezone.utc)
    for minutes in range(1, 60, 4):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=20, at=now - timedelta(minutes=minutes))


def _alerts(actions) -> list:
    return [a for a in actions if a.action_type == "burn_rate_alert"]


async def test_an_alert_fires_once_per_long_window(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)

    first = _alerts(await agent.run_cycle())
    again = _alerts(await agent.run_cycle())
    after_restart = _alerts(await restarted(agent).run_cycle())

    assert [a.params["severity"] for a in first] == ["critical"]
    assert first[0].status == "executed"
    assert again == [] and after_restart == []


async def test_it_fires_again_once_the_long_window_has_passed(heuristic_slo_agent, memory_telemetry_store):
    agent = heuristic_slo_agent
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await _burning(memory_telemetry_store)
    assert _alerts(await agent.run_cycle())

    # The critical row's long window is 1 hour.
    await agent.memory.set(
        f"alert_fired_{slo.id}_critical", (datetime.now(timezone.utc) - timedelta(minutes=61)).isoformat(),
    )

    assert [a.params["severity"] for a in _alerts(await agent.run_cycle())] == ["critical"]
