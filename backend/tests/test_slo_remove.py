"""Remove SLO keeps its history: a removed SLO stops being measured and leaves every list.

    DELETE /api/slos/{id} ──▶ one transaction: removed_at + removed_by on the row,
                              what's waiting on it expires ("SLO removed"), the audit entry
                          ──▶ firing alerts close in the SLO agent's memory
    every read of SLOs ─────▶ repositories/slos.py leaves it out
    the SLO agent ──────────▶ doesn't propose the same service, operation and type again
    a freeze on the service ▶ stays until a person lifts it
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.memory import memory_for
from agenttel_server.agents.slo import SloAgent
from agenttel_server.agents.slo.actions import adjust_slo_target, create_slo
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.capabilities import ToolCallContext, ToolFailedError
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import (
    SLO_REMOVED_REASON,
    CorrectionWindow,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
)
from agenttel_server.platform import report as report_module
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.report import REMOVAL_READS_AT_ONCE, _slo_order
from agenttel_server.platform.telemetry_store.series import floor_to
from tests.sli_traffic import write_history, write_traffic

BACKEND = Path(__file__).resolve().parent.parent
METRICS = {
    "error_rate": 0.002,
    "baseline_error_rate": 0.002,
    "latency_p99_ms": 180.0,
    "baseline_latency_p99_ms": 180.0,
    "throughput_rpm": 500.0,
    "latency_p50_ms": 45.0,
}


def _name() -> str:
    return f"svc-{uuid.uuid4().hex[:8]}"


async def _slo(
    service: str, operation: str | None = "POST /pay", slo_type: SloType = SloType.AVAILABILITY, *,
    target: float = 0.999, budget: float | None = 0.5, name: str | None = None,
    created_at: datetime | None = None,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=name or f"{service}-{slo_type.value}-{uuid.uuid4().hex[:6]}",
        service_name=service, operation_name=operation, slo_type=slo_type, target=target,
        created_at=created_at or datetime.now(timezone.utc),
    )
    await storage.save_slo(slo)
    if budget is not None:
        await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=budget, burn_rate=1.0))
    return slo


async def _service_with_traffic(*operations: str) -> str:
    service = _name()
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=service, tier="standard", first_seen=now, last_seen=now))
    for operation in operations:
        await storage.save_operation(Operation(name=operation, service_name=service, last_seen=now, span_kind="SERVER"))
        await storage.record_metrics(service, operation, METRICS)
    return service


def _proposal(service: str, operation: str = "POST /pay", status: str = "pending") -> SloProposal:
    return SloProposal(
        id=str(uuid.uuid4()), agent_id="slo-agent", service_name=service, operation_name=operation,
        slo_type=SloType.AVAILABILITY, proposed_target=0.99, reasoning="steady", observed_baseline=0.995,
        headroom_pct=0.5, status=status,
    )


def _approval(action_type: str, params: dict) -> ApprovalRequest:
    return ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_id=str(uuid.uuid4()), action_type=action_type,
        description=f"{action_type} waiting", reasoning="because", params=params,
    )


async def _remove(client, slo: SloDefinition):
    resp = await client.delete(f"/api/slos/{slo.id}")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _proposed(service: str, *, llm: object | None = None) -> set[tuple[str, str]]:
    """What the SLO agent's reason() proposes for ``service``, by the LLM or (none) the heuristics."""
    agent = SloAgent()
    provider = {"return_value": llm} if llm is not None else {"side_effect": RuntimeError("no LLM")}
    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", **provider):
        analysis = await agent.reason(await agent.observe())
    return {(p["operation"], p["type"]) for p in analysis["proposals"] if p["service"] == service}


# --- the route ------------------------------------------------------------------------------


async def test_removing_answers_with_the_envelope_who_and_when(client):
    slo = await _slo(_name())
    resp = await client.delete(f"/api/slos/{slo.id}")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["error"] is None
    assert set(body["data"]) == {"id", "removed_at", "removed_by"}
    assert body["data"]["id"] == slo.id
    saved = await storage.get_removed_slo(slo.id)
    assert datetime.fromisoformat(body["data"]["removed_at"]) == saved.removed_at
    assert body["data"]["removed_by"] == saved.removed_by


async def test_unknown_and_already_removed_are_404(client):
    slo = await _slo(_name())
    await _remove(client, slo)

    again = await client.delete(f"/api/slos/{slo.id}")
    assert again.status_code == 404
    assert again.json()["detail"] == f"SLO {slo.id} not found"
    assert (await client.delete("/api/slos/nope")).json()["detail"] == "SLO nope not found"


async def test_another_tenant_cant_remove_it_nor_see_it_was_removed(client, isolated_test_tenant):
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    theirs = await _slo(_name())
    set_tenant_id(isolated_test_tenant)

    assert (await client.delete(f"/api/slos/{theirs.id}")).status_code == 404

    set_tenant_id(other)
    assert await storage.get_slo(theirs.id) is not None
    assert await storage.get_removed_slo(theirs.id) is None
    await storage.remove_slo(theirs.id, "them", _audit(theirs))
    set_tenant_id(isolated_test_tenant)
    assert await storage.get_removed_slo(theirs.id) is None
    assert await storage.list_removed_slos() == []
    assert (await client.get(f"/api/slos/{theirs.id}/budget")).json() == {"detail": f"SLO {theirs.id} not found"}


def _audit(slo: SloDefinition):
    from agenttel_server.core.audit import audit_logger

    return audit_logger.entry(agent_id="user", action_type="slo_removed", description=f"Removed SLO {slo.name}")


@pytest.mark.parametrize(("role", "status"), [(Role.VIEWER, 403), (Role.OPERATOR, 200), (Role.ADMIN, 200)])
async def test_it_takes_the_role_editing_takes(client, as_role, role, status):
    slo = await _slo(_name())
    resp = await client.delete(f"/api/slos/{slo.id}", headers=await as_role(role))
    assert resp.status_code == status, resp.text
    assert ((await storage.get_slo(slo.id)) is None) == (status == 200)


async def test_the_row_and_its_history_stay(client):
    slo = await _slo(_name())
    now = datetime.now(timezone.utc)
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo.id, start=now - timedelta(hours=2), end=now - timedelta(hours=1),
        reason="maintenance", created_by="ops",
    ))
    await _remove(client, slo)

    row = await storage.get_removed_slo(slo.id)
    assert (row.name, row.target) == (slo.name, slo.target)
    async with storage.db.execute("SELECT budget_remaining FROM slo_budgets WHERE slo_id = ?", (slo.id,)) as cur:
        assert (await cur.fetchone())["budget_remaining"] == 0.5
    assert [w.reason for w in await storage.list_correction_windows(slo.id)] == ["maintenance"]


async def test_the_audit_entry_is_written_in_the_persons_name(client, as_role):
    slo = await _slo(_name())
    resp = await client.delete(f"/api/slos/{slo.id}", headers=await as_role(Role.OPERATOR))
    who = resp.json()["data"]["removed_by"]

    rows = (await client.get(
        "/api/audit", params={"action": "slo_removed", "service": slo.service_name}, headers=await as_role(Role.ADMIN),
    )).json()["data"]
    assert len(rows) == 1
    assert rows[0]["description"] == f"Removed SLO {slo.name}"
    assert rows[0]["actor"] == who
    assert rows[0]["input_data"]["slo_id"] == slo.id
    assert rows[0]["output_data"]["closed_reason"] == SLO_REMOVED_REASON


# --- it leaves every read ------------------------------------------------------------------


