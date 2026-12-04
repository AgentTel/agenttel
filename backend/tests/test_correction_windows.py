"""Correction windows: creating one, the input checks, listing them, and removing one.

    GET /api/slos/{id}/correction-windows
        └─▶ those ending within the SLO's window, or 30 days if that's shorter, or within ``period``

    DELETE /api/slos/{id}/correction-windows/{window_id}
        └─▶ the row deleted for good and an audit row saved, in one transaction
            └─▶ the budget measured again: that time counts, and nothing is kept from the correction
                └─▶ red for two cycles of the Error Budget agent ──▶ a freeze request
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditEntry, AuditQuery
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.platform.audit_labels import action_label
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError, telemetry_store
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic
from tests.test_error_budget_use_cases import _pending_freezes
from tests.test_error_budget_use_cases import agent as budget_agent  # noqa: F401


@pytest.fixture
async def slo():
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-availability", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    return slo


def _window(start: datetime, hours: float = 1, fmt=lambda d: d.isoformat()) -> dict:
    return {"start": fmt(start), "end": fmt(start + timedelta(hours=hours)), "reason": "planned maintenance"}


async def test_a_window_with_timestamps_is_created_and_listed(client, slo):
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start))
    assert resp.status_code == 201, resp.text

    listed = (await client.get(f"/api/slos/{slo.id}/correction-windows")).json()["data"]
    assert [w["reason"] for w in listed] == ["planned maintenance"]


async def test_a_time_without_a_timezone_is_a_clear_422_not_a_500(client, slo):
    """What a datetime-local input sends: '2026-10-20T14:30'."""
    start = datetime.now(timezone.utc) - timedelta(hours=3)
    resp = await client.post(
        f"/api/slos/{slo.id}/correction-windows",
        json=_window(start, fmt=lambda d: d.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M")),
    )
    assert resp.status_code == 422
    assert "timezone" in resp.text


@pytest.mark.parametrize(("hours", "detail"), [
    (-1, "The end must be after the start."),
    (0.001, "A correction must be at least 1 minute long."),
    (24 * 8, "A correction can be at most 7 days long."),
])
async def test_bad_ranges_are_rejected(client, slo, hours, detail):
    start = datetime.now(timezone.utc) - timedelta(days=1)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start, hours=hours))
    assert resp.status_code == 422
    assert resp.json()["detail"] == detail


async def test_a_start_over_90_days_ago_is_rejected(client, slo):
    start = datetime.now(timezone.utc) - timedelta(days=91)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start, hours=2))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "A correction can't start more than 90 days ago."


async def test_overlapping_windows_are_rejected(client, slo):
    start = datetime.now(timezone.utc) - timedelta(hours=5)
    assert (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start, hours=2))).status_code == 201
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start + timedelta(hours=1)))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "This overlaps a correction already on this SLO."


# --- removing one -----------------------------------------------------------------------------------


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    if request.param == "memory":
        return request.getfixturevalue("memory_telemetry_store")
    return telemetry_store


async def _removals() -> list[AuditEntry]:
    return (await storage.query_audit_entries(AuditQuery(action_type="correction_window_removed"))).entries


async def _window_over(client, slo_id: str, at: datetime, reason: str = "planned failover drill") -> dict:
    resp = await client.post(f"/api/slos/{slo_id}/correction-windows", json={
        "start": (at - timedelta(minutes=10)).isoformat(), "end": (at + timedelta(minutes=10)).isoformat(), "reason": reason,
    })
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]


async def test_removing_a_window_puts_that_time_back_in_the_budget(client, store):
    """50 of 100,000 against 0.1%, half the budget. Removed, its 1,000 failures count: 1,050 of
    101,000 against 101 allowed, nothing left."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(store, SERVICE, OPERATION, requests=100_000, errors=50, at=_ago(days=2))
    outage = _ago(hours=5)
    await write_traffic(store, SERVICE, OPERATION, requests=1_000, errors=1_000, at=outage)
    window = await _window_over(client, slo.id, outage)
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == pytest.approx(0.5, abs=0.001)

    resp = await client.delete(f"/api/slos/{slo.id}/correction-windows/{window['id']}")

    assert resp.status_code == 200, resp.text
    assert resp.json()["error"] is None
    assert resp.json()["data"]["id"] == window["id"]
    assert resp.json()["data"]["reason"] == "planned failover drill"
    budget = await storage.get_slo_budget(slo.id)  # measured again by the API
    assert budget.budget_remaining == 0.0
    assert (budget.total, budget.bad) == (pytest.approx(101_000), pytest.approx(1_050))
    assert (await client.get(f"/api/slos/{slo.id}/correction-windows")).json()["data"] == []
    assert await storage.list_correction_windows(slo.id) == []
    assert (await measure_slos(get_tenant_id(), [slo]))[slo.id].corrections_removed == 0


