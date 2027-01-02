"""A proposal's ``agent_target``: stored with it in Postgres, its tenant's alone, and kept off the API.

    slo_proposals.agent_target DOUBLE PRECISION, nullable (revision 019; the storage bootstrap has the
    same ADD COLUMN IF NOT EXISTS): the agent's own target for a card whose target the model proposed,
    NULL on the agent's own cards and on every card saved before it, as nothing recorded what the agent
    would have said then.

Each schema test runs in a schema of its own on a raw connection, in a transaction that is rolled back;
the revision is rendered to SQL offline (Alembic's as_sql mode), as test_tenant_rate_limit_schema does.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT, SLO_DECISION_PROMPT
from agenttel_server.agents.slo.recheck import apply_update
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.llm.base import LLMResponse
from agenttel_server.platform.slo import reads
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from agenttel_server.platform.storage.schema import slo_proposals
from agenttel_server.platform.storage.tenant_rows import AnotherTenantsRowError
from tests.sli_traffic import OPERATION, SERVICE

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _proposal(agent_target: float | None = 0.999, **fields) -> SloProposal:
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION,
        slo_type=SloType.AVAILABILITY, proposed_target=0.998, reasoning="From the model.",
        observed_baseline=0.9998, headroom_pct=0.2, agent_target=agent_target, **fields,
    )


# --- stored, its tenant's alone ----------------------------------------------------------------------


async def test_agent_target_is_saved_read_and_overwritten(isolated_test_tenant):
    proposal = _proposal(0.999)
    await storage.save_slo_proposal(proposal)
    assert (await storage.get_slo_proposal(proposal.id)).agent_target == 0.999
    [listed] = [p for p in await storage.list_slo_proposals("pending") if p.id == proposal.id]
    assert listed.agent_target == 0.999

    proposal.agent_target = None  # the re-check gave the card the agent's own
    await storage.save_slo_proposal(proposal)
    assert (await storage.get_slo_proposal(proposal.id)).agent_target is None

    own = _proposal(None)
    await storage.save_slo_proposal(own)
    assert (await storage.get_slo_proposal(own.id)).agent_target is None


async def test_another_tenant_neither_reads_nor_overwrites_it(isolated_test_tenant):
    proposal = _proposal(0.999)
    await storage.save_slo_proposal(proposal)

    set_tenant_id(f"other_{uuid.uuid4().hex[:8]}")
    assert await storage.get_slo_proposal(proposal.id) is None
    with pytest.raises(AnotherTenantsRowError):
        await storage.save_slo_proposal(proposal.model_copy(update={"agent_target": 0.5}))
    set_tenant_id(isolated_test_tenant)

    assert (await storage.get_slo_proposal(proposal.id)).agent_target == 0.999


def test_a_rechecks_update_keeps_it_unless_it_clears_it():
    """``apply_update`` rebuilds the proposal from its fields: an update that says nothing of it keeps it."""
    now = datetime.now(timezone.utc)
    proposal = _proposal(0.999)
    assert apply_update(proposal, {"risk": "tight"}, now).agent_target == 0.999
    assert apply_update(proposal, {"agent_target": None, "proposed_target": 0.9956}, now).agent_target is None


# --- kept off the API and the LLM's question ---------------------------------------------------------


def test_it_isnt_in_a_proposals_dump():
    proposal = _proposal(0.999)
    assert proposal.agent_target == 0.999
    assert "agent_target" not in proposal.model_dump()


async def test_no_response_about_a_proposal_carries_it(client):
    proposal = _proposal(0.999)
    await storage.save_slo_proposal(proposal)

    listed = (await client.get("/api/slos/proposals", params={"status": "pending"})).json()["data"]
    assert [p for p in listed if p["id"] == proposal.id] and all("agent_target" not in p for p in listed)
    patched = await client.patch(f"/api/slos/proposals/{proposal.id}", json={"proposed_target": 0.997})
    assert patched.status_code == 200 and "agent_target" not in patched.json()["data"]
    snoozed = await client.post(f"/api/slos/proposals/{proposal.id}/snooze", json={})
    assert snoozed.status_code == 200 and "agent_target" not in snoozed.json()["data"]
    assert (await storage.get_slo_proposal(proposal.id)).agent_target == 0.999  # still stored


async def test_the_question_which_to_submit_doesnt_carry_it(monkeypatch):
    """The model is asked which proposals to submit as before: agent_target is the re-check's, not the
    question's. The card it makes still carries it."""
    asked: list[dict] = []

    class Model:
        async def analyze(self, system_prompt, data, question, max_tokens=2048):
            if question == SLO_BUDGET_ANALYSIS_PROMPT:
                return LLMResponse(content=json.dumps({"proposals": [{
                    "service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.998,
                    "baseline": 0.9998, "headroom_pct": 0.2, "reasoning": "From the model.", "confidence": 0.8,
                }]}), model="fake", usage={})
            assert question == SLO_DECISION_PROMPT
            asked.extend(data["proposals"])
            return LLMResponse(content=json.dumps({"submit_proposals": [0]}), model="fake", usage={})

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: Model())
    monkeypatch.setattr(reads, "_baseline_cache", {})
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.0002, "baseline_error_rate": 0.0002, "latency_p99_ms": 100.0, "throughput_rpm": 600.0,
    })
    agent = SloAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")

    await agent.run_cycle()

    assert [p["target"] for p in asked if p["type"] == "availability"] == [0.998]
    assert all("agent_target" not in p for p in asked)
    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert (card.proposed_target, card.agent_target) == (0.998, 0.999)