async def test_the_repository_leaves_it_out(client):
    service = await _service_with_traffic("POST /pay")
    gone = await _slo(service, name="gone-slo")
    live = await _slo(service, "GET /cart", name="live-slo")
    await storage.save_operation(Operation(name="GET /cart", service_name=service, span_kind="SERVER"))
    await _remove(client, gone)

    assert await storage.get_slo(gone.id) is None
    assert await storage.get_slo_budget(gone.id) is None
    assert [s.id for s in await storage.list_slos(service_name=service)] == [live.id]
    assert await storage.count_slos(service_name=service) == 1
    assert sum(await _burn_counts(service)) == 1
    assert [r["id"] for r in await storage.list_slos_with_budgets(service_name=service)] == [live.id]
    assert set(await storage.get_all_slo_budgets()) == {live.id}
    coverage = {r["operation_name"]: r for r in await storage.get_slo_coverage_map() if r["service_name"] == service}
    assert coverage["POST /pay"]["avail_slo_id"] is None
    assert coverage["GET /cart"]["avail_slo_id"] == live.id


async def _burn_counts(service: str) -> list[int]:
    summary = await storage.count_slos_by_burn_status(service_name=service)
    return [count for status, count in summary.items() if status != "burning"]


async def test_no_write_reaches_a_removed_slo(client):
    slo = await _slo(_name())
    await _remove(client, slo)

    assert await storage.update_slo(slo.id, {"target": 0.9}) is None
    await storage.save_slo(slo.model_copy(update={"target": 0.5}))
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.1, burn_rate=9.0))
    await storage.mark_slo_budgets_stale([slo.id], datetime.now(timezone.utc))

    assert (await storage.get_removed_slo(slo.id)).target == slo.target
    async with storage.db.execute("SELECT budget_remaining, status FROM slo_budgets WHERE slo_id = ?", (slo.id,)) as cur:
        row = await cur.fetchone()
    assert row["budget_remaining"] == 0.5 and row["status"] != "stale"


@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", "/api/slos/{id}/series", None),
    ("GET", "/api/slos/{id}/budget-history", None),
    ("GET", "/api/slos/{id}/status-history", None),
    ("GET", "/api/slos/{id}/correction-windows", None),
    ("PATCH", "/api/slos/{id}", {"target": 0.99, "reason": "too late for this"}),
])
async def test_its_routes_answer_404(client, method, path, body):
    slo = await _slo(_name())
    await _remove(client, slo)
    resp = await client.request(method, path.format(id=slo.id), json=body)
    assert resp.status_code == 404, resp.text


async def test_a_composite_cant_use_it(client):
    service = _name()
    slo = await _slo(service)
    await _remove(client, slo)
    live = await _slo(service, "GET /cart")
    resp = await client.post("/api/slos/composite", json={
        "name": "both", "service_name": service, "window_days": 30,
        "child_slis": [{"slo_id": slo.id, "weight": 0.5}, {"slo_id": live.id, "weight": 0.5}],
    })
    assert resp.status_code == 422 and "not found" in resp.text


async def test_correction_windows_cant_be_added_to_it(client):
    slo = await _slo(_name())
    await _remove(client, slo)
    now = datetime.now(timezone.utc)
    resp = await client.post(f"/api/slos/{slo.id}/correction-windows", json={
        "start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat(), "reason": "too late",
    })
    assert resp.status_code == 404


@pytest.mark.parametrize("path", [
    "/api/slos",
    "/api/services",
    "/api/services/{service}",
    "/api/topology",
    "/api/agents/slo-agent/insights",
    "/api/agents/error-budget-agent/insights",
])
async def test_no_screen_shows_it(client, all_agents, path):
    service = await _service_with_traffic("POST /pay")
    mark = f"gone{uuid.uuid4().hex[:10]}"
    gone = await _slo(service, name=mark, budget=0.02)
    live = await _slo(service, "GET /cart", name=f"live{uuid.uuid4().hex[:10]}", budget=0.9)
    await _remove(client, gone)

    resp = await client.get(path.format(service=service))
    assert resp.status_code == 200, resp.text
    assert mark not in resp.text and gone.id not in resp.text
    if path == "/api/slos":
        assert [r["id"] for r in resp.json()["data"]] == [live.id]
        assert resp.json()["meta"]["total"] == 1
        assert resp.headers["X-Total-Count"] == "1"


async def test_home_keeps_the_event_and_leaves_the_slo_out_of_its_counts(client, all_agents):
    service = await _service_with_traffic("POST /pay")
    gone = await _slo(service, budget=0.02)
    await _remove(client, gone)

    feed = (await client.get("/api/feed")).json()["data"]
    assert gone.id not in json.dumps(feed.get("slo_summary", feed.get("slos", "")))
    assert await storage.count_slos() == 0


async def test_the_slo_agent_stops_measuring_it(client):
    service = await _service_with_traffic("POST /pay")
    gone = await _slo(service)
    live = await _slo(service, "GET /cart")
    await _remove(client, gone)

    seen: list[str] = []

    async def measure(tenant, slos, now=None):
        seen.extend(slo.id for slo in slos)
        return {}

    with patch("agenttel_server.agents.slo.agent.measure_slos", measure):
        observed = await SloAgent().observe()
    assert seen == [live.id]
    assert gone.id not in json.dumps(observed["budgets"])


async def test_the_error_budget_agent_stops_counting_it(client):
    service = _name()
    gone = await _slo(service, budget=0.02)
    live = await _slo(service, "GET /cart", budget=0.9)
    await _remove(client, gone)

    observed = await _budget_agent().observe()
    assert [b["slo_id"] for b in observed["budgets"]] == [live.id]
    summary = next(s for s in observed["service_summaries"] if s["service"] == service)
    assert summary["slo_count"] == 1 and summary["min_budget_remaining"] == 0.9


async def test_agents_asked_about_it_say_not_found(client):
    from agenttel_server.agents.coordinator import AgentMessage

    slo = await _slo(_name())
    await _remove(client, slo)
    for agent in (SloAgent(), _budget_agent()):
        message = AgentMessage(from_agent="another-agent", to_agent=agent.id, query="budget_status", params={"slo_id": slo.id})
        assert (await agent.handle_message(message))["status"] == "not_found"


def test_nothing_reads_the_slos_table_past_the_repository():
    """So a new reader goes through the repository, whose reads leave removed SLOs out."""
    reads = re.compile(r"\b(?:FROM|JOIN)\s+slos\b")
    allowed = {
        "agenttel_server/platform/storage/repositories/slos.py",
        "agenttel_server/platform/storage/repositories/approvals.py",
        # The slo filter reads a service-wide SLO's operations' SLOs, removed ones too: an alert raised for one stays
        # what the agent did then.
        "agenttel_server/platform/storage/repositories/audit.py",
    }
    found = set()
    for path in (BACKEND / "agenttel_server").rglob("*.py"):
        if reads.search(path.read_text()):
            found.add(path.relative_to(BACKEND).as_posix())
    # demo/seed.py only clears budgets of SLOs that don't exist.
    assert found - allowed == {"agenttel_server/demo/seed.py"}


# --- it isn't proposed again ------------------------------------------------------------------