async def test_the_audit_log_keeps_the_window(client, slo):
    start = _ago(hours=3)
    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(start))).json()["data"]

    assert (await client.delete(f"/api/slos/{slo.id}/correction-windows/{created['id']}")).status_code == 200

    [entry] = await _removals()
    assert entry.input_data["start"] == start.isoformat()
    assert entry.input_data["end"] == (start + timedelta(hours=1)).isoformat()
    assert entry.input_data["reason"] == "planned maintenance"
    assert entry.input_data["slo_id"] == slo.id
    assert entry.input_data["window_id"] == created["id"]
    assert entry.input_data["created_by"] == "admin"
    assert entry.actor == "admin"
    assert entry.service == slo.service_name
    assert action_label(entry.action_type) == "Removed a correction"
    rows = (await client.get("/api/audit")).json()["data"]
    assert "Removed a correction" in [item["action_label"] for item in rows]


async def test_the_audit_row_of_an_added_window_names_its_slo_and_reason(client, slo):
    """An SLO's drill-down shows it on that SLO's panel only (input_data.slo_id), and reads its reason after
    the label: "Added a correction window: planned maintenance"."""
    assert (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)))).status_code == 201

    [entry] = (await storage.query_audit_entries(AuditQuery(action_type="correction_window_created"))).entries
    assert (entry.input_data["slo_id"], entry.input_data["reason"]) == (slo.id, "planned maintenance")
    assert (entry.service, action_label(entry.action_type)) == (slo.service_name, "Added a correction window")


async def test_a_removal_is_saved_with_its_audit_row_or_not_at_all(client, slo, monkeypatch):
    """The audit row is all that's left of a hard delete: no row, no delete."""
    from agenttel_server.platform.storage.repositories.audit import AuditRepository

    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)))).json()["data"]

    async def broken(*args, **kwargs):
        raise RuntimeError("audit down")

    monkeypatch.setattr(AuditRepository, "save_audit_entry", broken)
    with pytest.raises(RuntimeError):
        await storage.delete_correction_window(slo.id, created["id"], AuditEntry(
            id=str(uuid.uuid4()), agent_id="user", action_type="correction_window_removed", description="d", status="executed",
        ))

    assert [w.id for w in await storage.list_correction_windows(slo.id)] == [created["id"]]


async def test_an_unknown_window_is_a_404(client, slo):
    resp = await client.delete(f"/api/slos/{slo.id}/correction-windows/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert (await client.delete(f"/api/slos/{uuid.uuid4()}/correction-windows/{uuid.uuid4()}")).status_code == 404
    assert await _removals() == []


async def test_another_slos_window_is_a_404_and_stays(client, slo):
    other = await save_slo(SloType.AVAILABILITY, 0.99, operation="GET /other")
    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)))).json()["data"]

    resp = await client.delete(f"/api/slos/{other.id}/correction-windows/{created['id']}")

    assert resp.status_code == 404
    assert [w.id for w in await storage.list_correction_windows(slo.id)] == [created["id"]]
    assert await _removals() == []


async def test_another_tenants_window_is_a_404_and_stays(client, slo, isolated_test_tenant):
    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)))).json()["data"]
    other_tenant = f"test_{uuid.uuid4().hex[:8]}"
    theirs = {"X-Test-Tenant": other_tenant}
    set_tenant_id(other_tenant)
    same_id = SloDefinition(
        id=str(uuid.uuid4()), name="theirs", service_name="checkout", slo_type=SloType.AVAILABILITY, target=0.99,
    )
    await storage.save_slo(same_id)

    # Their SLO and our window; our SLO from their side; the repository itself.
    assert (await client.delete(f"/api/slos/{same_id.id}/correction-windows/{created['id']}", headers=theirs)).status_code == 404
    assert (await client.delete(f"/api/slos/{slo.id}/correction-windows/{created['id']}", headers=theirs)).status_code == 404
    assert await storage.delete_correction_window(slo.id, created["id"], AuditEntry(
        id=str(uuid.uuid4()), agent_id="user", action_type="correction_window_removed", description="d", status="executed",
    )) is None
    assert await _removals() == []

    set_tenant_id(isolated_test_tenant)
    assert [w.id for w in await storage.list_correction_windows(slo.id)] == [created["id"]]
    assert await _removals() == []


