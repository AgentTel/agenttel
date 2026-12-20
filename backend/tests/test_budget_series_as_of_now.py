"""The running hour's budget in the burn history is the budget now, as GET /budget reads it.

An hourly point's budget is the rolling window ending at the end of its hour. The running hour
ends after now, so a window ending then leaves out failures that are still inside the window now
and leave it before the hour is over: the history read a fuller budget than every screen showed.

    window start          failures (10 min in)              now (half past)   end of the hour
        │──────────────────────│──── … 7 days … ──────────────────│──────────────────│
        └ GET /budget's window: [now − 7d, now), the failures in it
                     the old running hour's window: [end − 7d, end), the failures out of it ┘
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget.service_budgets import service_burn_history
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import budget_series
from agenttel_server.platform.telemetry_store import TelemetryQueryLimitError, telemetry_store
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to
from tests.sli_traffic import OPERATION, SERVICE, write_traffic

FIVE = timedelta(minutes=5)

# What each SLO counts as bad, and the finished hour's budget as 6f849a5f's code read it:
# 100,000 good three days back, the bad ones 10 minutes into the window, and 1,000 good in that hour.
#   availability: 50 failed of 101,050 at 99.9% ─▶ 1 − (50 ÷ 101,050) ÷ 0.001 = 0.5052
#   latency: 500 slow of 101,500 at 99% under 300 ms ─▶ 1 − (500 ÷ 101,500) ÷ 0.01 = 0.5074
CASES = {
    SloType.AVAILABILITY: {"target": 0.999, "bad": 50, "finished": 0.5052},
    SloType.LATENCY: {"target": 300.0, "bad": 500, "finished": 0.5074},
}


def _half_past() -> datetime:
    """The latest half past an hour that has already gone: a fixed date would fall out of a store's retention."""
    return floor_to(datetime.now(timezone.utc) - timedelta(minutes=30), HOUR) + timedelta(minutes=30)


async def _bad(store, slo_type: SloType, requests: float, at: datetime) -> None:
    if slo_type == SloType.AVAILABILITY:
        await write_traffic(store, SERVICE, OPERATION, requests=requests, errors=requests, at=at)
    else:
        await write_traffic(store, SERVICE, OPERATION, requests=requests, latency_ms=400.0, at=at)


async def _seed(store, slo_type: SloType, now: datetime, *, corrected: bool) -> tuple[SloDefinition, datetime, datetime]:
    case = CASES[slo_type]
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{slo_type.value} as of now", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, target=case["target"], window_days=7,
    )
    await storage.save_slo(slo)
    running = floor_to(now, HOUR)
    finished = running - 5 * HOUR
    await write_traffic(store, SERVICE, OPERATION, requests=100_000, at=now - timedelta(days=3))
    await _bad(store, slo_type, case["bad"], now - timedelta(days=7) + timedelta(minutes=10))
    await write_traffic(store, SERVICE, OPERATION, requests=1000, at=finished + timedelta(minutes=10))
    # The hour after it has no requests. The running hour has some in each of its six 5-minute
    # steps so far, and 20 bad ones in a part a correction may take out.
    for step in range(6):
        await write_traffic(store, SERVICE, OPERATION, requests=100, at=running + step * FIVE + timedelta(minutes=1))
    await _bad(store, slo_type, 20, running + timedelta(minutes=15))
    if corrected:
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=running + timedelta(minutes=10),
            end=running + timedelta(minutes=20), reason="load test",
        ))
    return slo, finished, running


@pytest.mark.parametrize("corrected", [False, True], ids=["plain", "a correction over part of the hour"])
@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY], ids=["availability", "latency"])
async def test_the_running_hours_budget_is_the_budget_now(memory_telemetry_store, slo_type, corrected):
    now = _half_past()
    slo, finished, running = await _seed(memory_telemetry_store, slo_type, now, corrected=corrected)
    measured = (await measure_slos(get_tenant_id(), [slo], now))[slo.id].budget
    assert measured.has_data and measured.budget_remaining < 0.6  # the failures 10 minutes in still count now

    points = (await budget_series(get_tenant_id(), [slo], now))[slo.id]

    by_hour = {p["timestamp"]: p["budget_remaining"] for p in points}
    # The finished hour as before; the hour with no requests left out; the running hour as of now.
    assert by_hour == {
        finished.isoformat(): CASES[slo_type]["finished"],
        running.isoformat(): measured.budget_remaining,
    }

    history = (await service_burn_history(get_tenant_id(), [slo], now))[SERVICE]
    steps = [step for step in history if datetime.fromisoformat(step["timestamp"]) >= running]
    assert len(steps) == (4 if corrected else 6)  # a corrected step is a gap, as in every burn read
    assert all(step["budget_remaining"] == measured.budget_remaining for step in steps)
    earlier = [step["budget_remaining"] for step in history if datetime.fromisoformat(step["timestamp"]) < running]
    assert earlier == [CASES[slo_type]["finished"]]


class _RefusesWindows:
    """The memory store, but a window read the store refuses as too costly: over more than one key,
    or over every key."""

    def __init__(self, inner, *, refuses_one_key: bool) -> None:
        self.inner, self.refuses_one_key = inner, refuses_one_key

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    async def sli_window(self, tenant_id, keys, *args, **kwargs):
        if len(keys) > 1 or self.refuses_one_key:
            raise TelemetryQueryLimitError("refused: the read costs too much")
        return await self.inner.sli_window(tenant_id, keys, *args, **kwargs)


@pytest.mark.parametrize("refuses_one_key", [False, True], ids=["refuses the batch", "refuses every key"])
async def test_a_read_too_costly_for_the_store_still_gives_a_burn_history(memory_telemetry_store, refuses_one_key):
    """As GET /budget reads them: SLO by SLO when the batch costs too much, and an SLO too costly alone
    has no budget for the running hour, never the window ending at the end of the hour."""
    now = _half_past()
    running = floor_to(now, HOUR)
    slos = []
    for operation in ("POST /pay", "GET /cart"):
        slo = SloDefinition(
            id=str(uuid.uuid4()), name=operation, service_name=SERVICE, operation_name=operation,
            slo_type=SloType.AVAILABILITY, target=0.999, window_days=7,
        )
        await storage.save_slo(slo)
        slos.append(slo)
        await write_traffic(memory_telemetry_store, SERVICE, operation, requests=10_000, at=now - timedelta(days=3))
        await write_traffic(
            memory_telemetry_store, SERVICE, operation, requests=10, errors=10, at=now - timedelta(days=7, minutes=-10),
        )
        await write_traffic(memory_telemetry_store, SERVICE, operation, requests=100, at=running + timedelta(minutes=5))
    measured = await measure_slos(get_tenant_id(), slos, now)

    telemetry_store.set_backend(_RefusesWindows(memory_telemetry_store, refuses_one_key=refuses_one_key))
    try:
        series = await budget_series(get_tenant_id(), slos, now)
    finally:
        telemetry_store.set_backend(memory_telemetry_store)

    for slo in slos:
        assert series[slo.id][-1]["timestamp"] == running.isoformat()
        expected = None if refuses_one_key else measured[slo.id].budget.budget_remaining
        assert series[slo.id][-1]["budget_remaining"] == expected