async def test_the_heuristics_dont_propose_it_again(client, caplog):
    service = await _service_with_traffic("POST /pay")
    slo = await _slo(service)
    assert await _proposed(service) == {("POST /pay", "latency")}  # availability is covered while it's there
    await _remove(client, slo)

    with caplog.at_level(logging.INFO, logger="agenttel_server.agents.slo.agent"):
        proposed = await _proposed(service)

    assert ("POST /pay", "availability") not in proposed
    assert ("POST /pay", "latency") in proposed  # the type nobody removed
    assert any(
        f"Not proposing the availability SLO for POST /pay on {service}: a person removed it" in r.getMessage()
        for r in caplog.records
    )


async def test_the_llm_doesnt_get_it_proposed_again(client, caplog):
    service = await _service_with_traffic("POST /pay")
    slo = await _slo(service)
    await _remove(client, slo)
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(
        content=json.dumps({"proposals": [
            {"service": service, "operation": "POST /pay", "type": "availability", "target": 0.99, "reasoning": "again"},
            {"service": service, "operation": "POST /pay", "target": 0.98, "reasoning": "no type: availability"},
            {"service": service, "operation": "POST /pay", "type": "latency", "target": 300, "reasoning": "not removed"},
        ]}),
        model="test", usage={"input_tokens": 1, "output_tokens": 1},
    ))

    with caplog.at_level(logging.INFO, logger="agenttel_server.agents.slo.agent"):
        proposed = await _proposed(service, llm=llm)

    llm.analyze.assert_called()
    assert proposed == {("POST /pay", "latency")}
    assert any("Leaving out an LLM's proposal" in r.getMessage() for r in caplog.records)  # it wasn't asked about it


async def test_a_renamed_route_is_a_new_operation(client):
    service = await _service_with_traffic("POST /pay", "POST /v2/pay")
    await _remove(client, await _slo(service))

    proposed = await _proposed(service)

    assert ("POST /v2/pay", "availability") in proposed
    assert ("POST /pay", "availability") not in proposed


async def test_a_removal_in_one_tenant_doesnt_stop_proposals_in_another(client, isolated_test_tenant):
    service = await _service_with_traffic("POST /pay")
    await _remove(client, await _slo(service))

    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=service, tier="standard", first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name="POST /pay", service_name=service, last_seen=now, span_kind="SERVER"))
    await storage.record_metrics(service, "POST /pay", METRICS)
    assert ("POST /pay", "availability") in await _proposed(service)
    set_tenant_id(isolated_test_tenant)


async def test_a_proposal_decided_just_before_stops_with_a_sentence(client):
    service = await _service_with_traffic("POST /pay")
    await _remove(client, await _slo(service))
    agent = SloAgent()

    with in_the_gate(agent.id):  # as an approved request's run is
        done = await agent.execute(AgentAction(
            id=str(uuid.uuid4()), agent_id=agent.id, action_type="propose_slo", description="Propose it",
            params={
                "service": service, "operation": "POST /pay", "slo_type": "availability", "target": 0.99,
                "baseline": 0.995, "headroom_pct": 0.5,
            },
            tenant_id=get_tenant_id(),
        ))

    assert done.status == "failed"
    assert done.result == (
        f"The availability SLO for POST /pay on {service} was removed, so the SLO agent doesn't propose it again"
    )
    assert await storage.list_slo_proposals("pending") == []


# --- add it back ----------------------------------------------------------------------------


async def test_it_can_be_added_by_hand_again_and_again(client):
    service = _name()
    body = {"name": "pay", "service_name": service, "operation_name": "POST /pay", "slo_type": "availability", "target": 0.999}
    ids = []
    for _ in range(3):
        created = await client.post("/api/slos", json=body)
        assert created.status_code in (200, 201), created.text
        ids.append(created.json()["data"]["id"])
        assert [s.id for s in await storage.list_slos(service_name=service)] == [ids[-1]]
        await _remove(client, await storage.get_slo(ids[-1]))

    assert len(set(ids)) == 3
    assert {s.id for s in await storage.list_removed_slos()} == set(ids)
    assert (await client.post("/api/slos", json=body)).status_code in (200, 201)
    assert await storage.count_slos(service_name=service) == 1


async def test_no_unique_rule_on_slos_can_refuse_an_add_back():
    """POST has no duplicate check and the table no unique rule but its primary key. A unique rule
    added on (service, operation, type) must be partial, WHERE removed_at IS NULL."""
    async with storage.db.execute(
        "SELECT indexname FROM pg_indexes WHERE tablename = 'slos' AND indexdef LIKE '%UNIQUE%'",
    ) as cur:
        assert [r["indexname"] for r in await cur.fetchall()] == ["slos_pkey"]


async def test_a_pending_proposal_on_the_same_operation_goes(client):
    service = _name()
    slo = await _slo(service)
    same, snoozed = _proposal(service), _proposal(service, status="snoozed")
    other_operation, other_type = _proposal(service, "GET /cart"), _proposal(service)
    other_type.slo_type, other_type.proposed_target = SloType.LATENCY, 300.0
    decided = _proposal(service, status="rejected")
    for proposal in (same, snoozed, other_operation, other_type, decided):
        await storage.save_slo_proposal(proposal)

    who = (await _remove(client, slo))["removed_by"]

    for proposal in (same, snoozed):
        closed = await storage.get_slo_proposal(proposal.id)
        assert closed.status == "expired" and closed.closed_reason == SLO_REMOVED_REASON
        assert closed.decided_by == who and closed.decided_at is not None and closed.snoozed_until is None
    assert (await storage.get_slo_proposal(other_operation.id)).status == "pending"
    assert (await storage.get_slo_proposal(other_type.id)).status == "pending"
    assert (await storage.get_slo_proposal(decided.id)).status == "rejected"

    listed = (await client.get("/api/slos/proposals", params={"status": "expired"})).json()["data"]
    assert {p["id"] for p in listed} == {same.id, snoozed.id}
    assert {p["closed_reason"] for p in listed} == {SLO_REMOVED_REASON}
    assert (await client.post(f"/api/slos/proposals/{same.id}/accept", json={})).status_code == 400  # not pending


# --- what was waiting on it ------------------------------------------------------------------


@pytest.mark.parametrize("action_type", [
    "recommend_target_adjustment", "adjust_slo_target", "slo_risk_warning", "incident_budget_impact",
])
async def test_a_pending_approval_on_it_expires_and_cant_be_approved(client, action_type):
    slo = await _slo(_name())
    request = _approval(action_type, {"slo_id": slo.id, "new_target": 0.9})
    await storage.save_approval(request)
    who = (await _remove(client, slo))["removed_by"]

    closed = await storage.get_approval(request.id)
    assert closed.status == ApprovalStatus.EXPIRED
    assert closed.closed_reason == SLO_REMOVED_REASON
    assert closed.resolved_by == who and closed.resolved_at is not None
    assert (await client.get("/api/approvals")).json()["data"] == []
    listed = (await client.get("/api/approvals", params={"status": "expired"})).json()["data"]
    assert [(a["id"], a["closed_reason"]) for a in listed] == [(request.id, SLO_REMOVED_REASON)]

    late = await client.post(f"/api/approvals/{request.id}", json={"approved": True, "decided_by": "ops"})
    assert late.status_code == 409 and late.json()["detail"] == "Already expired"


async def test_the_audit_entry_lists_what_closed(client):
    service = _name()
    slo = await _slo(service)
    request, proposal = _approval("recommend_target_adjustment", {"slo_id": slo.id}), _proposal(service)
    await storage.save_approval(request)
    await storage.save_slo_proposal(proposal)
    memory = await memory_for("slo-agent")
    await memory.set("active_alerts", [{"slo_id": slo.id, "severity": "page", "fired_at": "2026-11-01T00:00:00+00:00"}])
    await _remove(client, slo)

    rows = (await client.get("/api/audit", params={"action": "slo_removed", "service": service})).json()["data"]
    output = rows[0]["output_data"]
    assert output["expired_approvals"] == [request.id]
    assert output["expired_proposals"] == [proposal.id]
    assert output["closed_alerts"] == [{"severity": "page", "fired_at": "2026-11-01T00:00:00+00:00"}]