async def test_removing_twice_is_one_removal(client, slo):
    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)))).json()["data"]
    path = f"/api/slos/{slo.id}/correction-windows/{created['id']}"

    first, second = await asyncio.gather(client.delete(path), client.delete(path))

    assert sorted([first.status_code, second.status_code]) == [200, 404]
    assert len(await _removals()) == 1


async def test_viewers_cant_remove_a_window_and_operators_can(client, slo, as_role):
    created = (await client.post(f"/api/slos/{slo.id}/correction-windows", json=_window(_ago(hours=3)), headers=await as_role(Role.ADMIN))).json()["data"]
    path = f"/api/slos/{slo.id}/correction-windows/{created['id']}"

    resp = await client.delete(path, headers=await as_role(Role.VIEWER))

    assert resp.status_code == 403
    assert [w.id for w in await storage.list_correction_windows(slo.id)] == [created["id"]]
    assert await _removals() == []

    assert (await client.delete(path, headers=await as_role(Role.OPERATOR))).status_code == 200
    assert await storage.list_correction_windows(slo.id) == []


async def test_a_store_that_cant_answer_doesnt_undo_the_removal(client, memory_telemetry_store, monkeypatch):
    """As a create does: it's saved, the last figure stays, says it's stale, and the next run measures it."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=50, at=_ago(days=2))
    outage = _ago(hours=5)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1_000, errors=1_000, at=outage)
    window = await _window_over(client, slo.id, outage)

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr("agenttel_server.api.slos.measure_slos", down)
    resp = await client.delete(f"/api/slos/{slo.id}/correction-windows/{window['id']}")

    assert resp.status_code == 200
    assert await storage.list_correction_windows(slo.id) == []
    assert len(await _removals()) == 1
    budget = await storage.get_slo_budget(slo.id)
    assert budget.budget_remaining == pytest.approx(0.5, abs=0.001)
    assert budget.stale_since is not None


# --- nothing is kept from it ------------------------------------------------------------------------


async def test_removal_can_turn_the_budget_red_and_raise_a_freeze_request(client, store, heuristic_slo_agent, budget_agent):  # noqa: F811
    """Real cycles of both agents. Corrected: 20 of 100,000 against 0.1%, 80% left, green, for as long
    as it stays. Removed: 1,020 of 101,000 against 101 allowed, nothing left, red. A freeze waits for
    two red cycles in a row, as it always has, so the first cycle after only counts one."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(store, SERVICE, OPERATION, requests=100_000, errors=20, at=_ago(days=2))
    outage = _ago(hours=5)
    await write_traffic(store, SERVICE, OPERATION, requests=1_000, errors=1_000, at=outage)
    window = await _window_over(client, slo.id, outage)

    await heuristic_slo_agent.run_cycle()
    for _ in range(3):
        await budget_agent.run_cycle()
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == pytest.approx(0.8, abs=0.001)
    assert budget_agent.memory.get(f"zone_{SERVICE}") is None  # never left green
    assert await _pending_freezes(SERVICE) == []

    assert (await client.delete(f"/api/slos/{slo.id}/correction-windows/{window['id']}")).status_code == 200
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == 0.0

    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()  # measures it again itself, and nothing brings the correction back
    assert (await storage.get_slo_budget(slo.id)).budget_remaining == 0.0

    await budget_agent.run_cycle()
    assert budget_agent.memory.get(f"zone_{SERVICE}") == "red"
    assert await _pending_freezes(SERVICE) == []

    await budget_agent.run_cycle()
    [request] = await _pending_freezes(SERVICE)
    assert (request.description, request.params["budget_remaining"]) == (f"Record a deployment freeze on {SERVICE}?", 0.0)


async def test_nothing_is_kept_of_a_removed_correction(client, store):
    """Burn table, budget history and the list follow; the status bar and charts showed the traffic
    all along, so they don't move; and the time can be corrected again."""
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(store, SERVICE, OPERATION, requests=100_000, errors=20, at=_ago(days=2))
    outage = _ago(minutes=20)
    await write_traffic(store, SERVICE, OPERATION, requests=1_000, errors=1_000, at=outage)
    await write_traffic(store, SERVICE, OPERATION, requests=1_000, at=_ago(minutes=2))
    window = await _window_over(client, slo.id, outage)

    async def firing() -> list[float]:
        data = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]
        return [row["long_window_hours"] for row in data["budget"]["burn_windows"] if row["firing"]]

    async def last_budget() -> float:
        return (await client.get(f"/api/slos/{slo.id}/budget-history")).json()["data"]["points"][-1]["budget_remaining"]

    async def what_it_did() -> tuple[object, object]:
        status = (await client.get(f"/api/slos/{slo.id}/status-history?period=7d")).json()["data"]
        now = datetime.now(timezone.utc)
        series = (await client.get(
            f"/api/slos/{slo.id}/series", params={"from": (now - timedelta(days=3)).isoformat(), "to": now.isoformat()},
        )).json()["data"]
        segments = [(segment["status"], segment["avg_sli"]) for segment in status["segments"]]
        return segments, [(b["total"], b["errors"]) for b in series["buckets"] if b["total"]]

    assert await firing() == []
    assert await last_budget() == pytest.approx(0.8, abs=0.01)
    shown = await what_it_did()

    assert (await client.delete(f"/api/slos/{slo.id}/correction-windows/{window['id']}")).status_code == 200

    assert 6 in await firing()
    assert await last_budget() == 0.0
    assert await what_it_did() == shown
    await _window_over(client, slo.id, outage)  # no overlap with anything now
    assert await firing() == []
    assert await last_budget() == pytest.approx(0.8, abs=0.01)


