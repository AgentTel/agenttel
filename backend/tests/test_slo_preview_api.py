"""POST /api/slos/preview: what a definition would measure, with nothing saved.

    body ──▶ check_definition (422) ──▶ an unsaved SloDefinition (with_definition)
         ──▶ measure_slos ──▶ budget left, status, counts, the rows that would fire
    slo_id ──▶ the saved SLO with the edit: its correction windows count
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.api import slos as slos_api
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import CorrectionWindow, SloDefinition, SloType
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from tests.sli_traffic import OPERATION, SERVICE, write_history, write_traffic


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def _body(**fields: object) -> dict[str, object]:
    return {"service_name": SERVICE, "operation_name": OPERATION, "slo_type": "latency", "target": 300.0, **fields}


async def _service() -> None:
    await storage.save_service(Service(name=SERVICE, first_seen=_ago(days=60), last_seen=_ago(minutes=1)))


async def _traffic(store, fast: float = 9950.0, slow: float = 50.0, at: datetime | None = None) -> None:
    await write_history(store)
    at = at or _ago(minutes=10)
    await write_traffic(store, SERVICE, OPERATION, requests=fast, latency_ms=100.0, at=at)
    await write_traffic(store, SERVICE, OPERATION, requests=slow, latency_ms=900.0, at=at)


async def _preview(client, **fields: object) -> dict:
    response = await client.post("/api/slos/preview", json=_body(**fields))
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_a_preview_measures_an_unsaved_slo_and_saves_nothing(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store)
    before = await storage.list_slos()

    data = await _preview(client)

    assert (data["budget_remaining"], data["status"], data["status_reason"]) == (0.5, "healthy", "within_target")
    assert (data["bad"], data["total"], data["allowed_bad"]) == (50.0, 10_000.0, 100.0)
    assert data["sli"] == 0.995
    assert data["burn_rate"] == 0.5
    assert data["exhaustion_hours"] is None  # at burn 0.5 it never runs out
    assert data["has_data"] is True
    assert data["covered_from"] is not None  # its traffic began 5 days ago, inside the window
    assert data["firing_rows"] == []
    assert (data["objective"], data["threshold_ms"]) == (0.99, 300.0)
    assert (data["statement"], data["statement_short"]) == ("99% of requests under 300 ms", "99% under 300 ms")
    assert await storage.list_slos() == before


async def test_the_objective_moves_the_budget_before_anything_is_saved(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store)

    tighter = await _preview(client, objective=0.999)  # 0.5% slow against 0.1%: spent, at 5x

    assert (tighter["budget_remaining"], tighter["status"], tighter["status_reason"]) == (0.0, "breached", "budget_spent")
    assert tighter["burn_rate"] == 5.0
    assert tighter["statement"] == "99.9% of requests under 300 ms"


async def test_a_higher_threshold_gives_the_budget_back(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store)
    assert (await _preview(client, target=1000.0))["budget_remaining"] == 1.0


async def test_the_rows_that_would_fire(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store, fast=8000.0, slow=2000.0, at=_ago(minutes=2))

    data = await _preview(client)

    assert data["status"] == "breached"
    assert [row["threshold"] for row in data["firing_rows"]][0] == 14.4
    row = data["firing_rows"][0]
    assert row["firing"] is True and row["can_fire"] is True
    assert {"severity", "long_window_hours", "short_window_minutes", "long_burn_rate", "short_burn_rate", "covered", "enough_traffic"} <= row.keys()


async def test_no_requests_is_no_budget_never_a_full_one(client, memory_telemetry_store):
    await _service()
    data = await _preview(client)
    assert (data["has_data"], data["budget_remaining"], data["status"], data["status_reason"]) == (False, None, "no_data", "no_requests")
    assert (data["sli"], data["bad"], data["total"], data["allowed_bad"], data["burn_rate"]) == (None, None, None, None, None)


async def test_too_few_requests_read_at_risk_with_the_reason(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store, fast=148.0, slow=2.0)
    data = await _preview(client)
    assert data["budget_remaining"] == 0.0
    assert (data["status"], data["status_reason"], data["low_traffic"]) == ("at_risk", "low_traffic", True)
    assert data["allowed_bad"] == 1.5


async def test_an_availability_preview(client, memory_telemetry_store):
    await _service()
    await write_history(memory_telemetry_store)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10_000, errors=5, at=_ago(minutes=10))

    data = await _preview(client, slo_type="availability", target=0.999)

    assert (data["budget_remaining"], data["bad"], data["allowed_bad"]) == (0.5, 5.0, 10.0)
    assert (data["objective"], data["threshold_ms"], data["statement_short"]) == (0.999, None, "99.9%")


async def test_a_service_wide_availability_preview_needs_no_operation(client, memory_telemetry_store):
    await _service()
    data = await _preview(client, slo_type="availability", target=0.999, operation_name=None)
    assert data["has_data"] is False


@pytest.mark.parametrize("fields", [
    {"objective": 0.8999},
    {"objective": 0.9991},
    {"objective": 99.0},
    {"target": 0.0},
    {"window_days": 14},
    {"operation_name": ""},
    {"operation_name": None},
    {"slo_type": "availability", "target": 0.999, "objective": 0.99},
    {"slo_type": "availability", "target": 0.5},
    {"slo_type": "freshness"},
])
async def test_out_of_range_is_a_422_as_post_has_it(client, memory_telemetry_store, fields):
    response = await client.post("/api/slos/preview", json=_body(**fields))
    assert response.status_code == 422, response.text


async def _saved(window_days: int = 30, **fields: object) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        target=300.0, window_days=window_days, **fields,
    )
    await storage.save_slo(slo)
    return slo


async def test_an_edit_of_a_saved_slo_counts_its_correction_windows(client, memory_telemetry_store):
    await _service()
    at = _ago(minutes=20)
    await _traffic(memory_telemetry_store, at=at)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10_000, latency_ms=100.0, at=_ago(hours=4))
    slo = await _saved()
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=at - timedelta(minutes=5), end=at + timedelta(minutes=5), reason="load test",
    ))

    edited = await _preview(client, slo_id=slo.id)
    unsaved = await _preview(client)

    assert edited["bad"] == 0.0
    assert unsaved["bad"] == 50.0
    assert await storage.get_slo_budget(slo.id) is None  # nothing saved


async def test_what_a_preview_says_is_what_a_save_measures(client, memory_telemetry_store):
    await _service()
    await _traffic(memory_telemetry_store)
    slo = await _saved()

    preview = await _preview(client, slo_id=slo.id, target=450.0, objective=0.995, window_days=7)
    response = await client.patch(
        f"/api/slos/{slo.id}", json={"target": 450.0, "objective": 0.995, "window_days": 7, "reason": "the same edit"},
    )
    assert response.status_code == 200, response.text

    saved = await storage.get_slo_budget(slo.id)
    assert (saved.budget_remaining, saved.status, saved.sli, saved.bad, saved.total, saved.allowed_bad) == (
        preview["budget_remaining"], preview["status"], preview["sli"], preview["bad"], preview["total"], preview["allowed_bad"],
    )


async def test_a_saved_service_wide_latency_slo_needs_an_operation_to_preview(client, memory_telemetry_store):
    await _service()
    slo = SloDefinition(id=str(uuid.uuid4()), name="n", service_name=SERVICE, slo_type=SloType.LATENCY, target=300.0)
    await storage.save_slo(slo)
    response = await client.post("/api/slos/preview", json=_body(operation_name=None, slo_id=slo.id))
    assert response.status_code == 422
    assert "operation" in response.text


async def test_an_edit_left_without_a_window_keeps_the_saved_one(client, memory_telemetry_store):
    await _service()
    await write_history(memory_telemetry_store)
    # 200 slow, 20 days ago: in a 30-day window, not in a 7-day one.
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=200, latency_ms=900.0, at=_ago(days=20))
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=9800, latency_ms=100.0, at=_ago(minutes=10))
    slo = await _saved(window_days=7)

    assert (await _preview(client, slo_id=slo.id))["bad"] == 0.0
    assert (await _preview(client))["bad"] == 200.0  # new: 30 days
    assert (await _preview(client, slo_id=slo.id, window_days=30))["bad"] == 200.0


async def test_a_new_operation_says_when_warming_up_ends(client, memory_telemetry_store):
    await _service()
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=100, latency_ms=100.0, at=_ago(minutes=20))
    data = await _preview(client)
    assert data["warming_up"] is True and data["warming_up_until"] is not None


async def test_an_unknown_slo_is_a_404_and_someone_elses_details_a_422(client, memory_telemetry_store):
    await _service()
    assert (await client.post("/api/slos/preview", json=_body(slo_id="nope"))).status_code == 404
    slo = await _saved()
    for fields in ({"service_name": "other"}, {"operation_name": "GET /other"}, {"slo_type": "availability", "target": 0.999}):
        response = await client.post("/api/slos/preview", json=_body(slo_id=slo.id, **fields))
        assert response.status_code == 422, (fields, response.text)


async def test_a_store_that_cant_answer_is_a_503(client, memory_telemetry_store, monkeypatch):
    async def down(*args: object, **kwargs: object) -> dict:
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slos_api, "measure_slos", down)
    response = await client.post("/api/slos/preview", json=_body())
    assert (response.status_code, response.json()["detail"]) == (503, "The telemetry store isn't answering.")


async def test_one_that_couldnt_be_measured_is_a_503_not_a_full_budget(client, memory_telemetry_store, monkeypatch):
    async def missing(*args: object, **kwargs: object) -> dict:
        return {}

    monkeypatch.setattr(slos_api, "measure_slos", missing)
    assert (await client.post("/api/slos/preview", json=_body())).status_code == 503