async def test_other_waiting_things_stay_pending(client):
    service = _name()
    slo, other = await _slo(service), await _slo(service, "GET /cart")
    requests = [
        _approval("recommend_target_adjustment", {"slo_id": other.id}),
        _approval("propose_slo", {"service": service, "operation": "GET /cart", "slo_type": "availability"}),
        _approval("burn_rate_alert", {"slo_id": slo.id, "slos": [{"slo_id": slo.id}, {"slo_id": other.id}]}),
        _approval("lift_deployment_freeze", {"service": service}),
    ]
    for request in requests:
        await storage.save_approval(request)
    await _remove(client, slo)
    for request in requests:
        assert (await storage.get_approval(request.id)).status == ApprovalStatus.PENDING, request.action_type


async def test_a_pending_proposal_or_creation_of_the_same_thing_expires(client):
    service = _name()
    slo = await _slo(service)
    service_wide = await _slo(service, None, budget=None)
    requests = [
        _approval("propose_slo", {"service": service, "operation": "POST /pay", "slo_type": "availability"}),
        _approval("burn_rate_alert", {"slo_id": slo.id, "slos": [{"slo_id": slo.id}]}),
    ]
    made = _approval("create_slo", {"service": service, "slo_type": "availability", "target": 0.99})
    for request in [*requests, made]:
        await storage.save_approval(request)

    await _remove(client, slo)
    for request in requests:
        assert (await storage.get_approval(request.id)).status == ApprovalStatus.EXPIRED, request.action_type
    assert (await storage.get_approval(made.id)).status == ApprovalStatus.PENDING

    await _remove(client, service_wide)
    assert (await storage.get_approval(made.id)).status == ApprovalStatus.EXPIRED


async def test_another_tenants_waiting_things_stay(client, isolated_test_tenant):
    service = _name()
    slo = await _slo(service)
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    theirs = _approval("enforce_deployment_freeze", {"service": service})
    await storage.save_approval(theirs)
    their_proposal = _proposal(service)
    await storage.save_slo_proposal(their_proposal)
    set_tenant_id(isolated_test_tenant)

    await _remove(client, slo)

    set_tenant_id(other)
    assert (await storage.get_approval(theirs.id)).status == ApprovalStatus.PENDING
    assert (await storage.get_slo_proposal(their_proposal.id)).status == "pending"
    set_tenant_id(isolated_test_tenant)


async def test_an_action_on_it_refuses_with_a_sentence(client, isolated_test_tenant):
    slo = await _slo(_name(), name="checkout availability")
    await _remove(client, slo)
    context = ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="slo-agent")

    with in_the_gate("slo-agent"):  # as an approved request's run is
        answer = await adjust_slo_target({"slo_id": slo.id, "new_target": 0.9}, context, slo.service_name)
    assert answer == {"success": False, "message": "SLO checkout availability was removed, so its target can't change"}

    agent = SloAgent()
    with in_the_gate(agent.id):  # as an approved request's run is
        done = await agent.execute(AgentAction(
            id=str(uuid.uuid4()), agent_id=agent.id, action_type="recommend_target_adjustment",
            description="Tighten it", params={"slo_id": slo.id, "old_target": 0.999, "new_target": 0.9995},
                                      tenant_id=get_tenant_id(),
        ))
    assert done.status == "failed"
    assert done.result == "SLO checkout availability was removed, so this wasn't done"


async def test_a_create_approved_as_the_slo_was_removed_stops_with_a_sentence(client, isolated_test_tenant):
    service = _name()
    await _remove(client, await _slo(service, None))

    with in_the_gate("slo-agent"):  # as an approved request's run is
        refused = await create_slo(
            {"slo_type": "availability", "target": 0.99},
            ToolCallContext(tenant_id=isolated_test_tenant, caller_agent_id="slo-agent"), service,
        )

    assert refused["success"] is False and "was removed" in refused["message"]
    assert await storage.count_slos(service_name=service) == 0


async def _approve(client, approval_id: str) -> dict:
    resp = await client.post(f"/api/approvals/{approval_id}", json={"approved": True, "decided_by": "ignored"})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def test_adding_back_through_a_tool_refuses_up_front_and_points_to_the_page(client, all_agents, isolated_test_tenant):
    """Nobody is asked to approve what can't run. The same route works for what wasn't removed,
    and POST /api/slos adds it back."""
    from agenttel_server.agents.slo.tools import CreateSloInput, _tool_create_slo

    service, other = _name(), _name()
    await _remove(client, await _slo(service, "POST /pay"))
    context = ToolCallContext(tenant_id=isolated_test_tenant, person="sam")

    with pytest.raises(ToolFailedError) as refused:
        await _tool_create_slo(
            CreateSloInput(service=service, operation="POST /pay", slo_type="availability", target=0.99), context,
        )
    assert str(refused.value) == f"This SLO on {service} was removed. To add it back, use the SLOs page."
    assert (await client.get("/api/approvals")).json()["data"] == []

    # Through the approval, for what wasn't removed: asked, approved, made.
    asked = await _tool_create_slo(
        CreateSloInput(service=other, operation="POST /pay", slo_type="availability", target=0.99), context,
    )
    assert asked.executed is False
    waiting = (await client.get("/api/approvals")).json()["data"]
    assert [w["action_type"] for w in waiting] == ["create_slo"]
    assert (await _approve(client, waiting[0]["id"]))["execution_status"] == "executed"
    assert await storage.count_slos(service_name=other) == 1

    # A different operation on the same service isn't what was removed.
    fine = await _tool_create_slo(
        CreateSloInput(service=service, operation="GET /cart", slo_type="availability", target=0.99), context,
    )
    assert fine.executed is False

    added = await client.post("/api/slos", json={
        "name": "pay", "service_name": service, "operation_name": "POST /pay", "slo_type": "availability", "target": 0.999,
    })
    assert added.status_code in (200, 201), added.text
    assert [s.operation_name for s in await storage.list_slos(service_name=service)] == ["POST /pay"]


async def test_a_stale_proposal_save_doesnt_undo_the_expiry(client):
    service = _name()
    slo = await _slo(service)
    proposal = _proposal(service)
    await storage.save_slo_proposal(proposal)
    read_before = await storage.get_slo_proposal(proposal.id)
    await _remove(client, slo)

    read_before.status = "snoozed"
    await storage.save_slo_proposal(read_before)

    saved = await storage.get_slo_proposal(proposal.id)
    assert (saved.status, saved.closed_reason) == ("expired", SLO_REMOVED_REASON)
    assert await storage.list_slo_proposals("snoozed") == []


async def test_a_freeze_a_person_asked_for_survives_a_removal(client):
    service = _name()
    slo = await _slo(service, budget=0.95)
    theirs = _approval("enforce_deployment_freeze", {"service": service, "reason": "Release hold for the audit"})
    theirs.agent_id = "error-budget-agent"
    loops = _approval("enforce_deployment_freeze", {"service": service, "zone": "red", "budget_remaining": 0.02})
    loops.agent_id = "error-budget-agent"
    for request in (theirs, loops):
        await storage.save_approval(request)

    await _remove(client, slo)

    assert (await storage.get_approval(theirs.id)).status == ApprovalStatus.PENDING
    assert (await storage.get_approval(loops.id)).status == ApprovalStatus.EXPIRED
    rows = (await client.get("/api/audit", params={"action": "slo_removed", "service": service})).json()["data"]
    assert rows[0]["output_data"]["expired_approvals"] == [loops.id]


