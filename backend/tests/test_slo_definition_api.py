"""An SLO's definition from the API and the database.

    slos.latency_objective ──▶ SloDefinition ──▶ objective, threshold_ms, statement, bad_noun

Nothing here takes an objective from a caller yet: nothing would measure it.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.benchmarks import SLO_RULES
from agenttel_server.platform.context import get_tenant_id
from tests.sli_traffic import OPERATION, SERVICE

AVAILABILITY_FIELDS = {
    "objective": 0.999, "threshold_ms": None, "statement": "99.9% availability", "bad_noun": "failed requests",
}
LATENCY_FIELDS = {
    "objective": 0.99, "threshold_ms": 300.0, "statement": "99% of requests under 300 ms", "bad_noun": "slow requests",
}
each_kind = pytest.mark.parametrize(("slo_type", "target", "fields"), [
    ("availability", 0.999, AVAILABILITY_FIELDS),
    ("latency", 300.0, LATENCY_FIELDS),
])


def _body(**fields: object) -> dict[str, object]:
    return {"name": "n", "service_name": SERVICE, "operation_name": OPERATION, **fields}


def _slo(slo_type: SloType = SloType.LATENCY, target: float = 300.0, **fields: object) -> SloDefinition:
    return SloDefinition(id=str(uuid.uuid4()), name="n", service_name=SERVICE, slo_type=slo_type, target=target, **fields)


async def _proposal(slo_type: str, target: float) -> SloProposal:
    proposal = SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType(slo_type), proposed_target=target, reasoning="r", observed_baseline=0.5, headroom_pct=10.0,
    )
    await storage.save_slo_proposal(proposal)
    return proposal


def _has(row: dict, fields: dict) -> bool:
    return {key: row.get(key, "missing") for key in fields} == fields


# --- The fields each response carries ---------------------------------------------------------------


@each_kind
async def test_post_list_and_detail_serve_the_definition(client, memory_telemetry_store, slo_type, target, fields):
    created = await client.post("/api/slos", json=_body(slo_type=slo_type, target=target))
    assert created.status_code == 200, created.text
    assert _has(created.json()["data"], fields)

    listed = (await client.get("/api/slos")).json()["data"]
    assert _has(listed[0], fields)

    detail = (await client.get(f"/api/slos/{created.json()['data']['id']}/budget")).json()["data"]["slo"]
    assert _has(detail, fields)


@each_kind
async def test_patch_serves_the_definition_after_the_edit(client, memory_telemetry_store, slo_type, target, fields):
    created = (await client.post("/api/slos", json=_body(slo_type=slo_type, target=target))).json()["data"]
    new_target = 0.995 if slo_type == "availability" else 450.0
    resp = await client.patch(f"/api/slos/{created['id']}", json={"target": new_target, "reason": "more room"})

    assert resp.status_code == 200, resp.text
    edited = resp.json()["data"]["slo"]
    assert edited["statement"] == ("99.5% availability" if slo_type == "availability" else "99% of requests under 450 ms")
    assert edited["bad_noun"] == fields["bad_noun"]


@each_kind
async def test_proposals_serve_the_definition(client, memory_telemetry_store, all_agents, slo_type, target, fields):
    proposal = await _proposal(slo_type, target)

    listed = (await client.get("/api/slos/proposals")).json()["data"]
    assert _has(listed[0], fields)

    in_insights = (await client.get("/api/agents/slo-agent/insights")).json()["data"]["proposals"]
    assert _has(in_insights[0], fields)

    snoozed = (await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={})).json()["data"]
    assert _has(snoozed, fields)

    restored = await client.post(f"/api/slos/proposals/{proposal.id}/restore")
    assert restored.status_code == 200, restored.text
    accepted = await client.post(f"/api/slos/proposals/{proposal.id}/accept")
    assert accepted.status_code == 200, accepted.text
    assert _has(accepted.json()["data"], fields)


async def test_the_list_serves_a_saved_objective(client, memory_telemetry_store):
    await storage.save_slo(_slo(operation_name=OPERATION, latency_objective=0.95))

    row = (await client.get("/api/slos")).json()["data"][0]

    assert (row["objective"], row["statement"]) == (0.95, "95% of requests under 300 ms")
    assert "latency_objective" not in row  # the API's word for it is objective


@pytest.mark.parametrize("slo_type", [SloType.AVAILABILITY, SloType.LATENCY])
async def test_a_saved_target_that_isnt_a_number_reads_as_null_and_says_so(client, memory_telemetry_store, slo_type):
    slo = _slo(slo_type, float("nan"), operation_name=OPERATION)
    await storage.save_slo(slo)

    for row in ((await client.get("/api/slos")).json()["data"][0],
                (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["slo"]):
        assert row["target"] is None and row["threshold_ms"] is None
        assert row["statement"] == "Unreadable target"
        assert row["objective"] == (None if slo_type == SloType.AVAILABILITY else 0.99)


async def test_benchmarks_serve_the_rules(client):
    assert (await client.get("/api/benchmarks")).json()["data"]["slo_rules"] == SLO_RULES


# --- An objective isn't taken yet -------------------------------------------------------------------


async def test_post_and_patch_take_no_objective(client, memory_telemetry_store):
    created = await client.post("/api/slos", json=_body(slo_type="latency", target=300.0, objective=0.95, latency_objective=0.95))
    assert created.status_code == 200
    assert created.json()["data"]["objective"] == 0.99

    slo_id = created.json()["data"]["id"]
    patch = {"target": 300.0, "reason": "try an objective", "objective": 0.95, "latency_objective": 0.95}
    assert (await client.patch(f"/api/slos/{slo_id}", json=patch)).status_code == 200
    assert (await storage.get_slo(slo_id)).latency_objective == 0.99


# --- The column, on real Postgres -------------------------------------------------------------------


async def test_the_objective_survives_every_save():
    slo_id = (slo := _slo(latency_objective=0.95, operation_name=OPERATION)).id
    await storage.save_slo(slo)
    assert (await storage.get_slo(slo_id)).latency_objective == 0.95

    # ON CONFLICT: what a PATCH does.
    slo = await storage.get_slo(slo_id)
    slo.target = 450.0
    await storage.save_slo(slo)
    saved = await storage.get_slo(slo_id)
    assert (saved.target, saved.latency_objective, saved.objective) == (450.0, 0.95, 0.95)

    slo.latency_objective = 0.999
    await storage.save_slo(slo)
    assert (await storage.get_slo(slo_id)).latency_objective == 0.999

    # A partial update keeps it, or sets it.
    updated = await storage.update_slo(slo_id, {"target": 500.0})
    assert (updated.target, updated.latency_objective) == (500.0, 0.999)
    updated = await storage.update_slo(slo_id, {"latency_objective": 0.9})
    assert (updated.target, updated.latency_objective) == (500.0, 0.9)

    assert [s.latency_objective for s in await storage.list_slos()] == [0.9]


async def test_a_row_from_before_the_column_reads_99_percent():
    now = datetime.now(timezone.utc)
    slo_id = str(uuid.uuid4())
    await storage.db.execute(
        """INSERT INTO slos (id, tenant_id, name, service_name, slo_type, target, created_at, updated_at, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (slo_id, get_tenant_id(), "n", SERVICE, "latency", 725.0, now, now, "manual"),
    )
    await storage.db.commit()

    slo = await storage.get_slo(slo_id)

    assert slo.latency_objective == 0.99
    assert slo.statement == "99% of requests under 725 ms"


async def test_the_list_query_returns_the_definition_next_to_the_budget():
    slo = _slo(latency_objective=0.95, operation_name=OPERATION)
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5))

    row = (await storage.list_slos_with_budgets())[0]

    assert row["budget_remaining"] == 0.5
    assert (row["objective"], row["threshold_ms"], row["statement"], row["bad_noun"]) == (
        0.95, 300.0, "95% of requests under 300 ms", "slow requests",
    )
