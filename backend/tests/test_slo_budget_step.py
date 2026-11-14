"""GET /api/slos/{id}/budget-step: how the budget burndown came to one of its points.

    GET /budget-history ──▶ points (at, budget_remaining, partial), as_of, step_seconds
         │  a click on the point at `at`: its at, and the history's as_of
         ▼
    GET /budget-step ─────▶ after == that point; before, the point a step earlier; step, what entered
                            the window and how much of it corrections take out; leaving, what left it

        after = before + (step − step.corrected_out) − leaving        (total and bad alike)

The server's clock is held still, as in test_slo_drill.py, at 29.5 s past the 37th minute of an hour, so
no point is on the clock. Requests come in bursts in the middle of a step, with whole-number weights, so
each sum is exact and a test knows which point a burst enters and which one it leaves.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.auth import dependencies
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.models.telemetry_store import RetentionSettings
from agenttel_server.platform import time_range as time_range_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, floor_to
from tests.test_slo_drill import OPERATION, SERVICE, Clock, _api_key, _drill, _iso, _span, _time

# The window's shares, back from the clock's step, where the bursts are: three old enough to leave
# some point's window, three inside today's. A burst in the last step comes after them.
SHARES = (1.75, 1.4, 1.1, 0.8, 0.45, 0.2)
CORRECTED = (2, 4)  # the bursts correction windows cover: one leaves a point's window, one enters one
KINDS = {  # (kind of SLO, window_days)
    "availability, 7 days": (SloType.AVAILABILITY, 7),
    "availability, 30 days": (SloType.AVAILABILITY, 30),
    "latency, 7 days": (SloType.LATENCY, 7),
}


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (time_range_module, slos_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


@dataclass(frozen=True)
class Burst:
    """Requests at one time: fast ones that succeed, slow ones (450 ms) that succeed, and failed ones
    (1.3 s). A latency SLO at 300 ms counts the slow and the failed as bad."""

    at: datetime
    ok: float
    slow: float
    errors: float

    @property
    def total(self) -> float:
        return self.ok + self.slow + self.errors

    def bad(self, slo: SloDefinition) -> float:
        return self.errors if slo.slo_type is SloType.AVAILABILITY else self.slow + self.errors

    def counts(self, slo: SloDefinition) -> dict:
        return {"total": self.total, "bad": self.bad(slo)}


async def _write(store, bursts: list[Burst]) -> None:
    spans = []
    for burst in bursts:
        spans += [
            _span(burst.at, ms=80.0, weight=burst.ok),
            _span(burst.at, ms=450.0, weight=burst.slow),
            _span(burst.at, ms=1300.0, error=True, weight=burst.errors),
        ]
    await store.write_spans(get_tenant_id(), [span for span in spans if span.sample_weight > 0])


async def _slo(slo_type: SloType = SloType.AVAILABILITY, window_days: int = 7) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{SERVICE} {slo_type.value}", service_name=SERVICE, operation_name=OPERATION,
        slo_type=slo_type, target=0.995 if slo_type is SloType.AVAILABILITY else 300.0, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


def _bursts(now: datetime, step: timedelta, steps: int) -> list[Burst]:
    """One burst in the middle of a step at each share of the window (``steps`` steps) back, and one in
    the last step, each its own size."""
    current = floor_to(now, step)
    bursts = [
        Burst(current - int(share * steps) * step + step / 2, ok=1000.0 * (i + 1), slow=3.0 * i + 1, errors=i + 2.0)
        for i, share in enumerate(SHARES)
    ]
    return [*bursts, Burst(now - 3 * MINUTE, ok=500.0, slow=4.0, errors=9.0)]


async def _traffic(store, slo: SloDefinition, now: datetime) -> tuple[list[Burst], timedelta]:
    """The bursts for this SLO's window, and correction windows over two of them."""
    window = timedelta(days=slo.window_days)
    step = HOUR if slo.window_days == 7 else 6 * HOUR  # the history's steps (chart_step)
    bursts = _bursts(now, step, window // step)
    await _write(store, bursts)
    for n in CORRECTED:
        await storage.create_correction_window(CorrectionWindow(
            id=str(uuid.uuid4()), slo_id=slo.id, start=bursts[n].at - 10 * MINUTE, end=bursts[n].at + 10 * MINUTE,
            reason="drill", created_by="ops",
        ))
    return bursts, step


async def _history(client, slo: SloDefinition) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/budget-history")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _step(client, slo: SloDefinition, at: str, as_of: str, headers: dict | None = None) -> dict:
    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={"at": at, "as_of": as_of}, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"]


def _points(history: dict) -> dict[datetime, int]:
    return {_time(point["at"]): i for i, point in enumerate(history["points"])}


def _entering(burst: Burst, step: timedelta) -> datetime:
    """The point whose step a burst is in."""
    return floor_to(burst.at, step) + step


def _picked(history: dict, bursts: list[Burst], step: timedelta, window: timedelta) -> list[int]:
    """The past points a burst enters or leaves, and the first and the last past point."""
    index = _points(history)
    times = [t for b in bursts for t in (_entering(b, step), _entering(b, step) + window)]
    return sorted({0, len(index) - 2, *(index[t] for t in times if t in index and index[t] < len(index) - 1)})


def _as_the_history_has_it(after: dict, point: dict) -> None:
    assert (_time(after["at"]), after["budget_remaining"], after["partial"]) == (
        _time(point["at"]), point["budget_remaining"], point["partial"],
    )


def _adds_up(data: dict) -> None:
    """after = before + (step − corrected_out) − leaving, exactly: the counts are whole numbers."""
    before, after, step, leaving = data["before"], data["after"], data["step"], data["leaving"]
    for field in ("total", "bad"):
        entered = step[field] - step["corrected_out"][field]
        assert after[field] == before[field] + entered - leaving[field], field


# --- after is the point the history drew ------------------------------------------------------


@pytest.mark.parametrize("kind", list(KINDS))
async def test_after_is_the_budget_history_point_at_the_same_at_and_as_of(client, memory_telemetry_store, clock, kind):
    slo_type, window_days = KINDS[kind]
    slo = await _slo(slo_type, window_days)
    bursts, step = await _traffic(memory_telemetry_store, slo, clock.at)
    history = await _history(client, slo)
    points = history["points"]
    assert history["step_seconds"] == step.total_seconds()

    picked = _picked(history, bursts, step, timedelta(days=window_days))
    assert len(picked) == 8  # the first and the last past point, three bursts entering and three leaving
    for i in [*picked, len(points) - 1]:
        data = await _step(client, slo, points[i]["at"], history["as_of"])
        _as_the_history_has_it(data["after"], points[i])
        if i:
            _as_the_history_has_it(data["before"], points[i - 1])
        else:
            assert data["before"] is None
        assert (data["at"], data["as_of"]) == (data["after"]["at"], history["as_of"])
        assert (data["window_days"], data["step_seconds"]) == (window_days, history["step_seconds"])
        assert data["last"] is (i == len(points) - 1)
        after = data["after"]
        assert after["allowed_bad"] == pytest.approx(after["total"] * (1 - slo.objective), abs=1e-3)
        if after["total"]:
            spent = after["bad"] / (after["total"] * (1 - slo.objective))
            assert after["budget_remaining"] == pytest.approx(max(0.0, 1 - spent), abs=1e-4)
        else:
            assert after["budget_remaining"] is None


# --- the before/step/leaving identity -----------------------------------------------------------


@pytest.mark.parametrize("kind", list(KINDS))
async def test_a_point_is_the_one_before_plus_what_entered_less_what_left(client, memory_telemetry_store, clock, kind):
    """Each burst enters the point at the end of its step, and leaves the one a window later. One a
    correction window covers enters with all of it taken out, so it leaves nothing either."""
    slo_type, window_days = KINDS[kind]
    window = timedelta(days=window_days)
    slo = await _slo(slo_type, window_days)
    bursts, step = await _traffic(memory_telemetry_store, slo, clock.at)
    history = await _history(client, slo)
    points, index = history["points"], _points(history)

    for i in _picked(history, bursts, step, window):
        data = await _step(client, slo, points[i]["at"], history["as_of"])
        if i:
            assert _time(data["before"]["at"]) == _time(data["after"]["at"]) - step
            _adds_up(data)

    entered = left = 0
    nothing = {"total": 0.0, "bad": 0.0}
    for n, burst in enumerate(bursts[:-1]):
        corrected = burst.counts(slo) if n in CORRECTED else nothing
        if (at := _entering(burst, step)) in index:
            data = await _step(client, slo, points[index[at]]["at"], history["as_of"])
            assert {f: data["step"][f] for f in ("total", "bad")} == burst.counts(slo)
            assert data["step"]["corrected_out"] == corrected
            # The panel's breakdown over the same step, with the history's plan, counts what entered.
            figures = (await _drill(client, slo, {
                "from": _iso(at - step), "to": points[index[at]]["at"], "step": history["step_seconds"],
                "resolution": history["resolution_seconds"], "as_of": history["as_of"],
            }))["figures"]
            assert (figures["total"], figures["bad"]) == (data["step"]["total"], data["step"]["bad"])
            entered += 1
        if (at := _entering(burst, step) + window) in index:
            data = await _step(client, slo, points[index[at]]["at"], history["as_of"])
            assert data["leaving"] == (nothing if n in CORRECTED else burst.counts(slo))
            _adds_up(data)
            left += 1
    assert (entered, left) == (3, 3)


# --- the last point --------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(KINDS))
async def test_the_last_point_is_as_of_now_and_nothing_is_said_to_leave(client, memory_telemetry_store, clock, kind):
    """The point as of now is GET /budget's reading: today's window, the corrected burst taken out. Its step
    runs from the point before it to as_of, and holds the last burst, as the panel's breakdown counts it."""
    slo_type, window_days = KINDS[kind]
    window = timedelta(days=window_days)
    slo = await _slo(slo_type, window_days)
    bursts, step = await _traffic(memory_telemetry_store, slo, clock.at)
    history = await _history(client, slo)
    points = history["points"]

    data = await _step(client, slo, points[-1]["at"], history["as_of"])

    assert data["last"] is True and data["leaving"] is None
    assert _time(data["at"]) == _time(history["as_of"]) == clock.at
    _as_the_history_has_it(data["after"], points[-1])
    _as_the_history_has_it(data["before"], points[-2])
    in_window = [b for n, b in enumerate(bursts) if clock.at - window <= b.at and n not in CORRECTED]
    assert (data["after"]["total"], data["after"]["bad"]) == (
        sum(b.total for b in in_window), sum(b.bad(slo) for b in in_window),
    )
    assert data["after"]["allowed_bad"] == round(data["after"]["total"] * (1 - slo.objective), 3)
    assert {f: data["step"][f] for f in ("total", "bad")} == bursts[-1].counts(slo)
    assert data["step"]["corrected_out"] == {"total": 0.0, "bad": 0.0}
    figures = (await _drill(client, slo, {
        "from": points[-2]["at"], "to": history["as_of"], "step": history["step_seconds"],
        "resolution": history["resolution_seconds"], "as_of": history["as_of"],
    }))["figures"]
    assert (figures["total"], figures["bad"]) == (data["step"]["total"], data["step"]["bad"])
    assert _time(points[-2]["at"]) == floor_to(clock.at, step)


# --- a partial point -------------------------------------------------------------------------------


async def test_a_partial_point_is_the_historys_over_what_the_store_holds(client, clock):
    """A 7-day SLO on a store keeping 10 days: a point whose window starts over an hour before what's held
    is partial, its window counted from where the store holds, and nothing older can leave it. A later
    point's window starts inside what's held, and the burst at its start leaves it."""
    store = MemoryTelemetryStore(now=lambda: clock.at)
    telemetry_store.set_backend(store)
    slo = await _slo(SloType.AVAILABILITY, 7)
    current = floor_to(clock.at, HOUR)
    gone = Burst(current - 11 * DAY + 30 * MINUTE, ok=9000.0, slow=0.0, errors=50.0)
    kept = Burst(current - 9 * DAY + 30 * MINUTE, ok=7000.0, slow=0.0, errors=5.0)
    recent = Burst(current - 5 * DAY + 30 * MINUTE, ok=3000.0, slow=0.0, errors=3.0)
    await _write(store, [gone, kept, recent])
    await store.apply_retention(RetentionSettings(raw_days=10, minute_rollup_days=10, hourly_rollup_days=10))
    held_from = current - 10 * DAY + HOUR  # the first whole hour after where the pass cut
    history = await _history(client, slo)
    points, index = history["points"], _points(history)
    assert _time(history["covered_from"]) == held_from

    # The step recent is in: its window would start 12 days back, so it's counted from held_from.
    at = _entering(recent, HOUR)
    data = await _step(client, slo, points[index[at]]["at"], history["as_of"])
    _as_the_history_has_it(data["after"], points[index[at]])
    _as_the_history_has_it(data["before"], points[index[at] - 1])
    assert data["after"]["partial"] is True and data["before"]["partial"] is True
    assert (data["after"]["total"], data["after"]["bad"]) == (kept.total + recent.total, kept.errors + recent.errors)
    # 8 failed of 10,008 with 50.04 allowed; the 50 that failed 11 days ago aren't held.
    assert data["after"]["budget_remaining"] == pytest.approx(1 - 8.0 / 50.04, abs=1e-4)
    assert data["leaving"] == {"total": 0.0, "bad": 0.0}
    _adds_up(data)

    # A window later than kept's step: its window starts inside what's held, and kept leaves it.
    at = _entering(kept, HOUR) + 7 * DAY
    data = await _step(client, slo, points[index[at]]["at"], history["as_of"])
    _as_the_history_has_it(data["after"], points[index[at]])
    assert data["after"]["partial"] is False
    assert data["leaving"] == {"total": kept.total, "bad": kept.errors}
    assert (data["after"]["total"], data["after"]["bad"]) == (recent.total, recent.errors)
    _adds_up(data)

    # The first point whose window starts no more than an hour before what's held isn't partial.
    first_whole = held_from + 7 * DAY - HOUR
    assert [p["partial"] for p in points[index[first_whole] - 1:index[first_whole] + 1]] == [True, False]
    data = await _step(client, slo, points[index[first_whole]]["at"], history["as_of"])
    _as_the_history_has_it(data["after"], points[index[first_whole]])
    _adds_up(data)


# --- the envelope, and refusals --------------------------------------------------------------------


async def test_the_answer_is_in_the_envelope(client, memory_telemetry_store, clock):
    slo = await _slo()
    await _traffic(memory_telemetry_store, slo, clock.at)
    history = await _history(client, slo)
    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={
        "at": history["points"][-2]["at"], "as_of": history["as_of"],
    })

    body = resp.json()
    assert set(body) == {"data", "error", "meta"}
    assert "timestamp" in body["meta"]
    data = body["data"]
    assert list(data) == ["at", "as_of", "window_days", "step_seconds", "last", "before", "after", "step", "leaving"]
    for point in (data["before"], data["after"]):
        assert list(point) == ["at", "budget_remaining", "total", "bad", "allowed_bad", "partial"]
    assert list(data["step"]) == ["total", "bad", "corrected_out"]
    assert list(data["step"]["corrected_out"]) == list(data["leaving"]) == ["total", "bad"]


