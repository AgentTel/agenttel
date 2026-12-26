"""The audit outcome ``skipped``: an action an agent set to record-only only
recorded. It reads "Would have …", filters as outcome=skipped, and counts apart.

    status "skipped" ──▶ outcome skipped, no detail (audit_facts)
    action label ──▶ would_have_label: "Raised a budget warning" → "Would have raised a budget warning"
    GET /api/audit?outcome=skipped ──▶ those rows, labelled "Would have …"
    GET /api/audit/summary ──▶ outcomes.skipped, not in count; "would have" rows group apart
    audit_logger.list_actions ──▶ what agents did or asked: insights, the feed
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentStatus
from agenttel_server.models.audit import RECORDED_ONLY_OUTCOME, AuditQuery
from agenttel_server.platform import audit_labels
from agenttel_server.platform.audit_facts import audit_facts
from agenttel_server.platform.audit_labels import ACTION_LABELS, action_label_for, would_have_label
from agenttel_server.platform.context import get_tenant_id

# ---------------------------------------------------------------------------
# The audit outcome, labels and counts
# ---------------------------------------------------------------------------


def test_skipped_is_its_own_outcome_and_needs_no_detail():
    facts = audit_facts(agent_id="slo-agent", action_type="propose_slo", description="x",
                        input_data={"service": "checkout", "operation": "POST /pay"}, output_data={},
                        status="skipped")
    assert (facts.outcome, facts.outcome_detail, facts.service, facts.operation) == (
        "skipped", None, "checkout", "POST /pay",
    )
    duplicate = audit_facts(agent_id="responder-agent", action_type="open_ticket", description="x",
                            input_data={}, output_data={}, status="duplicate")
    assert (duplicate.outcome, duplicate.outcome_detail) == ("executed", "Duplicate")


@pytest.mark.parametrize(("label", "would_have"), [
    ("Raised a budget warning", "Would have raised a budget warning"),
    ("Wrote the SLO report", "Would have written the SLO report"),
    ("Overrode a freeze", "Would have overridden a freeze"),
    ("Re-checked SLO proposals", "Would have re-checked SLO proposals"),
    ("Rotate keys", "Would have: rotate keys"),  # an unlabelled type's words
])
def test_would_have_labels(label, would_have):
    assert would_have_label(label) == would_have


def test_every_core_label_reads_as_would_have():
    for action_type, label in ACTION_LABELS.items():
        would = would_have_label(label)
        assert would.startswith("Would have ") and not would.startswith("Would have:"), (
            f"{action_type}: {label!r} doesn't start with a past tense would_have_label knows"
        )
    assert action_label_for("burn_rate_alert", "skipped") == "Would have raised a burn-rate alert"
    assert action_label_for("burn_rate_alert", "executed") == "Raised a burn-rate alert"


def test_plugin_labels_read_as_would_have_too(monkeypatch):
    monkeypatch.setattr(audit_labels, "_plugin_labels", {})
    audit_labels.register_action_labels({"open_ticket": "Opened a ticket"})
    assert action_label_for("open_ticket", "skipped") == "Would have opened a ticket"


async def _log(action_type: str, status: str, agent_id: str = "slo-agent", **params) -> None:
    await audit_logger.log_action(agent_id, action_type, f"{action_type} {status}", input_data=params, status=status)


async def test_the_audit_log_filters_and_labels_skipped(client: AsyncClient):
    await _log("propose_slo", "skipped", service="checkout", operation="POST /pay")
    await _log("propose_slo", "executed", service="checkout", operation="POST /pay")

    skipped = (await client.get("/api/audit?outcome=skipped")).json()["data"]
    assert [(e["action_label"], e["outcome"], e["service"], e["operation"]) for e in skipped] == [
        ("Would have proposed an SLO", "skipped", "checkout", "POST /pay"),
    ]
    executed = (await client.get("/api/audit?outcome=executed")).json()["data"]
    assert [e["action_label"] for e in executed] == ["Proposed an SLO"]


@pytest.fixture
def agents(monkeypatch):
    slo = SloAgent()
    slo.status = AgentStatus.RUNNING
    monkeypatch.setattr(agent_registry, "_agents", {slo.id: slo})
    return slo


async def test_the_summary_counts_would_have_rows_apart(client: AsyncClient, agents):
    for _ in range(2):
        await _log("propose_slo", "skipped", service="checkout", operation="POST /pay")
    await _log("propose_slo", "executed", service="api", operation="GET /items")
    await _log("burn_rate_alert", "skipped", service="search")  # only ever recorded
    await _log("recheck_slo_proposals", "skipped")  # routine: left out unless asked for

    body = (await client.get("/api/audit/summary")).json()
    groups = {g["action_label"]: g for g in body["data"]}

    assert set(groups) == {"Proposed an SLO", "Would have proposed an SLO", "Would have raised a burn-rate alert"}
    assert (groups["Proposed an SLO"]["count"], groups["Proposed an SLO"]["outcomes"]["skipped"]) == (1, 0)
    would = groups["Would have proposed an SLO"]
    assert (would["count"], would["outcomes"]) == (
        0, {"executed": 0, "failed": 0, "denied": 0, "skipped": 2},
    )
    assert would["subjects"] == [{"service": "checkout", "operation": "POST /pay"}]
    assert groups["Would have raised a burn-rate alert"]["outcomes"]["skipped"] == 1
    assert body["meta"]["routine_left_out"] == 0  # routine_left_out counts actions taken

    routine = (await client.get("/api/audit/summary?include_routine=true")).json()["data"]
    assert any(g["action_label"] == "Would have re-checked SLO proposals" and g["routine"] for g in routine)


async def test_readers_of_what_agents_did_leave_out_what_was_only_recorded():
    await _log("propose_slo", "skipped", service="checkout")
    await _log("propose_slo", "executed", service="checkout")
    await _log("propose_slo", "pending_approval", service="checkout")

    actions = await audit_logger.list_actions(agent_id="slo-agent")

    assert sorted(e.outcome for e in actions) == ["executed", "pending"]
    assert len(await audit_logger.list_entries(agent_id="slo-agent")) == 3  # the log itself keeps them
    assert await audit_logger.count(AuditQuery(exclude_outcomes=("skipped", "pending"))) == 1


async def test_what_was_only_recorded_doesnt_crowd_what_agents_did_out_of_the_feed(client: AsyncClient, agents):
    await _log("propose_slo", "executed", service="api")
    for _ in range(100):  # the feed reads the newest 100 rows
        await _log("propose_slo", "skipped", service="checkout")

    handled = (await client.get("/api/feed")).json()["data"]["handledForYou"]

    assert [item["headline"] for item in handled] == ["propose_slo executed"]


# ---------------------------------------------------------------------------
# Old "skipped" rows: duplicate incidents, from before record-only
# ---------------------------------------------------------------------------


async def _old_duplicate_row() -> str:
    """A duplicate-incident row as it was written before the facts columns existed: it said
    status "skipped", and nothing fills its facts until the storage bootstrap reaches it."""
    entry_id = str(ULID())
    await storage.db.execute(
        """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, description,
               input_data, output_data, status, timestamp)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (entry_id, get_tenant_id(), "responder-agent", "open_ticket", "Duplicate of ticket-1",
         json.dumps({"service": "checkout", "operation": "POST /pay"}), json.dumps({"duplicate_of": "ticket-1"}),
         "skipped", datetime.now(timezone.utc).isoformat()),
    )
    return entry_id