# --- which ones are listed -------------------------------------------------------------------------


async def _old_correction(slo_id: str, *, ended_days_ago: float) -> str:
    """Saved directly: POST takes none older than 90 days, and this needn't measure anything."""
    now = datetime.now(timezone.utc)
    window = CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo_id, reason="planned", created_by="ops",
        start=now - timedelta(days=ended_days_ago + 1), end=now - timedelta(days=ended_days_ago),
    )
    await storage.create_correction_window(window)
    return window.id


async def _saved_slo(window_days: int) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"checkout-{window_days}", service_name="checkout",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=window_days,
    )
    await storage.save_slo(slo)
    return slo


async def _listed(client, slo_id: str, **params) -> list[str]:
    resp = await client.get(f"/api/slos/{slo_id}/correction-windows", params=params)
    assert resp.status_code == 200, resp.text
    return [window["id"] for window in resp.json()["data"]]


async def test_with_no_period_a_correction_the_slo_still_counts_is_listed(client):
    """A 90-day SLO, a correction that ended 40 days ago: inside its budget, and a screen on the
    plain list has to be able to remove it."""
    slo = await _saved_slo(90)
    window = await _old_correction(slo.id, ended_days_ago=40)
    gone = await _old_correction(slo.id, ended_days_ago=95)

    assert await _listed(client, slo.id) == [window]
    assert await _listed(client, slo.id, period="90d") == [window]
    assert await _listed(client, slo.id, period="30d") == []  # a period asked for is what's read
    assert gone not in await _listed(client, slo.id)
    assert (await client.delete(f"/api/slos/{slo.id}/correction-windows/{window}")).status_code == 200


async def test_what_the_plain_list_now_shows_does_count_on_a_long_slo(client, memory_telemetry_store):
    """Why it has to show it. 200,000 requests in 90 days allow 200 bad at 99.9%. 50 failed 40 days ago:
    75% left. A correction over them: 100,000 requests, none bad."""
    await seed_operation()
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="checkout-90", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=90,
    )
    await storage.save_slo(slo)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, errors=50, at=_ago(days=40, hours=12))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100_000, at=_ago(minutes=2))
    assert (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget.budget_remaining == pytest.approx(0.75, abs=1e-6)

    window = await _old_correction(slo.id, ended_days_ago=40)

    assert (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget.budget_remaining == pytest.approx(1.0, abs=1e-6)
    assert await _listed(client, slo.id) == [window]


@pytest.mark.parametrize("window_days", [7, 28, 30])
async def test_a_shorter_slos_plain_list_doesnt_lose_what_it_showed(client, window_days):
    """The SLO page's note reads the plain list, for a chart range longer than a 7-day SLO's window."""
    slo = await _saved_slo(window_days)
    shown = await _old_correction(slo.id, ended_days_ago=25)
    older = await _old_correction(slo.id, ended_days_ago=35)

    assert await _listed(client, slo.id) == [shown]
    assert older in await _listed(client, slo.id, period="90d")


@pytest.mark.parametrize("window_days", [0, 1000])
async def test_a_saved_row_with_a_window_that_cant_be_read_lists_30_days(client, window_days):
    slo = await _saved_slo(window_days)
    shown = await _old_correction(slo.id, ended_days_ago=25)
    await _old_correction(slo.id, ended_days_ago=35)

    assert await _listed(client, slo.id) == [shown]


async def test_a_period_it_doesnt_know_is_refused_as_status_history_refuses_it(client, slo):
    resp = await client.get(f"/api/slos/{slo.id}/correction-windows", params={"period": "xx"})
    assert resp.status_code == 400
    assert "Invalid period: xx" in resp.text
    assert (await client.get(f"/api/slos/{slo.id}/status-history", params={"period": "xx"})).status_code == 400