async def test_an_slo_that_isnt_there_is_a_404(client, memory_telemetry_store, clock, isolated_test_tenant):
    slo = await _slo()
    history = await _history(client, slo)
    params = {"at": history["points"][-2]["at"], "as_of": history["as_of"]}

    assert (await client.get("/api/slos/nope/budget-step", params=params)).status_code == 404

    set_tenant_id(f"other_{uuid.uuid4().hex[:8]}")
    theirs = await _slo()
    set_tenant_id(isolated_test_tenant)
    resp = await client.get(f"/api/slos/{theirs.id}/budget-step", params=params)
    assert resp.status_code == 404
    assert "removed_at" not in resp.json()

    assert (await client.delete(f"/api/slos/{slo.id}")).status_code == 200
    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params=params)
    assert resp.status_code == 404
    assert resp.json()["detail"] == f"SLO {slo.name} was removed"
    assert resp.json()["removed_at"]


async def test_a_point_the_history_doesnt_have_or_an_old_one_is_a_422(client, memory_telemetry_store, clock):
    slo = await _slo()
    history = await _history(client, slo)
    at, as_of = history["points"][-2]["at"], history["as_of"]

    async def refused(**params) -> str:
        resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={"at": at, "as_of": as_of, **params})
        assert resp.status_code == 422, resp.text
        return resp.json()["detail"]

    assert await refused(at=_iso(_time(at) + MINUTE)) == "at must be one of the budget history's points, as its response gave it"
    assert await refused(at=_iso(_time(history["points"][0]["at"]) - HOUR)) == (
        "at must be one of the budget history's points, as its response gave it"
    )
    assert await refused(at=_iso(_time(as_of) + MINUTE)) == "at can't be after the chart's as_of"
    assert await refused(at="now-1h") == "at must be an ISO 8601 time from the chart's response"
    clock.at += HOUR + MINUTE
    assert "out of date" in await refused()
    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={"at": at})
    assert resp.status_code == 422