async def _approved_then_removed(client, agent, service: str, low: SloDefinition, params: dict) -> tuple:
    """A freeze request resolved as approved, the SLO removed, then its action run: the order two
    people acting at once can give."""
    request = await approval_workflow.create_request(
        agent_id=agent.id, action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description=f"Freeze {service}", reasoning="Budget gone", risk_level="high", params=params,
    )
    approved = await storage.resolve_pending_approval(request.id, ApprovalStatus.APPROVED, "sam", datetime.now(timezone.utc))
    await _remove(client, low)
    with in_the_gate(agent.id):  # as an approved request's run is
        return await agent.execute(AgentAction(
            id=approved.action_id, agent_id=agent.id, action_type=approved.action_type,
            description=approved.description, params=approved.params, status="approved",
                                                                      tenant_id=get_tenant_id(),
        ))


async def test_a_freeze_approved_just_before_a_removal_refuses_with_a_sentence(client):
    service = _name()
    low = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.95)

    done = await _approved_then_removed(
        client, _budget_agent(), service, low, {"service": service, "zone": "red", "budget_remaining": 0.02},
    )

    assert done.status == "failed"
    assert done.result == (
        f"An SLO on {service} was removed after this was asked, so the budget it rests on no longer stands: "
        "no freeze was recorded"
    )
    assert await storage.get_active_deploy_freeze(service) is None


async def test_a_freeze_with_a_persons_reason_still_runs_after_a_removal(client):
    service = _name()
    low = await _slo(service, budget=0.02)

    done = await _approved_then_removed(client, _budget_agent(), service, low, {"service": service, "reason": "Audit hold"})

    assert done.status == "executed"
    assert await storage.get_active_deploy_freeze(service) is not None


async def test_a_freeze_asked_after_a_removal_runs(client):
    service = _name()
    await _remove(client, await _slo(service, budget=0.02))
    await _slo(service, "GET /cart", budget=0.02)
    agent = _budget_agent()
    request = await approval_workflow.create_request(
        agent_id=agent.id, action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description=f"Freeze {service}", reasoning="Budget gone", risk_level="high",
        params={"service": service, "zone": "red", "budget_remaining": 0.02},
    )

    with in_the_gate(agent.id):  # as an approved request's run is
        done = await agent.execute(AgentAction(
            id=request.action_id, agent_id=agent.id, action_type=request.action_type,
            description=request.description, params=request.params, status="approved",
                                                                    tenant_id=get_tenant_id(),
        ))

    assert done.status == "executed"


def test_the_migrations_have_one_head():
    """Two branches that each add the next migration don't conflict in git: nothing else says so."""
    config = Config(str(BACKEND / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND / "alembic"))
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1


async def test_an_alert_about_several_goes_on_without_the_removed_one(client):
    from agenttel_server.agents.slo.handlers import refuse_if_slo_removed

    service = _name()
    gone, live = await _slo(service), await _slo(service, "GET /cart")
    await _remove(client, gone)
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_type="burn_rate_alert", description="Burning",
        params={"slo_id": gone.id, "slos": [{"slo_id": gone.id}, {"slo_id": live.id}]},
        tenant_id=get_tenant_id(),
    )
    assert await refuse_if_slo_removed("slo-agent", action) is None
    assert action.params == {"slo_id": live.id, "slos": [{"slo_id": live.id}]}


async def test_firing_alerts_on_it_close_at_once_and_others_stay(client):
    service = _name()
    gone, live = await _slo(service), await _slo(service, "GET /cart")
    memory = await memory_for("slo-agent")
    await memory.set("active_alerts", [{"slo_id": gone.id, "severity": "page"}, {"slo_id": live.id, "severity": "page"}])
    await memory.set("recommendations", [{"slo_id": gone.id}, {"slo_id": live.id}])

    await _remove(client, gone)

    memory = await memory_for("slo-agent")  # no agent is registered here: what the route saved
    assert [a["slo_id"] for a in memory.get("active_alerts")] == [live.id]
    assert [r["slo_id"] for r in memory.get("recommendations")] == [live.id]


async def test_the_agents_next_run_closes_an_alert_it_remembered_too_late(client):
    service = await _service_with_traffic("POST /pay")
    gone = await _slo(service)
    await _remove(client, gone)
    agent = SloAgent()
    await agent.memory.ensure_loaded()
    await agent.memory.set("active_alerts", [{"slo_id": gone.id, "severity": "page"}])

    await agent.observe()

    assert agent.memory.get("active_alerts") == []


# --- a freeze stays until a person lifts it --------------------------------------------------


def _budget_agent() -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


async def _loop(agent: ErrorBudgetAgent) -> tuple[dict, list[AgentAction]]:
    """One pass of the loop's analysis and decisions, on the heuristics."""
    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
        analysis = await agent.reason(await agent.observe())
        return analysis, await agent.decide(analysis)


def _lifts(actions: list[AgentAction]) -> list[AgentAction]:
    return [a for a in actions if a.action_type == "lift_deployment_freeze"]


async def test_the_loop_lifts_a_freeze_on_a_recovered_budget_when_nothing_was_removed():
    """What the next test holds back: without a removal, the agent lifts on the same numbers."""
    service = _name()
    await _slo(service, budget=0.9)
    await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")

    analysis, actions = await _loop(_budget_agent())

    assert next(a for a in analysis["service_assessments"] if a["service"] == service)["can_lift_freeze"] is True
    assert [a.params["service"] for a in _lifts(actions)] == [service]


async def test_removing_the_slo_that_held_the_budget_low_doesnt_lift_the_freeze(client):
    """Its healthy SLOs would satisfy min_remaining on the next pass: the budget reads recovered."""
    service = _name()
    low = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.95)
    await _slo(service, "GET /items", budget=0.9)
    freeze, _ = await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")
    await _remove(client, low)

    agent = _budget_agent()
    analysis, actions = await _loop(agent)

    assessment = next(a for a in analysis["service_assessments"] if a["service"] == service)
    assert assessment["min_budget_remaining"] == 0.9
    assert assessment["can_lift_freeze"] is False
    assert _lifts(actions) == []
    for _ in range(2):
        with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
            await agent.run_cycle()
    assert (await storage.get_active_deploy_freeze(service)).id == freeze.id


async def test_an_llm_saying_it_can_lift_doesnt_lift_it_either(client):
    service = _name()
    low = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.95)
    await _slo(_name(), budget=0.02)  # a service in trouble is what brings the LLM in
    await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")
    await _remove(client, low)
    llm = AsyncMock()
    llm.analyze = AsyncMock(return_value=LLMResponse(
        content=json.dumps({"service_assessments": [{"service": service, "zone": "green", "can_lift_freeze": True}]}),
        model="test", usage={"input_tokens": 1, "output_tokens": 1},
    ))
    agent = _budget_agent()

    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=llm):
        analysis = await agent.reason(await agent.observe())
        llm.analyze.assert_called()
        assert next(a for a in analysis["service_assessments"] if a["service"] == service)["can_lift_freeze"] is False
        assert _lifts(await agent.decide(analysis)) == []


