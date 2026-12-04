"""GET /api/slos/{id}/correction-windows?from&to: the corrections a drill-down's What changed lists.

    the panel's selection ──▶ from − 1 h, and to (no later than now)
         ▼
    GET /correction-windows?from&to ──▶ the SLO's windows overlapping [from, to): each starts before to
                                        and ends after from, however long ago; oldest first

A correction stays in the chart's bars and in the drill-down's figures; only the budget leaves it out.
Without from and to the list is what it was (test_correction_windows.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.auth import dependencies
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.slo import CorrectionWindow, SloDefinition
from agenttel_server.platform import time_range as time_range_module
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry_store.series import DAY, HOUR, MINUTE, floor_to
from tests.test_slo_drill import (
    Clock,
    _api_key,
    _chart,
    _drill,
    _index,
    _iso,
    _pin,
    _same_figures,
    _slo,
    _span,
    _time,
)

QUARTER = 15 * MINUTE  # the 24-hour chart's step


@pytest.fixture
async def slo() -> SloDefinition:
    return await _slo()


@pytest.fixture
def clock(monkeypatch) -> Clock:
    held = Clock(floor_to(datetime.now(timezone.utc), HOUR) - timedelta(minutes=22, seconds=30.5))
    for module in (time_range_module, slos_api):
        monkeypatch.setattr(module, "datetime", held.datetime)
    return held


def _start() -> datetime:
    """A range's start a day ago, on a minute."""
    return floor_to(datetime.now(timezone.utc) - DAY, MINUTE)


async def _saved(slo_id: str, start: datetime, end: datetime) -> str:
    """Saved directly: POST takes none older than 90 days, and these needn't measure anything."""
    window = CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo_id, start=start, end=end, reason="planned failover drill", created_by="ops",
    )
    await storage.create_correction_window(window)
    return window.id