async def test_an_old_skipped_row_reads_as_a_duplicate_before_the_backfill(client: AsyncClient):
    entry_id = await _old_duplicate_row()

    [entry] = (await client.get("/api/audit")).json()["data"]
    assert (entry["id"], entry["outcome"], entry["outcome_detail"]) == (entry_id, "executed", "Duplicate")
    assert not entry["action_label"].startswith("Would have")

    # What agents did includes it, as what happened; the counts say so too
    assert [e.id for e in await audit_logger.list_actions()] == [entry_id]
    [group] = (await client.get("/api/audit/summary")).json()["data"]
    assert (group["count"], group["outcomes"]["executed"], group["outcomes"]["skipped"]) == (1, 1, 0)


async def test_the_backfill_fills_an_old_skipped_row_as_a_duplicate(client: AsyncClient, _pg_storage):
    entry_id = await _old_duplicate_row()

    await _pg_storage.backfill_audit_facts()

    async with storage.db.execute(
        "SELECT status, outcome, outcome_detail, actor_kind, service FROM audit_entries WHERE id = ?", (entry_id,),
    ) as cur:
        row = await cur.fetchone()
    assert tuple(row) == ("skipped", "executed", "Duplicate", "agent", "checkout")  # its status stays as written
    assert (await client.get("/api/audit?outcome=skipped")).json()["data"] == []
    [entry] = (await client.get("/api/audit?outcome=executed")).json()["data"]
    assert (entry["id"], entry["outcome_detail"]) == (entry_id, "Duplicate")


