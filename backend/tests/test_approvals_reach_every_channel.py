"""A request for approval reaches every channel the tenant has on, and the bell.

Who has a request is kept on the request itself, approvals.handed, so a restart and a second process know it too:

    {"<channel id>": {"missed_at": null}}      it has it, or it's on its way
    {"<channel id>": {"missed_at": "<when>"}}  it turned out not to reach it, so it's owed it again
    no record for a channel                    nobody has sent it there yet, so it's owed it
    NULL in place of all of it                 saved before requests went to channels: it stays in the app

Each schema test runs in a schema of its own on a raw connection, in a transaction that is rolled back.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from agenttel_server.platform.storage.schema import approvals
from tests.test_slo_proposal_agent_target_storage import VERSIONS, _scratch_schema, _sql

ASK = "Record a deployment freeze on checkout?"
HAS_IT = {"missed_at": None}


async def _ask(description: str = ASK, *, risk: str = "high", person: str | None = None) -> ApprovalRequest:
    return await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description=description, reasoning="Its budget is down to 4.2% left.", risk_level=risk,
        params={"service": "checkout", "budget_remaining": 0.042}, person=person,
    )


async def _row(request: ApprovalRequest) -> dict:
    """The request as it's stored, whichever tenant reads it and whatever columns there are."""
    async with storage.db.execute("SELECT to_jsonb(a) FROM approvals a WHERE id = ?", (request.id,)) as cur:
        return json.loads((await cur.fetchone())[0])


async def _take(request: ApprovalRequest, to: str, expected: dict | None = None) -> bool:
    return await storage.take_handover(request.id, to, expected)


async def _missed(request: ApprovalRequest, to: str) -> dict:
    """The record a miss leaves."""
    at = datetime.now(timezone.utc)
    await storage.missed_handover(request.id, to, at)
    return {"missed_at": at.isoformat()}


# --- who has a request, kept on it ---------------------------------------------------------------------


async def test_a_request_keeps_who_asked_and_that_it_goes_to_channels():
    persons, agents = await _row(await _ask(person="priya")), await _row(await _ask())

    assert (persons.get("asked_by"), agents.get("asked_by")) == ("priya", None)
    assert "asked_by" in agents
    assert isinstance(persons["handed"], dict) and isinstance(agents["handed"], dict)


async def test_a_channel_is_put_down_as_having_it_once_until_it_misses():
    request = await _ask()
    assert "c-1" not in (await _row(request)).get("handed", {"c-1": "not kept"})

    assert await _take(request, "c-1") is True
    assert (await _row(request))["handed"]["c-1"] == HAS_IT
    assert await _take(request, "c-1") is False
    assert await _take(request, "c-1", HAS_IT) is True  # what the record says is what's compared, not that there is one
    missed = await _missed(request, "c-1")
    assert (await _row(request))["handed"]["c-1"] == missed
    await _missed(request, "c-1")
    assert (await _row(request))["handed"]["c-1"] == missed  # a miss keeps its time
    assert await _take(request, "c-1") is False
    assert await _take(request, "c-1", missed) is True
    assert (await _row(request))["handed"]["c-1"] == HAS_IT


async def test_a_miss_makes_no_record_for_one_nobody_sent_it_to():
    request = await _ask()
    before = (await _row(request)).get("handed")
    assert before is not None

    await _missed(request, "c-1")

    assert (await _row(request))["handed"] == before


async def test_of_many_who_send_it_to_one_channel_at_once_one_does():
    request = await _ask()
    assert (await _row(request)).get("handed") is not None

    took = await asyncio.gather(*(_take(request, "c-1") for _ in range(8)))
    others = await asyncio.gather(*(_take(request, f"c-{i}") for i in range(2, 8)))

    assert sorted(took) == [False] * 7 + [True]
    assert all(others)
    assert {f"c-{i}" for i in range(1, 8)} <= set((await _row(request))["handed"])  # none of the writes lost another's


@pytest.mark.parametrize("approved", [True, False])
async def test_nobody_is_put_down_as_having_one_thats_answered(approved):
    request = await _ask()
    assert (await _row(request)).get("handed") is not None
    assert await _take(request, "c-1") is True

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=approved, decided_by="priya"))

    assert await _take(request, "c-2") is False
    assert "c-2" not in (await _row(request))["handed"]
    assert await storage.list_waiting_handovers() == []