async def _windows(client, slo_id: str, params: dict, headers: dict | None = None) -> list[dict]:
    resp = await client.get(f"/api/slos/{slo_id}/correction-windows", params=params, headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    return body["data"]


async def _listed(client, slo_id: str, start: datetime | str, end: datetime | str, headers: dict | None = None) -> list[str]:
    params = {"from": start if isinstance(start, str) else _iso(start), "to": end if isinstance(end, str) else _iso(end)}
    return [window["id"] for window in await _windows(client, slo_id, params, headers)]


# --- which ones a range lists ---------------------------------------------------------------------


# The range is [T, T + 2 h); each case is one correction, in minutes from T.
@pytest.mark.parametrize(("starts", "ends", "listed"), [
    pytest.param(-120, -60, False, id="ends before from"),
    pytest.param(-60, 0, False, id="ends at from"),
    pytest.param(-30, 30, True, id="crosses from"),
    pytest.param(30, 60, True, id="inside"),
    pytest.param(-60, 180, True, id="holds the whole range"),
    pytest.param(90, 150, True, id="crosses to"),
    pytest.param(120, 180, False, id="starts at to"),
    pytest.param(150, 210, False, id="starts after to"),
])
async def test_a_correction_is_listed_when_it_overlaps_the_range(client, slo, starts, ends, listed):
    t = _start()
    window = await _saved(slo.id, t + starts * MINUTE, t + ends * MINUTE)

    assert await _listed(client, slo.id, t, t + 2 * HOUR) == ([window] if listed else [])


async def test_they_come_oldest_first_as_the_plain_list_has_them(client, slo):
    t = _start()
    later = await _saved(slo.id, t + 60 * MINUTE, t + 70 * MINUTE)
    first = await _saved(slo.id, t - 30 * MINUTE, t + 10 * MINUTE)
    last = await _saved(slo.id, t + 100 * MINUTE, t + 130 * MINUTE)
    await _saved(slo.id, t + 130 * MINUTE, t + 150 * MINUTE)  # after the range

    listed = await _windows(client, slo.id, {"from": _iso(t), "to": _iso(t + 2 * HOUR)})

    assert [window["id"] for window in listed] == [first, later, last]
    plain = {window["id"]: window for window in await _windows(client, slo.id, {})}
    assert listed == [plain[window["id"]] for window in listed]  # every field, as the plain list has it


async def test_a_range_reaches_corrections_older_than_any_period(client, slo):
    """The 90-day chart's first bucket starts up to a day before the page's from, and What changed reads the
    hour before it: a drag over the whole chart asks about 91 days and an hour, past the longest period."""
    now = datetime.now(timezone.utc)
    old = await _saved(slo.id, now - 91 * DAY, now - 91 * DAY + 30 * MINUTE)

    assert old not in [window["id"] for window in await _windows(client, slo.id, {"period": "90d"})]
    assert await _listed(client, slo.id, now - 91 * DAY - HOUR, now) == [old]


async def test_times_are_read_as_every_range_reads_them(client, slo, clock):
    """Relative to the server's now, or ISO 8601 with any offset; a to past now lists a correction planned
    ahead, since nothing here reads telemetry."""
    recent = await _saved(slo.id, clock.at - 90 * MINUTE, clock.at - 80 * MINUTE)
    planned = await _saved(slo.id, clock.at + HOUR, clock.at + 2 * HOUR)

    assert await _listed(client, slo.id, "now-2h", "now") == [recent]
    assert await _listed(client, slo.id, "now-2h", "now-81m") == [recent]
    assert await _listed(client, slo.id, "now-2h", "now-90m") == []
    in_two = (clock.at + 3 * HOUR).astimezone(timezone(timedelta(hours=2))).isoformat()
    assert await _listed(client, slo.id, "now-2h", in_two) == [recent, planned]


async def test_only_this_slos_windows_in_this_tenant_are_listed(client, slo, isolated_test_tenant):
    t = _start()
    mine = await _saved(slo.id, t, t + HOUR)
    await _saved(str(uuid.uuid4()), t, t + HOUR)  # another SLO's
    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    try:
        await _saved(slo.id, t + 10 * MINUTE, t + 20 * MINUTE)  # another tenant's, naming the same SLO id
    finally:
        set_tenant_id(isolated_test_tenant)

    assert await _listed(client, slo.id, t, t + 2 * HOUR) == [mine]
    assert [window.id for window in await storage.list_correction_windows_overlapping(slo.id, t, t + 2 * HOUR)] == [mine]


# --- what it refuses --------------------------------------------------------------------------------


@pytest.mark.parametrize(("params", "detail"), [
    pytest.param({"from": "now-2h"}, "give from and to together", id="from alone"),
    pytest.param({"to": "now"}, "give from and to together", id="to alone"),
    pytest.param({"from": "now-2h", "to": "now", "period": "7d"}, "give either period or from and to, not both", id="with a period"),
    pytest.param({"from": "now-1h", "to": "now-2h"}, "from must be before to", id="backwards"),
    pytest.param({"from": "now-1h", "to": "now-1h"}, "from must be before to", id="empty"),
    pytest.param({"from": "yesterday", "to": "now"}, "'yesterday' is not a time", id="not a time"),
    pytest.param({"from": "now-99999999999d", "to": "now"}, "that time is out of range", id="past the calendar"),
])
async def test_a_range_it_cant_read_is_a_422(client, slo, params, detail):
    resp = await client.get(f"/api/slos/{slo.id}/correction-windows", params=params)
    assert resp.status_code == 422
    assert detail in resp.json()["detail"]


async def test_a_period_it_doesnt_know_is_still_a_400(client, slo):
    resp = await client.get(f"/api/slos/{slo.id}/correction-windows", params={"period": "xx", "from": "now-1h", "to": "now"})
    assert resp.status_code == 400
    assert "Invalid period: xx" in resp.text


async def test_an_unknown_slo_is_a_404(client):
    resp = await client.get(f"/api/slos/{uuid.uuid4()}/correction-windows", params={"from": "now-1h", "to": "now"})
    assert resp.status_code == 404


# --- as the drill-down panel reads it -----------------------------------------------------------------


async def test_a_correction_over_a_bucket_stays_in_its_figures_and_is_listed_under_what_changed(
    client, memory_telemetry_store, clock,
):
    """The breakdown's figures are the bar's, the corrected minutes in them; the list over [from − 1 h, to)
    names the corrections touching that hour or the bucket, and no others."""
    slo = await _slo()
    at = clock.at - 3 * HOUR
    bucket = floor_to(at, QUARTER)
    await memory_telemetry_store.write_spans(get_tenant_id(), [_span(at, error=True), _span(at), _span(at)])

    async def correction(starts: timedelta, ends: timedelta) -> str:
        resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
            "start": (bucket + starts).isoformat(), "end": (bucket + ends).isoformat(), "reason": "planned failover drill",
        })
        assert resp.status_code == 201, resp.text
        return resp.json()["data"]["id"]

    over = await correction(2 * MINUTE, 12 * MINUTE)
    before = await correction(-50 * MINUTE, -40 * MINUTE)
    await correction(-3 * HOUR, -2 * HOUR)  # ended before the hour before
    await correction(QUARTER, QUARTER + 10 * MINUTE)  # starts at the bucket's end

    chart = await _chart(client, slo, "now-24h")
    i = _index(chart, bucket)
    pin = _pin(chart, i)
    data = await _drill(client, slo, pin)

    _same_figures(data["figures"], chart["buckets"][i])
    assert (data["figures"]["total"], data["figures"]["bad"]) == (3.0, 1.0)
    assert await _listed(client, slo.id, _time(pin["from"]) - HOUR, pin["to"]) == [before, over]


# --- who can read it -----------------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["viewer", "viewer's API key", "read-only demo visitor", "another tenant's viewer"])
async def test_whoever_reads_the_chart_reads_its_corrections(
    client, slo, memory_telemetry_store, as_role, isolated_test_tenant, monkeypatch, caller,
):
    """As on /series: any signed-in role, an API key, and on a read-only demo a visitor without credentials;
    a viewer of another tenant finds nothing."""
    t = _start()
    window = await _saved(slo.id, t, t + HOUR)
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

    series = await client.get(f"/api/slos/{slo.id}/series", headers=headers)
    corrections = await client.get(
        f"/api/slos/{slo.id}/correction-windows", params={"from": _iso(t), "to": _iso(t + 2 * HOUR)}, headers=headers,
    )
    if caller == "another tenant's viewer":
        assert (series.status_code, corrections.status_code) == (404, 404)
        return
    assert series.status_code == 200, series.text
    assert corrections.status_code == 200, corrections.text
    assert [w["id"] for w in corrections.json()["data"]] == [window]