# --- the schema: revision 019, the storage bootstrap and schema.py ------------------------------------


def _revision() -> Path:
    (path,) = VERSIONS.glob("019_*.py")
    return path


def _sql(path: Path, step: str) -> list[str]:
    """The statements a migration's upgrade or downgrade runs, rendered for PostgreSQL."""
    spec = importlib.util.spec_from_file_location(f"revision_{uuid.uuid4().hex}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    out = io.StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out})
    with Operations.context(context):
        getattr(module, step)()
    return [s.strip() for s in out.getvalue().split(";\n") if s.strip()]


@contextlib.asynccontextmanager
async def _scratch_schema(pg) -> AsyncIterator:
    async with pg._pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            name = f"scratch_{uuid.uuid4().hex[:10]}"
            await conn.execute(f'CREATE SCHEMA "{name}"')
            await conn.execute(f'SET LOCAL search_path TO "{name}"')
            yield conn, name
        finally:
            await transaction.rollback()


async def _columns(conn, schema: str) -> dict[str, tuple]:
    rows = await conn.fetch(
        """SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'slo_proposals'""",
        schema,
    )
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


async def _row(conn, proposal_id: str) -> dict:
    # As one jsonb value: a row type that changes under a cached statement can't be read again.
    return json.loads(await conn.fetchval("SELECT to_jsonb(p) FROM slo_proposals p WHERE id = $1", proposal_id))


def test_the_revision_follows_018():
    text = _revision().read_text()
    assert 'revision: str = "019"' in text and 'down_revision: str | None = "018"' in text


async def test_the_revision_adds_the_column_to_the_table_before_it_and_takes_it_away(_pg_storage):
    """From slo_proposals as it was before the column (the bootstrap's, less it), up and back down."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        await conn.execute("ALTER TABLE slo_proposals DROP COLUMN agent_target")
        await conn.execute(
            """INSERT INTO slo_proposals (id, tenant_id, agent_id, service_name, operation_name, slo_type, proposed_target)
               VALUES ('p1', 't1', 'slo-agent', 'svc', 'GET /', 'availability', 0.999)""",
        )
        before, before_row = await _columns(conn, schema), await _row(conn, "p1")
        assert "agent_target" not in before

        for statement in _sql(_revision(), "upgrade"):
            await conn.execute(statement)
        upgraded, upgraded_row = await _columns(conn, schema), await _row(conn, "p1")
        assert upgraded["agent_target"] == ("double precision", "YES", None)
        assert set(upgraded) == set(before) | {"agent_target"}
        assert upgraded_row == {**before_row, "agent_target": None}  # no backfill

        for statement in _sql(_revision(), "upgrade"):  # IF NOT EXISTS: a second run changes nothing
            await conn.execute(statement)
        assert await _columns(conn, schema) == upgraded

        for statement in _sql(_revision(), "downgrade"):
            await conn.execute(statement)
        assert await _columns(conn, schema) == before
        assert await _row(conn, "p1") == before_row


async def test_the_bootstrap_has_the_column_the_revision_adds(_pg_storage):
    """A fresh bootstrap, and one over the table before the column, give the revision's column."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        fresh = await _columns(conn, schema)
        await conn.execute("ALTER TABLE slo_proposals DROP COLUMN agent_target")
        await conn.execute(_PG_SCHEMA)
        again = await _columns(conn, schema)

    assert fresh["agent_target"] == again["agent_target"] == ("double precision", "YES", None)
    assert fresh == again


def test_schema_py_has_the_column():
    column = slo_proposals.c.agent_target
    assert column.nullable and column.type.python_type is float


@pytest.mark.parametrize("statement", ["upgrade", "downgrade"])
def test_the_revision_touches_only_this_column(statement):
    [sql] = _sql(_revision(), statement)
    assert "slo_proposals" in sql and "agent_target" in sql
