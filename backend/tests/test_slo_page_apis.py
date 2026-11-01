"""The SLO page's APIs, checked against hand-computed values.

    GET /budget ─────────▶ budget.burn_windows, measured with the alerts
    GET /series ─────────▶ buckets at the page's steps, null without requests
    GET /budget-history ─▶ rolling budget per step, the last point as GET /budget's
    GET /status-history ─▶ from and to as well as period

Traffic goes into the in-memory telemetry store at fixed offsets from a whole hour, so
each expectation can be worked out by hand: the target is 99.9 %, so 0.1 % may fail.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api.slos import _measure_and_save
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import CorrectionWindow, SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.charts import MAX_BUCKETS, chart_step
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to
from tests.sli_traffic import write_history, write_traffic

SERVICE, OPERATION = "checkout", "POST /pay"


async def _slo(slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, **extra) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE}-{slo_type.value}", service_name=SERVICE,
        operation_name=OPERATION, slo_type=slo_type, target=target, **extra,
    )
    await storage.save_slo(slo)
    return slo


async def _old_service() -> None:
    """A service first seen long ago, so its budgets are past warming up."""
    await storage.save_service(Service(name=SERVICE, first_seen=datetime.now(timezone.utc) - timedelta(days=60)))


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def _this_hour() -> datetime:
    return floor_to(datetime.now(timezone.utc), HOUR)


@pytest.fixture
def store_reads(memory_telemetry_store, monkeypatch) -> list[str]:
    """Every SLI read the store answers, by method."""
    calls: list[str] = []
    for name in ("sli_series", "sli_window", "sli_inside"):
        real = getattr(memory_telemetry_store, name)

        def counted(*args, _name=name, _real=real, **kwargs):
            calls.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(memory_telemetry_store, name, counted)
    return calls


# --- budget.burn_windows ---------------------------------------------------------------------


async def test_burn_windows_have_every_row_with_hand_computed_rates(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await write_history(memory_telemetry_store)
    # In the last 5 minutes: 1,000 requests, 20 errors. Earlier in the hour: 9,000 requests, 0 errors.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=2))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=9000, at=_ago(minutes=40))
    await _measure_and_save(slo)

    resp = await client.get(f"/api/slos/{slo.id}/budget")

    assert resp.status_code == 200
    rows = resp.json()["data"]["budget"]["burn_windows"]
    assert [
        (r["severity"], r["long_window_hours"], r["short_window_minutes"], r["threshold"], r["budget_consumed_pct"])
        for r in rows
    ] == [
        ("critical", 1.0, 5.0, 14.4, 2.0),
        ("high", 6.0, 30.0, 6.0, 5.0),
        ("medium", 24.0, 120.0, 3.0, 10.0),
        ("medium", 72.0, 360.0, 1.0, 10.0),
    ]
    # Short 5 min: 20 of 1,000 = 2 %, 20x. Every long window, and the 2 h and 6 h short ones:
    # 20 of 10,000 = 0.2 %, 2x. The 30 min short window: the 1,000 only, 20x.
    assert [(r["long_burn_rate"], r["short_burn_rate"]) for r in rows] == [
        (2.0, 20.0), (2.0, 20.0), (2.0, 2.0), (2.0, 2.0),
    ]
    # Only the 72 h row has both at or over its threshold (1x); 2x is under 14.4, 6 and 3.
    assert [r["firing"] for r in rows] == [False, False, False, True]


async def test_a_row_fires_exactly_when_the_real_alert_does(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    await write_history(memory_telemetry_store)
    for minutes in range(2, 60, 5):  # 2 % errors all hour: 20x everywhere
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))

    status = (await measure_slos(get_tenant_id(), [slo]))[slo.id]
    await _measure_and_save(slo)
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    firing = [r for r in budget["burn_windows"] if r["firing"]]
    assert [(r["severity"], r["long_window_hours"]) for r in firing] == [
        (a["severity"], a["long_window_hours"]) for a in status.alerts
    ]
    assert len(firing) == 4
    assert budget["firing_alert"]["severity"] == firing[0]["severity"] == "critical"
    assert budget["firing_alert"]["long_window_hours"] == firing[0]["long_window_hours"]
    assert firing[0]["long_burn_rate"] == pytest.approx(budget["firing_alert"]["long_burn_rate"], abs=1e-4)


async def test_a_window_without_requests_has_no_burn_rate_and_cant_fire(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo()
    # 50 % errors 10 hours ago, nothing since: the 1 h and 6 h windows are empty.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(hours=10))
    await _measure_and_save(slo)

    rows = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["burn_windows"]

    assert (rows[0]["long_burn_rate"], rows[0]["short_burn_rate"], rows[0]["firing"]) == (None, None, False)
    assert (rows[1]["long_burn_rate"], rows[1]["short_burn_rate"], rows[1]["firing"]) == (None, None, False)
    # 24 h has them (500x), but its 2 h short window doesn't: still not firing.
    assert (rows[2]["long_burn_rate"], rows[2]["short_burn_rate"], rows[2]["firing"]) == (500.0, None, False)


async def test_burn_windows_measure_a_shorter_slo_windows_budget(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(window_days=7)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=2))
    await _measure_and_save(slo)

    rows = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]["burn_windows"]

    # threshold × long hours ÷ 168 hours: 14.4 ÷ 168, 36 ÷ 168, 72 ÷ 168, 72 ÷ 168.
    assert [r["budget_consumed_pct"] for r in rows] == [8.57, 21.43, 42.86, 42.86]


async def test_a_row_whose_long_window_isnt_held_cant_fire_and_still_shows_its_rate(client, memory_telemetry_store):
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(minutes=30)))
    slo = await _slo()
    for minutes in range(2, 30, 5):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert budget["warming_up"] is True
    assert budget["firing_alert"] is None
    assert not any(r["firing"] or r["covered"] for r in budget["burn_windows"])
    assert budget["burn_windows"][0]["long_burn_rate"] == 20.0  # still measured and shown


async def test_a_latency_slo_has_the_burn_table(client, memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=100.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=50.0, at=_ago(minutes=2))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert [row["threshold"] for row in budget["burn_windows"]] == [14.4, 6.0, 3.0, 1.0]
    assert all(row["can_fire"] for row in budget["burn_windows"])
    assert budget["p99_ms"] is not None
    assert "p99_at" not in budget


async def test_no_requests_at_all_is_no_budget_not_a_table(client, memory_telemetry_store):
    slo = await _slo()
    await _measure_and_save(slo)

    assert (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"] is None


async def test_a_budget_saved_before_burn_windows_reads_as_null(client):
    slo = await _slo()
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5, burn_rate=1.0))

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert budget["budget_remaining"] == 0.5
    assert budget["burn_windows"] is None


# --- steps -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("page_range", "step"), [
    (timedelta(hours=1), timedelta(minutes=1)),
    (timedelta(hours=6), timedelta(minutes=5)),
    (timedelta(hours=24), timedelta(minutes=15)),
    (timedelta(days=7), timedelta(hours=1)),
    (timedelta(days=30), timedelta(hours=6)),
    (timedelta(days=90), timedelta(days=1)),
])
def test_the_pages_ranges_have_fixed_steps(page_range, step):
    assert chart_step(page_range) == step


@pytest.mark.parametrize(("typed", "step"), [
    (timedelta(minutes=15), timedelta(minutes=1)),
    (timedelta(hours=5), timedelta(minutes=1)),  # 300 buckets
    (timedelta(hours=7), timedelta(minutes=5)),  # 420 at a minute; 84 at 5
    (timedelta(days=2), timedelta(minutes=15)),  # 576 at 5; 192 at 15
    (timedelta(days=16), timedelta(hours=1)),  # 384
    (timedelta(days=17), timedelta(hours=6)),  # 408 at an hour; 68 at 6
    (timedelta(days=89), timedelta(hours=6)),  # 356
])
def test_a_typed_range_gets_the_finest_step_within_the_limit(typed, step):
    assert chart_step(typed) == step
    assert typed / step <= MAX_BUCKETS


# --- GET /series -----------------------------------------------------------------------------


async def test_series_buckets_are_hand_computed_and_null_without_requests(client, memory_telemetry_store):
    slo = await _slo()
    hour = _this_hour()
    start, end = hour - timedelta(hours=2), hour - timedelta(hours=1)
    busy = start + timedelta(minutes=10, seconds=5)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5, at=busy, latency_ms=200.0)

    resp = await client.get(f"/api/slos/{slo.id}/series", params={"from": start.isoformat(), "to": end.isoformat()})

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["slo_id"] == slo.id
    assert datetime.fromisoformat(data["from"]) == start
    assert datetime.fromisoformat(data["to"]) == end
    assert data["step_seconds"] == 60
    assert len(data["buckets"]) == 60  # one per minute of a whole hour
    assert datetime.fromisoformat(data["buckets"][0]["start"]) == start
    bucket = data["buckets"][10]
    assert datetime.fromisoformat(bucket["start"]) == start + timedelta(minutes=10)
    assert (bucket["total"], bucket["errors"]) == (1000.0, 5.0)
    assert bucket["sli"] == 0.995  # 5 of 1,000 failed
    assert bucket["burn_rate"] == 5.0  # 0.5 % against 0.1 % allowed
    assert bucket["p99_ms"] == pytest.approx(200.0, rel=0.025)  # the shared histogram's accuracy
    empty = data["buckets"][11]
    assert (empty["total"], empty["errors"]) == (0.0, 0.0)
    assert (empty["sli"], empty["burn_rate"], empty["p99_ms"]) == (None, None, None)


async def test_series_of_a_latency_slo_counts_its_slow_requests(client, memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=100.0)
    hour = _this_hour()
    start = hour - timedelta(hours=2)
    at = start + timedelta(minutes=3)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=98, latency_ms=50.0, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2, latency_ms=400.0, at=at)

    data = (await client.get(
        f"/api/slos/{slo.id}/series", params={"from": start.isoformat(), "to": (start + HOUR).isoformat()},
    )).json()["data"]

    bucket = data["buckets"][3]
    assert (bucket["total"], bucket["errors"], bucket["bad"]) == (100.0, 0.0, 2.0)  # slow, not failed
    assert bucket["sli"] == 0.98
    assert bucket["burn_rate"] == pytest.approx(2.0)  # 2% slow, 1% allowed
    assert bucket["p99_ms"] == pytest.approx(400.0, rel=0.025)  # to read


async def test_series_sums_into_the_90_day_step_with_one_store_read(client, memory_telemetry_store, store_reads):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=_ago(days=40))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=3000, errors=3, at=_ago(days=40, minutes=5))

    data = (await client.get(f"/api/slos/{slo.id}/series", params={"from": "now-90d", "to": "now"})).json()["data"]

    assert store_reads == ["sli_series"]
    assert data["step_seconds"] == 86400
    assert len(data["buckets"]) == 91  # 90 days from a day boundary, then the day still filling up
    busy = [b for b in data["buckets"] if b["total"] > 0]
    assert sum(b["total"] for b in busy) == 4000.0
    assert sum(b["errors"] for b in busy) == 4.0
    if len(busy) == 1:  # the two writes can straddle midnight
        assert busy[0]["sli"] == 0.999
        assert busy[0]["burn_rate"] == 1.0


async def test_a_short_old_range_reports_the_hours_the_store_answers_with(client, memory_telemetry_store):
    slo = await _slo()
    start = floor_to(_ago(days=20), HOUR)

    data = (await client.get(f"/api/slos/{slo.id}/series", params={
        "from": start.isoformat(), "to": (start + timedelta(hours=6)).isoformat(),
    })).json()["data"]

    assert data["step_seconds"] == 3600  # 5 minutes asked for; older than 7 days is hourly
    assert len(data["buckets"]) == 6


@pytest.mark.parametrize("params", [
    {"from": "yesterday"},
    {"from": "now", "to": "now-1h"},
    {"from": "now-91d", "to": "now"},
    {"from": "now-1h", "window": "1h"},
    {"window": "2h"},
    {"to": "2099-01-01T00:00:00Z"},
])
async def test_a_bad_range_is_a_422_on_series_and_status_history(client, memory_telemetry_store, params):
    slo = await _slo()
    assert (await client.get(f"/api/slos/{slo.id}/series", params=params)).status_code == 422
    assert (await client.get(f"/api/slos/{slo.id}/status-history", params=params)).status_code == 422


async def test_the_series_defaults_to_the_last_hour(client, memory_telemetry_store):
    slo = await _slo()

    data = (await client.get(f"/api/slos/{slo.id}/series")).json()["data"]

    assert data["step_seconds"] == 60
    # What was counted: from the start of the first minute, so up to a minute more than the hour.
    counted = datetime.fromisoformat(data["to"]) - datetime.fromisoformat(data["from"])
    assert HOUR <= counted < HOUR + timedelta(minutes=1)
    assert datetime.fromisoformat(data["from"]) == datetime.fromisoformat(data["buckets"][0]["start"])
    assert all(b["sli"] is None and b["burn_rate"] is None for b in data["buckets"])


# --- GET /budget-history ---------------------------------------------------------------------


def _points(data: dict) -> list[tuple[datetime, float | None]]:
    return [(datetime.fromisoformat(p["at"]), p["budget_remaining"]) for p in data["points"]]


async def test_budget_history_is_a_rolling_window_by_hand(client, memory_telemetry_store):
    """A 7-day SLO, so hourly points. 100,000 clean requests 3 days ago, 50 errors of
    1,000 a day ago: 50 ÷ (101,000 × 0.001) spent."""
    await _old_service()
    slo = await _slo(window_days=7)
    hour = _this_hour()
    clean_at, bad_at = hour - timedelta(days=3, minutes=30), hour - timedelta(days=1, minutes=30)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=clean_at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=50, at=bad_at)

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert (data["slo_id"], data["window_days"], data["step_seconds"]) == (slo.id, 7, 3600)
    points = dict(_points(data))
    # Nothing served yet: no data, never a full budget.
    assert points[hour - timedelta(days=4)] is None
    # After the clean traffic (its bucket closes on the hour): nothing failed, all of it left.
    assert points[hour - timedelta(days=3)] == 1.0
    # Just before the errors: still all of it.
    assert points[hour - timedelta(days=1, hours=1)] == 1.0
    # After them: 50 errors ÷ (101,000 × 0.001 allowed) = 0.49505 spent.
    assert points[hour - timedelta(days=1)] == pytest.approx(1 - 50 / 101, abs=1e-4)
    assert points[hour] == pytest.approx(1 - 50 / 101, abs=1e-4)
    # 168 past hours in the window and the point as of now, unless now is on the hour.
    assert len(data["points"]) in (168, 169)
    assert [p[0] for p in _points(data)] == sorted(p[0] for p in _points(data))


async def test_old_traffic_rolls_out_of_a_points_window(client, memory_telemetry_store):
    """Errors 10 days ago are in the 7-day window of a point 4 days ago, not of one 2 days ago."""
    await _old_service()
    slo = await _slo(window_days=7)
    hour = _this_hour()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=hour - timedelta(days=10))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(days=5))

    points = dict(_points((await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]))

    # At 4 days ago: 1 error of 2,000 with 2 allowed: half spent.
    assert points[hour - timedelta(days=4)] == 0.5
    # At 2 days ago the errors are 8 days back: 0 of 1,000.
    assert points[hour - timedelta(days=2)] == 1.0


async def test_the_last_point_is_get_budgets_figure(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(window_days=30)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=70_000, errors=7, at=_ago(days=12))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=30_000, errors=33, at=_ago(minutes=45))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert data["step_seconds"] == 21600
    assert len(data["points"]) in (120, 121)  # 30 days of 6 hours and the point as of now
    # 40 errors of 100,000 with 100 allowed: 0.6 left.
    assert budget["budget_remaining"] == 0.6
    assert data["points"][-1]["budget_remaining"] == budget["budget_remaining"]


async def test_the_last_point_agrees_with_a_correction_window_and_past_points_remove_it(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(window_days=7)
    hour = _this_hour()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=50, at=hour - timedelta(days=2))
    outage = hour - timedelta(hours=5, minutes=30)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1000, at=outage)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=outage - timedelta(minutes=10),
        end=outage + timedelta(minutes=10), reason="drill", created_by="ops",
    ))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    points = dict(_points((await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]))

    # 50 errors of 100,000 with 100 allowed: half left, with or without the outage's hour.
    assert budget["budget_remaining"] == 0.5
    assert list(points.values())[-1] == 0.5
    assert points[hour - timedelta(hours=6)] == 0.5  # before the outage
    assert points[hour - timedelta(hours=5)] == 0.5  # after it: removed, so no cliff


async def test_budget_history_with_no_requests_is_all_no_data(client, memory_telemetry_store):
    slo = await _slo(window_days=7)

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert data["points"]
    assert all(p["budget_remaining"] is None for p in data["points"])


async def test_an_slo_younger_than_its_window_has_no_data_before_its_traffic(client, memory_telemetry_store):
    """Traffic only in the last 3 days of a 30-day window."""
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(days=3)))
    slo = await _slo(window_days=30)
    hour = _this_hour()
    first = floor_to(hour - timedelta(days=3), timedelta(hours=6))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=1, at=first + timedelta(hours=1))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    points = dict(_points(data))
    assert points[first] is None
    assert points[first + timedelta(hours=6)] == 0.0  # 1 error of 1,000 with exactly 1 allowed
    assert all(v is None for at, v in points.items() if at <= first)
    assert data["points"][-1]["budget_remaining"] == budget["budget_remaining"] == 0.0


async def test_an_slo_created_today_reads_the_traffic_before_it_as_its_budget_does(client, memory_telemetry_store):
    await _old_service()
    slo = await _slo(window_days=7, created_at=_ago(hours=1))
    hour = _this_hour()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, errors=1, at=hour - timedelta(days=3))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    points = dict(_points((await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]))

    assert budget["budget_remaining"] == 0.5  # 1 error with 2 allowed
    assert points[hour - timedelta(days=2)] == 0.5  # measured, though the SLO didn't exist yet
    assert list(points.values())[-1] == 0.5


async def test_a_latency_budget_history_is_the_rolling_window(client, memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=100.0, window_days=7)
    hour = _this_hour()
    # 0.5% over the threshold, of a 1% budget, then nothing wrong: half the budget stays spent.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=9950, latency_ms=50.0, at=hour - timedelta(hours=5, minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=50, latency_ms=150.0, at=hour - timedelta(hours=5, minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10, latency_ms=50.0, at=_ago(minutes=3))
    await _measure_and_save(slo)

    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]
    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    points = dict(_points(data))
    assert data["step_seconds"] == 3600
    assert points[hour - timedelta(hours=5)] == pytest.approx(0.5, abs=0.001)
    assert points[hour - timedelta(hours=3)] == pytest.approx(0.5, abs=0.001)  # a quiet hour is the window's too
    assert points[hour - timedelta(hours=6)] is None  # before its first request
    assert data["points"][-1]["budget_remaining"] == budget["budget_remaining"] == pytest.approx(0.5, abs=0.002)


async def test_budget_history_read_count(client, memory_telemetry_store, store_reads):
    """A 90-day window: one read for the past points and two for the point as of now."""
    slo = await _slo(window_days=90)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=_ago(days=100))

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert sorted(store_reads) == ["sli_series", "sli_window", "sli_window"]
    assert data["step_seconds"] == 86400
    assert len(data["points"]) in (90, 91)
    # The traffic 100 days ago is in the 90-day window of a point 20 days ago, not of today's.
    points = dict(_points(data))
    assert points[floor_to(_ago(days=20), timedelta(days=1))] == 1.0
    assert data["points"][-1]["budget_remaining"] is None


async def test_each_correction_window_adds_two_reads_never_one_per_point(client, memory_telemetry_store, store_reads):
    slo = await _slo(window_days=90)
    for days in (3, 40):
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=_ago(days=days, minutes=20), end=_ago(days=days, minutes=10),
            reason="drill", created_by="ops",
        ))

    await client.get(f"/api/slos/{slo.id}/budget-history")

    assert sorted(store_reads) == ["sli_inside"] * 4 + ["sli_series"] + ["sli_window"] * 2


@pytest.mark.parametrize(("window_days", "step_seconds", "points"), [
    (1, 900, 96),  # the 24 h step
    (4, 3600, 96),  # 15 minutes asked for, but a read starting 8 days ago is hourly
    (28, 21600, 112),  # not one of the page's ranges: 672 hours is over the limit, so 6 hours
])
async def test_budget_history_reports_the_step_it_used(client, memory_telemetry_store, window_days, step_seconds, points):
    slo = await _slo(window_days=window_days)

    data = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert data["step_seconds"] == step_seconds
    assert len(data["points"]) in (points, points + 1)


# --- GET /status-history?from&to -------------------------------------------------------------


async def test_status_history_over_a_range_by_hand(client, memory_telemetry_store):
    slo = await _slo()
    hour = _this_hour()
    start, end = hour - timedelta(hours=3), hour - timedelta(hours=2)
    # A 60-minute range: one-minute slices. Minute 10: 0.05 % errors, healthy. Minute 20: 50 %, breached.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, errors=1, at=start + timedelta(minutes=10))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=2000, errors=1000, at=start + timedelta(minutes=20))

    resp = await client.get(f"/api/slos/{slo.id}/status-history", params={"from": start.isoformat(), "to": end.isoformat()})

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert datetime.fromisoformat(data["period_start"]) == start
    assert datetime.fromisoformat(data["period_end"]) == end
    segments = [
        (datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]), s["status"], s["avg_sli"])
        for s in data["segments"]
    ]
    assert segments == [
        (start + timedelta(minutes=10), start + timedelta(minutes=11), "healthy", 0.9995),
        (start + timedelta(minutes=20), start + timedelta(minutes=21), "breached", 0.5),
    ]
    # One minute of sixty each, the other 58 with no requests.
    assert data["summary"]["healthy_pct"] == 1.7
    assert data["summary"]["breached_pct"] == 1.7
    assert data["summary"]["no_data_pct"] == 96.7


async def test_a_gap_between_two_healthy_hours_is_not_healthy(client, memory_telemetry_store):
    slo = await _slo()
    hour = _this_hour()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(hours=5, minutes=30))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(hours=2, minutes=30))

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={
        "from": (hour - timedelta(days=8)).isoformat(), "to": hour.isoformat(),
    })).json()["data"]

    assert [(datetime.fromisoformat(s["start"]), s["status"]) for s in data["segments"]] == [
        (hour - timedelta(hours=6), "healthy"), (hour - timedelta(hours=3), "healthy"),
    ]
    # 2 hours of 192.
    assert data["summary"]["healthy_pct"] == 1.0


async def test_touching_hours_merge_with_the_mean_of_their_sli(client, memory_telemetry_store):
    slo = await _slo(target=0.9)
    hour = _this_hour()
    # 1 %, 3 % and 5 % errors over three touching hours: all under 10 %, one healthy segment.
    for hours, errors in ((3, 10), (2, 30), (1, 50)):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=errors, at=hour - timedelta(hours=hours) + timedelta(minutes=5))

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={
        "from": (hour - timedelta(days=8)).isoformat(), "to": hour.isoformat(),
    })).json()["data"]

    assert len(data["segments"]) == 1
    assert data["segments"][0]["status"] == "healthy"
    assert data["segments"][0]["avg_sli"] == 0.97


async def test_an_old_range_counts_whole_hours_and_says_so(client, memory_telemetry_store):
    slo = await _slo()
    hour = _this_hour()
    # Two hours of traffic; the range asks for the last 30 minutes of one and first 30 of the next.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(days=8, minutes=50))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(days=8) + timedelta(minutes=10))
    start, end = hour - timedelta(days=8, minutes=30), hour - timedelta(days=8) + timedelta(minutes=30)

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={
        "from": start.isoformat(), "to": end.isoformat(),
    })).json()["data"]

    # An old range has only whole hours: both come back, as period_start and period_end say.
    counted = (hour - timedelta(days=8, hours=1), hour - timedelta(days=8) + HOUR)
    assert (datetime.fromisoformat(data["period_start"]), datetime.fromisoformat(data["period_end"])) == counted
    assert [(datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"])) for s in data["segments"]] == [counted]
    assert data["summary"]["healthy_pct"] == 100.0


async def test_period_still_works_and_a_30_day_range_says_the_same(client, memory_telemetry_store):
    slo = await _slo()
    hour = _this_hour()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, at=hour - timedelta(days=4))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=hour - timedelta(days=2))

    by_default = (await client.get(f"/api/slos/{slo.id}/status-history")).json()["data"]
    by_period = (await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "30d"})).json()["data"]
    by_range = (await client.get(f"/api/slos/{slo.id}/status-history", params={"from": "now-30d", "to": "now"})).json()["data"]

    for data in (by_default, by_period, by_range):
        assert [s["status"] for s in data["segments"]] == ["healthy", "breached"]
    assert by_period["segments"] == by_range["segments"]
    assert by_period["summary"] == by_range["summary"]


async def test_period_and_range_together_are_a_422_and_a_bad_period_stays_a_400(client, memory_telemetry_store):
    slo = await _slo()

    both = await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "7d", "from": "now-1h"})
    assert both.status_code == 422
    assert (await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "5d"})).status_code == 400


async def test_a_range_without_requests_is_one_no_data_segment(client, memory_telemetry_store):
    slo = await _slo()

    data = (await client.get(f"/api/slos/{slo.id}/status-history", params={"from": "now-6h", "to": "now"})).json()["data"]

    assert [s["status"] for s in data["segments"]] == ["no_data"]
    assert data["summary"]["no_data_pct"] == 100


# --- tenants and an unavailable store ------------------------------------------------------------

ROUTES = ("budget", "series", "budget-history", "status-history")


@pytest.mark.parametrize("route", ROUTES)
async def test_another_tenants_slo_is_a_404(client, memory_telemetry_store, route):
    mine = get_tenant_id()
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    slo = await _slo()
    set_tenant_id(mine)

    assert (await client.get(f"/api/slos/{slo.id}/{route}")).status_code == 404


@pytest.mark.parametrize("route", ("series", "budget-history", "status-history"))
async def test_a_down_store_is_a_503_never_no_data(client, memory_telemetry_store, route):
    slo = await _slo()
    memory_telemetry_store.available = False

    assert (await client.get(f"/api/slos/{slo.id}/{route}")).status_code == 503


async def test_a_series_never_reads_another_tenants_traffic(client, memory_telemetry_store):
    slo = await _slo()
    other = f"test_{uuid.uuid4().hex[:8]}"
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=500, at=_ago(minutes=5), tenant_id=other)

    data = (await client.get(f"/api/slos/{slo.id}/series")).json()["data"]
    history = (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]

    assert sum(b["total"] for b in data["buckets"]) == 0
    assert history["points"][-1]["budget_remaining"] is None