async def test_a_run_already_on_its_way_when_the_slo_is_removed_doesnt_lift_it(client):
    service = _name()
    low = await _slo(service, budget=0.9)
    await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")
    agent = _budget_agent()
    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", side_effect=RuntimeError("no LLM")):
        analysis = await agent.reason(await agent.observe())
    assert next(a for a in analysis["service_assessments"] if a["service"] == service)["can_lift_freeze"] is True

    await _remove(client, low)

    assert _lifts(await agent.decide(analysis)) == []
    assert await storage.get_active_deploy_freeze(service) is not None


async def test_a_service_with_no_slos_left_keeps_its_freeze_and_a_person_can_lift_it(client, all_agents):
    service = _name()
    only = await _slo(service, budget=0.02)
    await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")
    await _remove(client, only)

    agent = _budget_agent()
    assert await agent.observe() == {}  # this tenant has no SLOs left: nothing to analyse
    assert (await agent.reason({})) == {} and await agent.decide({}) == []
    await _slo(_name(), budget=0.9)  # with another service's SLOs the loop runs, and leaves this one
    _, actions = await _loop(agent)
    assert _lifts(actions) == []
    assert await storage.get_active_deploy_freeze(service) is not None

    # The insights still report it, and that it won't lift by itself.
    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]
    assert service not in [b["service"] for b in insights["service_budgets"]]
    assert len(insights["service_budgets"]) == 1
    assert [(f["service"], f["lifts_by_itself"], f["has_budget"]) for f in insights["active_freezes"]] == [
        (service, False, False),
    ]
    assert insights["summary"]["frozen_services"] == 1
    status = (await client.get("/api/agents/error-budget-agent/freeze-status")).json()["data"]
    assert [(f["service"], f["lifts_by_itself"]) for f in status["active_freezes"]] == [(service, False)]


@pytest.mark.parametrize("route", [
    "/api/error-budget/services/{service}/unfreeze",
    "/api/agents/error-budget-agent/services/{service}/unfreeze",
])
async def test_the_by_hand_lifts_work_with_no_slos_left(client, route):
    service = _name()
    only = await _slo(service, budget=0.02)
    await storage.start_deploy_freeze(service, reason="budget gone", started_by="error-budget-agent")
    await _remove(client, only)

    resp = await client.post(route.format(service=service), json={})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["was_frozen"] is True
    assert await storage.get_active_deploy_freeze(service) is None


async def test_a_held_freeze_with_other_slos_says_so_on_its_row(client, all_agents):
    service, plain = _name(), _name()
    low = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.95)
    await _slo(plain, budget=0.02)
    await storage.start_deploy_freeze(service, reason="r", started_by="error-budget-agent")
    await storage.start_deploy_freeze(plain, reason="r", started_by="error-budget-agent")
    await _remove(client, low)

    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]
    rows = {b["service"]: b for b in insights["service_budgets"]}
    assert (rows[service]["is_frozen"], rows[service]["freeze_lifts_by_itself"]) == (True, False)
    assert (rows[plain]["is_frozen"], rows[plain]["freeze_lifts_by_itself"]) == (True, True)
    freezes = {f["service"]: f for f in insights["active_freezes"]}
    assert (freezes[service]["lifts_by_itself"], freezes[service]["has_budget"]) == (False, True)
    assert (freezes[plain]["lifts_by_itself"], freezes[plain]["has_budget"]) == (True, True)


async def test_a_freeze_started_after_the_removal_isnt_held(client):
    service = _name()
    low = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.95)
    await _remove(client, low)
    await storage.start_deploy_freeze(service, reason="later", started_by="error-budget-agent")

    _, actions = await _loop(_budget_agent())

    assert [a.params["service"] for a in _lifts(actions)] == [service]


async def test_a_removal_on_another_service_holds_nothing_here(client):
    service, elsewhere = _name(), _name()
    await _slo(service, budget=0.9)
    await storage.start_deploy_freeze(service, reason="r", started_by="error-budget-agent")
    await _remove(client, await _slo(elsewhere))

    _, actions = await _loop(_budget_agent())

    assert [a.params["service"] for a in _lifts(actions)] == [service]


async def test_removing_an_slo_closes_a_freeze_request_and_the_agent_asks_again_if_still_low(client):
    service = _name()
    removed = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.03)
    request = _approval("enforce_deployment_freeze", {"service": service, "zone": "red", "budget_remaining": 0.02})
    request.agent_id = "error-budget-agent"
    await storage.save_approval(request)
    agent = _budget_agent()
    assert await agent._freeze_already_requested(service) is True

    await _remove(client, removed)

    closed = await storage.get_approval(request.id)
    assert (closed.status, closed.closed_reason) == (ApprovalStatus.EXPIRED, SLO_REMOVED_REASON)
    assert await agent._freeze_already_requested(service) is False
    asked = []
    for _ in range(3):  # freeze_sustained_cycles checks in a row
        _, actions = await _loop(agent)
        asked += [a for a in actions if a.action_type == "enforce_deployment_freeze"]
    assert [a.params["service"] for a in asked] == [service]


async def test_it_doesnt_ask_again_when_the_rest_are_healthy(client):
    service = _name()
    removed = await _slo(service, budget=0.02)
    await _slo(service, "GET /cart", budget=0.9)
    request = _approval("enforce_deployment_freeze", {"service": service, "zone": "red", "budget_remaining": 0.02})
    request.agent_id = "error-budget-agent"
    await storage.save_approval(request)
    await _remove(client, removed)

    agent = _budget_agent()
    asked = []
    for _ in range(3):
        _, actions = await _loop(agent)
        asked += [a for a in actions if a.action_type == "enforce_deployment_freeze"]
    assert asked == []


async def test_the_slo_list_and_budget_say_the_service_is_frozen(client):
    frozen, free = _name(), _name()
    frozen_slo, free_slo = await _slo(frozen), await _slo(free)
    await _slo(frozen, "GET /cart")  # two SLOs on one frozen service: still one row each
    await storage.start_deploy_freeze(frozen, reason="r", started_by="ops")

    rows = (await client.get("/api/slos")).json()["data"]
    assert len(rows) == 3
    assert {r["id"]: r["service_frozen"] for r in rows}[frozen_slo.id] is True
    assert {r["id"]: r["service_frozen"] for r in rows}[free_slo.id] is False
    assert (await client.get(f"/api/slos/{frozen_slo.id}/budget")).json()["data"]["service_frozen"] is True
    assert (await client.get(f"/api/slos/{free_slo.id}/budget")).json()["data"]["service_frozen"] is False

    await storage.lift_deploy_freeze(frozen, lifted_by="ops")
    assert all(r["service_frozen"] is False for r in (await client.get("/api/slos")).json()["data"])


# --- old links, and past events ---------------------------------------------------------------


@pytest.mark.parametrize(("slo_type", "target", "statement"), [
    (SloType.AVAILABILITY, 0.999, "99.9% availability"),
    (SloType.LATENCY, 300.0, "99% of requests under 300 ms"),
])
async def test_an_old_link_says_it_was_removed(client, slo_type, target, statement):
    slo = await _slo(_name(), slo_type=slo_type, target=target, name="checkout")
    removed = await _remove(client, slo)

    resp = await client.get(f"/api/slos/{slo.id}/budget")

    assert resp.status_code == 404
    assert resp.json() == {
        "detail": "SLO checkout was removed",
        "removed_at": resp.json()["removed_at"],
        "removed_by": removed["removed_by"],
        "name": "checkout",
        "statement": statement,
    }
    assert datetime.fromisoformat(resp.json()["removed_at"]) == datetime.fromisoformat(removed["removed_at"])