async def test_an_at_that_cant_be_a_point_is_refused_before_any_read(client, memory_telemetry_store, clock, monkeypatch):
    """An at off the history's step, or outside its window, can't be one of its points: the 422 comes before
    the history's reads (the series over two windows, each correction window's, and the budget's own),
    which the route has no turn at the gate to hold back."""
    slo = await _slo()
    history = await _history(client, slo)
    at, as_of = _time(history["points"][-2]["at"]), history["as_of"]

    async def unread(*args, **kwargs):
        raise AssertionError("read the telemetry for an at that can't be a point")

    for read in ("sli_series", "sli_window", "sli_inside", "sli_window_start"):
        monkeypatch.setattr(memory_telemetry_store, read, unread)
    for off in (at + MINUTE, at - HOUR / 2, at - 7 * DAY, _time(as_of) - 7 * DAY):
        resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={"at": _iso(off), "as_of": as_of})
        assert resp.status_code == 422, (off, resp.text)
        assert resp.json()["detail"] == "at must be one of the budget history's points, as its response gave it"


async def test_a_window_that_cant_be_read_is_a_422(client, memory_telemetry_store, clock):
    slo = await _slo(window_days=500)

    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={"at": _iso(clock.at), "as_of": _iso(clock.at)})

    assert resp.status_code == 422
    assert resp.json()["detail"] == "This SLO's window_days (500) can't be read: set one of 7, 28, 30, 90 with PATCH"