async def test_another_tenant_neither_sees_nor_changes_who_has_it(isolated_test_tenant):
    request = await _ask(person="priya")
    before = (await _row(request)).get("handed")
    assert before is not None

    set_tenant_id(f"{isolated_test_tenant}-other")
    assert await storage.list_waiting_handovers() == []
    assert await _take(request, "c-1") is False
    set_tenant_id(isolated_test_tenant)
    assert await _take(request, "c-1") is True
    set_tenant_id(f"{isolated_test_tenant}-other")
    await _missed(request, "c-1")
    set_tenant_id(isolated_test_tenant)

    assert (await _row(request))["handed"] == {**before, "c-1": HAS_IT}
    [waiting] = await storage.list_waiting_handovers()
    assert (waiting.request, waiting.asked_by, waiting.handed) == (
        await storage.get_approval(request.id), "priya", {**before, "c-1": HAS_IT},
    )


async def test_saving_a_request_again_leaves_who_has_it():
    request = await _ask(person="priya")
    assert (await _row(request)).get("handed") is not None
    await _take(request, "c-1")
    before = await _row(request)

    await storage.save_approval(request)
    await storage.save_approval(request, asked_by="sam", handed={})

    assert await _row(request) == before


async def test_one_saved_before_requests_went_to_channels_is_never_waiting_to():
    request = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_id="a", action_type="create_slo", description=ASK, reasoning="r",
    )
    await storage.save_approval(request)

    row = await _row(request)
    assert (row.get("handed", "not kept"), row.get("asked_by", "not kept")) == (None, None)
    assert await storage.list_waiting_handovers() == []
    assert await _take(request, "c-1") is False
    await _missed(request, "c-1")
    assert (await _row(request))["handed"] is None


async def test_the_api_says_neither_who_asked_nor_who_has_it(client):
    request = await _ask(person="priya")
    assert (await _row(request)).get("asked_by") == "priya"

    listed = await client.get("/api/approvals")
    answered = await client.post(f"/api/approvals/{request.id}", json={"approved": False, "decided_by": "priya"})

    [one] = [r for r in listed.json()["data"] if r["id"] == request.id]
    assert answered.status_code == 200
    for answer in (one, answered.json()["data"], request.model_dump()):
        assert not {"asked_by", "handed"} & set(answer)


# --- the schema: revision 021, the storage bootstrap and schema.py --------------------------------------


NEW_COLUMNS = {"asked_by": ("text", "YES", None), "handed": ("jsonb", "YES", None)}


def _revision() -> Path:
    (path,) = VERSIONS.glob("021_*.py")
    return path


async def _columns(conn, schema: str) -> dict[str, tuple]:
    rows = await conn.fetch(
        """SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'approvals'""",
        schema,
    )
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


def test_schema_py_has_both_columns_and_the_revision_follows_020():
    assert NEW_COLUMNS.keys() <= set(approvals.c.keys())
    assert all(approvals.c[name].nullable for name in NEW_COLUMNS)
    text = _revision().read_text()
    assert 'revision: str = "021"' in text and 'down_revision: str | None = "020"' in text


async def test_the_bootstrap_has_the_columns_the_revision_adds_and_takes_away(_pg_storage):
    """From approvals as it was before them (the bootstrap's, less both), up twice and back down, and the bootstrap over it."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        fresh = await _columns(conn, schema)
        assert {name: fresh.get(name) for name in NEW_COLUMNS} == NEW_COLUMNS

        for name in NEW_COLUMNS:
            await conn.execute(f"ALTER TABLE approvals DROP COLUMN {name}")
        before = await _columns(conn, schema)
        await conn.execute(
            """INSERT INTO approvals (id, tenant_id, agent_id, action_id, action_type, created_at)
               VALUES ('r1', 't1', 'slo-agent', 'a1', 'create_slo', '2026-12-01T00:00:00+00:00')""",
        )
        for _ in range(2):  # IF NOT EXISTS: a second run changes nothing
            for statement in _sql(_revision(), "upgrade"):
                await conn.execute(statement)
            assert await _columns(conn, schema) == fresh
        assert await conn.fetchval("SELECT to_jsonb(a) -> 'handed' FROM approvals a WHERE id = 'r1'") == "null"  # no backfill

        for statement in _sql(_revision(), "downgrade"):
            await conn.execute(statement)
        assert await _columns(conn, schema) == before
        await conn.execute(_PG_SCHEMA)
        assert await _columns(conn, schema) == fresh