async def test_an_unknown_link_stays_plain(client):
    resp = await client.get("/api/slos/nope/budget")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "SLO nope not found"}


async def test_past_events_print_the_name_they_had(client):
    """Past events are read from the audit log, whose rows hold the name from their time."""
    service = await _service_with_traffic("POST /pay")
    slo = await _slo(service, name="checkout before")
    edited = await client.patch(f"/api/slos/{slo.id}", json={"target": 0.99, "reason": "launch week"})
    assert edited.status_code == 200, edited.text
    await storage.update_slo(slo.id, {"name": "checkout after"})
    await _remove(client, await storage.get_slo(slo.id))

    rows = (await client.get("/api/audit", params={"service": service})).json()["data"]
    described = {row["action_type"]: row["description"] for row in rows}
    assert described["slo_target_edited"].startswith("SLO checkout before changed from 99.9% availability to 99% availability")
    assert described["slo_removed"] == "Removed SLO checkout after"
    assert all(slo.id not in row["description"] for row in rows)


async def test_the_reports_proposal_counts_still_add_up(client):
    service = _name()
    slo = await _slo(service)
    await storage.save_slo_proposal(_proposal(service))
    await _remove(client, slo)

    cohort = (await client.get("/api/report")).json()["data"]["summary"]["proposals"]
    assert cohort["made"] == 1 and cohort["dismissed"] == 1 and cohort["waiting"] == 0


# --- a past Report keeps an SLO that existed in its range -------------------------------------


HOUR = timedelta(hours=1)


async def _removed_at(slo: SloDefinition, at: datetime) -> None:
    """Remove it as of ``at``: a removal's time comes from the database clock."""
    await storage.remove_slo(slo.id, "ops", _audit(slo))
    await storage.db.execute("UPDATE slos SET removed_at = ? WHERE id = ?", (at, slo.id))
    await storage.db.commit()


async def _old_service(to: datetime, store) -> tuple[str, datetime]:
    """A service with a month of history behind it, and when it began. Its POST /pay served days ago, so
    an SLO on it is past warming up, which counts from its first request."""
    service, long_ago = _name(), to - timedelta(days=30)
    await storage.save_service(Service(name=service, tier="standard", first_seen=long_ago, last_seen=to))
    await storage.save_operation(Operation(name="POST /pay", service_name=service, last_seen=to, span_kind="SERVER"))
    await write_history(store, service, "POST /pay")
    return service, long_ago


async def _report_rows(client, start: datetime, end: datetime) -> dict:
    resp = await client.get("/api/report", params={"from": start.isoformat(), "to": end.isoformat()})
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _traffic_around_a_removal(store, *, slo_type: SloType = SloType.AVAILABILITY, target: float = 0.99):
    """Clean traffic before the removal and all failures, slow, after it: the route still gets
    requests once its SLO is gone. ``to`` is an hour boundary, the removal 3 hours before it."""
    to = floor_to(datetime.now(timezone.utc), HOUR)
    service, long_ago = await _old_service(to, store)
    slo = await _slo(service, slo_type=slo_type, target=target, budget=0.5, created_at=long_ago)
    removed = to - 3 * HOUR
    await write_traffic(store, service, "POST /pay", requests=1000, errors=1, latency_ms=100.0, at=removed - 2 * HOUR)
    await write_traffic(store, service, "POST /pay", requests=500, errors=500, latency_ms=5000.0, at=removed + HOUR)
    await _removed_at(slo, removed)
    return slo, to, removed


async def test_a_range_before_the_removal_shows_it_with_nothing_about_now(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)

    data = await _report_rows(client, removed - 6 * HOUR, removed - HOUR)

    row = next(r for r in data["slos"] if r["slo_id"] == slo.id)
    assert datetime.fromisoformat(row["removed_at"]) == removed
    assert (row["requests"], row["errors"], row["result"]) == (1000, 1, "met")
    for now_field in (
        "budget_left_now", "status_now", "status_since", "status_reason", "burn_rate_now", "p99_ms_now",
        "warming_up_until", "quiet_since",
    ):
        assert row[now_field] is None, now_field
    assert data["summary"]["slos"] == 1


async def test_a_range_across_the_removal_stops_counting_there(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)

    data = await _report_rows(client, to - timedelta(hours=12), to)

    row = next(r for r in data["slos"] if r["slo_id"] == slo.id)
    assert datetime.fromisoformat(row["removed_at"]) == removed
    # The 500 failures after the removal aren't counted, nor the day's status they'd turn.
    assert (row["requests"], row["errors"], row["result"]) == (1000, 1, "met")
    assert {day["status"] for day in row["days"]} <= {"healthy", "no_data"}


async def test_a_latency_slo_stops_counting_there_too(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(
        memory_telemetry_store, slo_type=SloType.LATENCY, target=300.0,
    )

    row = next(r for r in (await _report_rows(client, to - timedelta(hours=12), to))["slos"] if r["slo_id"] == slo.id)

    assert (row["requests"], row["result"]) == (1000, "met")
    assert row["p99_ms"] <= 300.0
    assert (row["bad"], row["sli"]) == (0, 1.0)


async def test_a_range_after_the_removal_doesnt_show_it(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)

    assert slo.id not in {r["slo_id"] for r in (await _report_rows(client, removed + HOUR, to))["slos"]}
    # At the removal itself it's gone: removed_at has to be after the range's start.
    assert slo.id not in {r["slo_id"] for r in (await _report_rows(client, removed, to))["slos"]}


async def test_a_live_slo_is_counted_to_the_end_beside_a_removed_one(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)
    live = await _slo(slo.service_name, "GET /cart", budget=0.5, created_at=to - timedelta(days=30))
    await write_traffic(memory_telemetry_store, slo.service_name, "GET /cart", requests=200, at=removed + HOUR)

    rows = {r["slo_id"]: r for r in (await _report_rows(client, to - timedelta(hours=12), to))["slos"]}

    assert rows[live.id]["requests"] == 200 and rows[live.id]["removed_at"] is None
    assert rows[live.id]["status_now"] is not None
    assert rows[slo.id]["requests"] == 1000


async def test_a_past_report_changes_nothing_about_a_removed_slo(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)
    async with storage.db.execute("SELECT * FROM slo_budgets WHERE slo_id = ?", (slo.id,)) as cur:
        before = dict(await cur.fetchone())

    await _report_rows(client, to - timedelta(hours=12), to)

    async with storage.db.execute("SELECT * FROM slo_budgets WHERE slo_id = ?", (slo.id,)) as cur:
        assert dict(await cur.fetchone()) == before
    assert slo.id not in {s.id for s in await storage.list_slos()}
    assert slo.id not in await storage.get_all_slo_budgets()
    assert (await SloAgent().memory.ensure_loaded()) is None
    assert slo.id not in json.dumps((await memory_for("slo-agent")).get("active_alerts", []) or [])
    assert slo.service_name not in [
        s["service"] for s in (await _budget_agent().observe()).get("service_summaries", [])
    ]


async def test_only_the_keyword_brings_a_removed_slo_back_and_only_the_tenants(client, isolated_test_tenant):
    gone = await _slo(_name())
    await _remove(client, gone)
    before = datetime.now(timezone.utc) - timedelta(days=1)

    assert await storage.list_slos() == []
    found = await storage.list_slos(removed_after=before)
    assert [(s.id, type(s).__name__) for s in found] == [(gone.id, "RemovedSlo")]
    assert await storage.list_slos(removed_after=datetime.now(timezone.utc) + timedelta(days=1)) == []

    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    assert await storage.list_slos(removed_after=before) == []
    set_tenant_id(isolated_test_tenant)


async def test_the_totals_count_it_as_its_row_shows_it(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)

    data = await _report_rows(client, to - timedelta(hours=12), to)

    # Met up to its removal: the failures after it would have made this a miss.
    assert data["summary"]["slos"] == 1
    assert (data["summary"]["met"], data["summary"]["missed"], data["summary"]["not_counted"]) == (1, 0, [])
    service = next(s for s in data["services"] if s["name"] == slo.service_name)
    assert service["slo_results"] == {"met": 1, "missed": 0, "warming_up": 0, "no_data": 0}


async def test_removed_before_the_range_its_gone_from_the_totals_too(client, memory_telemetry_store):
    slo, to, removed = await _traffic_around_a_removal(memory_telemetry_store)

    data = await _report_rows(client, removed + HOUR, to)

    assert data["slos"] == []
    assert (data["summary"]["slos"], data["summary"]["met"], data["summary"]["missed"]) == (0, 0, 0)
    assert data["summary"]["not_counted"] == []
    service = next(s for s in data["services"] if s["name"] == slo.service_name)
    assert service["slo_results"] == {"met": 0, "missed": 0, "warming_up": 0, "no_data": 0}


async def test_a_budget_breached_when_removed_reads_as_nothing_now(client, memory_telemetry_store):
    """The Report's "is breached" and "at risk" sentences read status_now: null raises none."""
    to = floor_to(datetime.now(timezone.utc), HOUR)
    service, long_ago = await _old_service(to, memory_telemetry_store)
    slo = await _slo(service, budget=None, created_at=long_ago)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.0, burn_rate=20.0, status="breached"))
    await write_traffic(memory_telemetry_store, service, "POST /pay", requests=1000, at=to - 5 * HOUR)
    await _removed_at(slo, to - 3 * HOUR)

    row = next(r for r in (await _report_rows(client, to - timedelta(hours=12), to))["slos"] if r["slo_id"] == slo.id)

    assert row["budget_left_now"] is None
    assert row["status_now"] is None and row["burn_rate_now"] is None
    assert row["removed_at"] is not None