async def test_a_real_would_have_row_is_written_with_its_facts_and_stays_skipped(client: AsyncClient, _pg_storage):
    await audit_logger.log_action("slo-agent", "propose_slo", "Would propose", status="skipped")

    await _pg_storage.backfill_audit_facts()  # nothing for it to do

    [entry] = (await client.get("/api/audit?outcome=skipped")).json()["data"]
    assert (entry["outcome"], entry["outcome_detail"]) == ("skipped", None)
    assert entry["action_label"].startswith("Would have")


# ---------------------------------------------------------------------------
# What agents did, past a long run of actions only recorded
# ---------------------------------------------------------------------------


async def test_reading_what_agents_did_uses_the_index_that_skips_what_was_only_recorded(_pg_storage):
    """Its query has to match the partial index word for word, or the read walks every row
    only recorded (the numbers are in alembic 010). Planner costs and the other indexes are
    out of it: only whether the index can answer it."""
    sql, params = _pg_storage._audit._page_sql(
        get_tenant_id(), AuditQuery(exclude_outcomes=(RECORDED_ONLY_OUTCOME,)), limit=100,
    )
    numbered = re.sub(r"\?", lambda _, n=iter(range(1, 99)): f"${next(n)}", sql)

    async with _pg_storage._pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            # idx_audit_tenant_time has the same keys without the predicate, so on a small table the
            # planner may take it (or idx_audit_tenant and a sort) at the same cost. Drop every other
            # index for this one plan, rolled back, so it can only use the partial index or none.
            others = await conn.fetch(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'audit_entries'"
                " AND indexname <> 'idx_audit_tenant_time_not_skipped'"
                " AND indexname NOT IN (SELECT conname FROM pg_constraint)"
            )
            for (name,) in others:
                await conn.execute(f'DROP INDEX "{name}"')
            await conn.execute("SET LOCAL enable_seqscan = off")
            await conn.execute("SET LOCAL enable_bitmapscan = off")
            rows = await conn.fetch(f"EXPLAIN {numbered}", *params)
        finally:
            await tx.rollback()

    assert "idx_audit_tenant_time_not_skipped" in "\n".join(r[0] for r in rows)
    # On its own the planner keeps idx_audit_ts, which walks the skipped rows, at any size: it
    # can't see they're the newest. A table this small doesn't show that, so its shape is pinned.
    assert "ORDER BY tenant_id, timestamp DESC, id DESC" in sql
    assert "tenant_id = ANY(" in sql and "outcome <> 'skipped'" in sql


async def test_reading_what_agents_did_keeps_its_order_and_pages():
    for i in range(5):
        await _log("propose_slo", "executed", service=f"svc-{i}")
        await _log("propose_slo", "skipped", service=f"svc-{i}")

    first = await audit_logger.page(AuditQuery(exclude_outcomes=(RECORDED_ONLY_OUTCOME,)), limit=2)
    second = await audit_logger.page(AuditQuery(exclude_outcomes=(RECORDED_ONLY_OUTCOME,)), limit=2, after=first.next_key)

    services = [e.service for e in [*first.entries, *second.entries]]
    assert services == ["svc-4", "svc-3", "svc-2", "svc-1"]
