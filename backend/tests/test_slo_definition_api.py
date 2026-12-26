"""An SLO's definition from the API, the agents' actions and the database.

    POST, PATCH, accept, agent actions ──▶ check_definition ──▶ 422, or a refusal
    slos.latency_objective ──▶ SloDefinition ──▶ objective, threshold_ms, statement, bad_noun

What an objective does to a budget is in test_slo_preview_api.py and test_slo_latency_paths.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from agenttel_server.agents.slo.actions import adjust_slo_target, create_slo
from agenttel_server.agents.slo.tools import (
    AdjustSloInput,
    CreateSloInput,
    _tool_adjust_slo_target,
    _tool_create_slo,
)
from agenttel_server.data.storage import storage
from agenttel_server.models.capabilities import ToolCallContext, ToolFailedError
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.benchmarks import SLO_RULES
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from tests.sli_traffic import OPERATION, SERVICE

AVAILABILITY_FIELDS = {
    "objective": 0.999, "threshold_ms": None, "statement": "99.9% availability", "statement_short": "99.9%", "bad_noun": "failed requests",
}
LATENCY_FIELDS = {
    "objective": 0.99, "threshold_ms": 300.0, "statement": "99% of requests under 300 ms", "statement_short": "99% under 300 ms", "bad_noun": "slow requests",
}
each_kind = pytest.mark.parametrize(("slo_type", "target", "fields"), [
    ("availability", 0.999, AVAILABILITY_FIELDS),
    ("latency", 300.0, LATENCY_FIELDS),
])


def _ctx() -> ToolCallContext:
    return ToolCallContext(tenant_id="ignored", caller_agent_id="slo-agent")


def _body(**fields: object) -> dict[str, object]:
    return {"name": "n", "service_name": SERVICE, "operation_name": OPERATION, **fields}


def _slo(slo_type: SloType = SloType.LATENCY, target: float = 300.0, **fields: object) -> SloDefinition:
    return SloDefinition(id=str(uuid.uuid4()), name="n", service_name=SERVICE, slo_type=slo_type, target=target, **fields)


async def _proposal(slo_type: str, target: float, operation_name: str = OPERATION) -> SloProposal:
    proposal = SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=SERVICE, operation_name=operation_name,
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


async def test_post_and_patch_take_an_objective(client, memory_telemetry_store):
    created = await client.post("/api/slos", json=_body(slo_type="latency", target=300.0, objective=0.95))
    assert created.status_code == 200, created.text
    row = created.json()["data"]
    assert (row["objective"], row["statement"]) == (0.95, "95% of requests under 300 ms")
    # A field that isn't one of the request's is ignored, as it always was.
    other = await client.post("/api/slos", json=_body(slo_type="latency", target=300.0, latency_objective=0.95))
    assert other.json()["data"]["objective"] == 0.99

    slo_id = row["id"]
    patch = {"target": 300.0, "reason": "try an objective", "objective": 0.999}
    patched = await client.patch(f"/api/slos/{slo_id}", json=patch)
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["previous_objective"] == 0.95
    assert patched.json()["data"]["slo"]["statement"] == "99.9% of requests under 300 ms"
    assert (await storage.get_slo(slo_id)).latency_objective == 0.999

    # Left out, it stays.
    await client.patch(f"/api/slos/{slo_id}", json={"target": 250.0, "reason": "a tighter threshold"})
    saved = await storage.get_slo(slo_id)
    assert (saved.target, saved.latency_objective) == (250.0, 0.999)


# --- The ranges -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("slo_type", "target"), [
    ("availability", 0.8999), ("availability", 0.5), ("availability", 0.999999), ("availability", 1.0),
    ("latency", 0.0005),
])
async def test_every_route_refuses_the_same_targets(client, memory_telemetry_store, slo_type, target):
    assert (await client.post("/api/slos", json=_body(slo_type=slo_type, target=target))).status_code == 422

    good = 0.999 if slo_type == "availability" else 300.0
    created = (await client.post("/api/slos", json=_body(slo_type=slo_type, target=good))).json()["data"]
    patched = await client.patch(f"/api/slos/{created['id']}", json={"target": target, "reason": "out of range"})
    assert patched.status_code == 422
    assert isinstance(patched.json()["detail"], str) and patched.json()["detail"]
    assert (await storage.get_slo(created["id"])).target == good

    proposal = await _proposal(slo_type, good)
    url = f"/api/slos/proposals/{proposal.id}"
    assert (await client.patch(url, json={"proposed_target": target})).status_code == 422
    assert (await client.post(f"{url}/accept", json={"target": target})).status_code == 422


async def test_an_agents_proposal_out_of_range_cant_be_accepted(client, memory_telemetry_store):
    proposal = await _proposal("availability", 0.85)
    resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept")
    assert resp.status_code == 422
    assert await storage.list_slos() == []


@pytest.mark.parametrize("operation", ["", "   "])
async def test_a_latency_proposal_with_no_operation_cant_be_accepted(client, memory_telemetry_store, operation):
    proposal = await _proposal("latency", 300.0, operation_name=operation)

    assert (await client.post(f"/api/slos/proposals/{proposal.id}/accept")).status_code == 422
    assert await storage.list_slos() == []

    resp = await client.post("/api/slos/proposals/accept-all")
    assert resp.json()["data"]["skipped_invalid"] == 1
    assert await storage.list_slos() == []


@pytest.mark.parametrize("window_days", [14, 365])
async def test_the_windows_are_the_rules(client, memory_telemetry_store, window_days):
    resp = await client.post("/api/slos", json=_body(slo_type="availability", target=0.999, window_days=window_days))
    assert resp.status_code == 422
    assert resp.json()["detail"] == "window_days must be one of: 7, 28, 30, 90"


async def test_a_saved_row_outside_the_range_stays_readable_and_can_be_repaired(client, memory_telemetry_store):
    slo = _slo(SloType.AVAILABILITY, 0.85, operation_name=OPERATION)
    await storage.save_slo(slo)

    assert (await client.get("/api/slos")).json()["data"][0]["statement"] == "85% availability"
    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.95, "reason": "back in range"})
    assert resp.status_code == 200, resp.text
    assert (await storage.get_slo(slo.id)).target == 0.95


# --- Service-wide latency ---------------------------------------------------------------------------


@pytest.mark.parametrize("operation", [{}, {"operation_name": None}, {"operation_name": ""}, {"operation_name": "   "}])
async def test_a_new_service_wide_latency_slo_is_a_422(client, memory_telemetry_store, operation):
    body = {"name": "n", "service_name": SERVICE, "slo_type": "latency", "target": 300.0, **operation}

    resp = await client.post("/api/slos", json=body)

    assert resp.status_code == 422
    assert "operation" in resp.json()["detail"]
    assert await storage.list_slos() == []


async def test_a_new_service_wide_availability_slo_is_still_taken(client, memory_telemetry_store):
    resp = await client.post("/api/slos", json={
        "name": "n", "service_name": SERVICE, "slo_type": "availability", "target": 0.999,
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["operation_name"] is None


async def test_a_saved_service_wide_latency_slo_needs_an_operation_to_be_edited(client, memory_telemetry_store):
    slo = _slo()
    await storage.save_slo(slo)

    resp = await client.patch(f"/api/slos/{slo.id}", json={"target": 450.0, "reason": "more room"})

    assert resp.status_code == 422
    assert resp.json()["detail"] == "This SLO covers a whole service, so it can't be measured. Remove it, and create one on an operation."
    assert (await storage.get_slo(slo.id)).target == slo.target
    # And it says so wherever it's listed.
    assert (await client.get("/api/slos")).json()["data"][0]["unmeasurable_reason"] == "needs_operation"


# --- The SLO agent's actions ------------------------------------------------------------------------


async def test_the_action_creates_a_latency_slo_on_its_operation():
    with in_the_gate("slo-agent"):
        out = await create_slo({"slo_type": "latency", "target": 300.0, "operation_name": OPERATION}, _ctx(), SERVICE)
    assert out["success"], out
    slo = await storage.get_slo(out["slo_id"])
    assert (slo.operation_name, slo.objective) == (OPERATION, 0.99)


@pytest.mark.parametrize("params", [
    {"slo_type": "latency", "target": 300.0},
    {"slo_type": "latency", "target": 300.0, "operation_name": ""},
    {"slo_type": "latency", "target": 0.0, "operation_name": OPERATION},
    {"slo_type": "availability", "target": 0.5},
    {"slo_type": "availability", "target": 99.9},
])
async def test_the_action_refuses_what_post_refuses(params):
    with in_the_gate("slo-agent"):
        out = await create_slo(params, _ctx(), SERVICE)

    assert out["success"] is False
    assert out["message"] != "Couldn't create the SLO"  # it says what's wrong
    assert await storage.list_slos() == []


@pytest.mark.parametrize(("slo_type", "target", "bad"), [
    (SloType.AVAILABILITY, 0.999, 0.5),
    (SloType.AVAILABILITY, 0.999, 99.9),
    (SloType.LATENCY, 300.0, 0.0),
    (SloType.LATENCY, 300.0, float("nan")),
])
async def test_the_action_refuses_a_target_out_of_range(slo_type, target, bad):
    slo = _slo(slo_type, target, operation_name=OPERATION)
    await storage.save_slo(slo)

    with in_the_gate("slo-agent"):
        out = await adjust_slo_target({"slo_id": slo.id, "new_target": bad}, _ctx(), SERVICE)

    assert out["success"] is False
    assert (await storage.get_slo(slo.id)).target == target


async def test_the_action_refuses_a_saved_service_wide_latency_slo():
    slo = _slo()
    await storage.save_slo(slo)
    with in_the_gate("slo-agent"):
        result = await adjust_slo_target({"slo_id": slo.id, "new_target": 450.0}, _ctx(), SERVICE)
    assert result["success"] is False and "operation" in result["message"]


@pytest.fixture
def asked(monkeypatch):
    """What the tool asked approval for: the gate is not run."""
    calls: list[dict] = []

    async def execute_or_propose(**kwargs):
        calls.append(kwargs)
        return {"executed": False, "action_id": "a"}

    monkeypatch.setattr("agenttel_server.platform.actions.execute_or_propose", execute_or_propose)
    return calls


@pytest.mark.parametrize(("fields", "says"), [
    ({"slo_type": "latency", "target": 300.0}, "operation"),
    ({"slo_type": "latency", "target": 300.0, "operation": "   "}, "operation"),
    ({"slo_type": "latency", "target": 0.0, "operation": OPERATION}, "milliseconds"),
    ({"slo_type": "availability", "target": 0.5}, "0.9"),
    ({"slo_type": "throughput", "target": 0.99}, "throughput"),
])
async def test_the_tool_refuses_before_asking_anyone_to_approve(asked, fields, says):
    with pytest.raises(ToolFailedError, match=says):  # its sentence reaches the caller
        await _tool_create_slo(CreateSloInput(service=SERVICE, **fields), _ctx())

    assert asked == []


@pytest.mark.parametrize(("slo", "new_target", "says"), [
    (_slo(SloType.AVAILABILITY, 0.999), 99.9, "0.9"),
    (_slo(SloType.LATENCY, 300.0, operation_name=OPERATION), 0.0, "milliseconds"),
    (_slo(SloType.LATENCY, 300.0), 450.0, "covers a whole service"),
])
async def test_the_adjust_tool_refuses_before_asking_anyone_to_approve(asked, slo, new_target, says):
    await storage.save_slo(slo)

    with pytest.raises(ToolFailedError, match=says):
        await _tool_adjust_slo_target(AdjustSloInput(service=SERVICE, slo_id=slo.id, new_target=new_target), _ctx())

    assert asked == []


async def test_the_adjust_tool_asks_for_a_target_in_range(asked):
    slo = _slo(SloType.AVAILABILITY, 0.999)
    await storage.save_slo(slo)

    await _tool_adjust_slo_target(AdjustSloInput(service=SERVICE, slo_id=slo.id, new_target=0.995), _ctx())

    assert asked[0]["params"]["new_target"] == 0.995


async def test_the_adjust_tool_leaves_an_unknown_slo_to_the_action(asked):
    await _tool_adjust_slo_target(AdjustSloInput(service=SERVICE, slo_id="nope", new_target=0.995), _ctx())

    assert len(asked) == 1


async def test_the_tool_passes_the_operation_on(asked):
    await _tool_create_slo(CreateSloInput(service=SERVICE, slo_type="latency", target=300.0, operation=OPERATION), _ctx())

    assert asked[0]["params"]["operation_name"] == OPERATION
    assert OPERATION in asked[0]["description"]


async def test_the_tool_still_asks_for_a_service_wide_availability_slo(asked):
    await _tool_create_slo(CreateSloInput(service=SERVICE, slo_type="availability", target=0.999), _ctx())

    assert asked[0]["params"]["operation_name"] is None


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