async def _mid_hour_removal(store) -> tuple[SloDefinition, datetime, datetime]:
    """Removed at :17. 1000 clean requests in the hour before it, 50 in its hour before the
    removal, 500 failures just after it and 500 later in the same hour."""
    to = floor_to(datetime.now(timezone.utc), HOUR)
    service, long_ago = await _old_service(to, store)
    slo = await _slo(service, target=0.99, created_at=long_ago)
    hour = to - 3 * HOUR
    removed = hour + timedelta(minutes=17, microseconds=123)
    await write_traffic(store, service, "POST /pay", requests=1000, at=hour - timedelta(minutes=30))
    await write_traffic(store, service, "POST /pay", requests=50, at=hour + timedelta(minutes=5))
    await write_traffic(store, service, "POST /pay", requests=500, errors=500, at=hour + timedelta(minutes=17, seconds=40))
    await write_traffic(store, service, "POST /pay", requests=500, errors=500, at=hour + timedelta(minutes=45))
    await _removed_at(slo, removed)
    return slo, to, removed


def _assert_counted_to_the_last_whole_hour(row: dict) -> None:
    assert (row["requests"], row["errors"], row["result"]) == (1000, 0, "met")
    assert row["sli"] == 1.0
    assert {day["status"] for day in row["days"]} <= {"healthy", "no_data"}


async def test_a_removal_in_the_middle_of_an_hour_counts_to_the_hour_before_it(client, memory_telemetry_store):
    slo, to, _ = await _mid_hour_removal(memory_telemetry_store)
    _assert_counted_to_the_last_whole_hour((await _report_rows(client, to - timedelta(hours=12), to))["slos"][0])


async def test_a_30_day_range_counts_it_the_same(client, memory_telemetry_store):
    slo, to, _ = await _mid_hour_removal(memory_telemetry_store)
    data = await _report_rows(client, to - timedelta(days=30), to)
    _assert_counted_to_the_last_whole_hour(data["slos"][0])
    assert (data["summary"]["met"], data["summary"]["missed"]) == (1, 0)


async def test_the_default_range_counts_it_the_same(client, memory_telemetry_store):
    await _mid_hour_removal(memory_telemetry_store)
    resp = await client.get("/api/report")
    assert resp.status_code == 200, resp.text
    _assert_counted_to_the_last_whole_hour(resp.json()["data"]["slos"][0])


async def test_a_range_starting_in_the_hour_of_the_removal_shows_it_with_nothing_counted(client, memory_telemetry_store):
    """removed_at is after the start, so it's shown; flooring leaves no whole hour to read."""
    slo, to, removed = await _mid_hour_removal(memory_telemetry_store)

    row = (await _report_rows(client, removed - timedelta(minutes=10), to))["slos"][0]

    assert (row["slo_id"], row["result"], row["requests"]) == (slo.id, "no_data", 0)
    assert datetime.fromisoformat(row["removed_at"]) == removed


async def test_a_range_ending_before_the_removal_is_counted_to_its_end(client, memory_telemetry_store):
    """In the removal's hour, but it ended before the removal: nothing there to cut."""
    slo, to, removed = await _mid_hour_removal(memory_telemetry_store)

    row = (await _report_rows(client, to - timedelta(hours=12), removed - timedelta(minutes=2)))["slos"][0]

    assert (row["requests"], row["errors"]) == (1050, 0)


async def test_removals_read_at_once_within_a_bound_and_an_hour_shares_a_read(client, memory_telemetry_store, monkeypatch):
    to = floor_to(datetime.now(timezone.utc), HOUR)
    service, long_ago = await _old_service(to, memory_telemetry_store)
    for hours in range(1, REMOVAL_READS_AT_ONCE + 4):
        await _removed_at(await _slo(service, f"GET /{hours}", created_at=long_ago), to - hours * HOUR + timedelta(minutes=1))
    await _removed_at(await _slo(service, "GET /same-hour", created_at=long_ago), to - HOUR + timedelta(minutes=9))
    running, most, rounds = 0, 0, 0
    real = report_module._slo_rows

    async def counting(*args, **kwargs):
        nonlocal running, most, rounds
        running, rounds = running + 1, rounds + 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        try:
            return await real(*args, **kwargs)
        finally:
            running -= 1

    monkeypatch.setattr(report_module, "_slo_rows", counting)
    data = await _report_rows(client, to - timedelta(hours=24), to)

    assert len(data["slos"]) == REMOVAL_READS_AT_ONCE + 4
    assert rounds == REMOVAL_READS_AT_ONCE + 3  # the two removed in one hour share theirs
    assert 1 < most <= REMOVAL_READS_AT_ONCE


def test_removed_rows_sort_after_live_ones_whatever_their_result():
    def row(slo_id: str, result: str, removed: bool) -> SimpleNamespace:
        return SimpleNamespace(
            removed_at=datetime.now(timezone.utc) if removed else None, result=result, service="s", operation="o",
            type=SloType.LATENCY, slo_id=slo_id,
        )

    rows = [row("a", "missed", True), row("b", "met", False), row("c", "missed", False), row("d", "met", True)]
    assert [r.slo_id for r in sorted(rows, key=_slo_order)] == ["c", "b", "a", "d"]