async def test_a_store_that_cant_answer_is_a_503_in_the_envelope(client, memory_telemetry_store, clock):
    slo = await _slo()
    history = await _history(client, slo)

    memory_telemetry_store.available = False
    resp = await client.get(f"/api/slos/{slo.id}/budget-step", params={
        "at": history["points"][-2]["at"], "as_of": history["as_of"],
    })

    assert resp.status_code == 503
    assert resp.json()["data"] is None and resp.json()["error"]


# --- who can read it -----------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["viewer", "viewer's API key", "read-only demo visitor", "another tenant's viewer"])
async def test_whoever_reads_the_burndown_reads_its_steps(
    client, memory_telemetry_store, as_role, isolated_test_tenant, monkeypatch, caller,
):
    """Any signed-in role, an API key, and on a read-only demo a visitor without credentials, as on
    /budget-history; a viewer of another tenant finds neither."""
    slo = await _slo()
    await _write(memory_telemetry_store, [Burst(datetime.now(timezone.utc) - 2 * HOUR, ok=90.0, slow=0.0, errors=10.0)])
    if caller == "viewer":
        headers = await as_role(Role.VIEWER)
    elif caller == "viewer's API key":
        await as_role(Role.VIEWER)  # auth on
        headers = await _api_key(Role.VIEWER, isolated_test_tenant)
    elif caller == "read-only demo visitor":
        await as_role(Role.VIEWER)
        monkeypatch.setattr(settings, "read_only_demo", True)
        monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)  # the demo shows this test's tenant
        headers = {}
    else:
        await as_role(Role.VIEWER)
        other = f"other_{uuid.uuid4().hex[:8]}"
        name = f"u{uuid.uuid4().hex[:10]}"
        user = await auth_storage.create_user(UserCreate(
            username=name, password="a-test-password-1", email=f"{name}@test.local", role=Role.VIEWER, tenant_id=other,
        ))
        token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, Role.VIEWER.value, other)
        headers = {"Authorization": f"Bearer {token}"}

    resp = await client.get(f"/api/slos/{slo.id}/budget-history", headers=headers)
    if caller == "another tenant's viewer":
        assert resp.status_code == 404
        now = _iso(datetime.now(timezone.utc))
        assert (await client.get(
            f"/api/slos/{slo.id}/budget-step", headers=headers, params={"at": now, "as_of": now},
        )).status_code == 404
        return
    assert resp.status_code == 200, resp.text
    history = resp.json()["data"]
    data = await _step(client, slo, history["points"][-1]["at"], history["as_of"], headers)
    assert (data["after"]["total"], data["after"]["bad"]) == (100.0, 10.0)
    data = await _step(client, slo, history["points"][-2]["at"], history["as_of"], headers)
    _as_the_history_has_it(data["after"], history["points"][-2])
