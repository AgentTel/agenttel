"""An audit row saves text Postgres can't hold as it is: a NUL dropped, half a surrogate pair as U+FFFD, a
whole pair held as two code points as its character, and a long service or operation name cut as ingest cuts it.
Read back from storage and from GET /api/audit."""

from __future__ import annotations

from httpx import AsyncClient

from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditQuery
from tests.test_audit_log import _ids, _old_row

TEXT_FIELDS = ("description", "service", "operation", "outcome_detail", "approved_by")


async def _stored(entry_id: str) -> dict:
    async with storage.db.execute(
        "SELECT description, actor, service, operation, outcome_detail, approved_by FROM audit_entries WHERE id = ?",
        (entry_id,),
    ) as cur:
        row = await cur.fetchone()
    assert row is not None
    return dict(row)


async def _listed(client: AsyncClient, entry_id: str, query: str = "") -> dict:
    resp = await client.get(f"/api/audit?limit=200&{query}")
    assert resp.status_code == 200, resp.text
    (entry,) = [e for e in resp.json()["data"] if e["id"] == entry_id]
    return entry


async def test_an_audit_row_with_a_nul_in_its_text_is_saved_without_it(client: AsyncClient):
    entry = await audit_logger.log_action(
        "user", "slo_target_edited", "Target\x00 changed",
        input_data={"slo_id": "s1"},
        person="s\x00am", service="check\x00out", operation="POST /p\x00ay",
        outcome_detail="done\x00", approved_by="\x00kim",
    )

    expected = {
        "description": "Target changed", "actor": "sam", "service": "checkout", "operation": "POST /pay",
        "outcome_detail": "done", "approved_by": "kim",
    }
    assert await _stored(entry.id) == expected
    listed = await _listed(client, entry.id)
    assert {field: listed[field] for field in (*TEXT_FIELDS, "actor")} == expected
    (read,) = [e for e in await audit_logger.list_actions(limit=50) if e.id == entry.id]
    assert {field: getattr(read, field) for field in (*TEXT_FIELDS, "actor")} == expected

    named = await audit_logger.log_action("slo\x00-agent", "burn_rate\x00_alert", "Burn\x00")
    async with storage.db.execute(
        "SELECT agent_id, action_type, description FROM audit_entries WHERE id = ?", (named.id,),
    ) as cur:
        assert tuple(await cur.fetchone()) == ("slo-agent", "burn_rate_alert", "Burn")


async def test_an_audit_row_with_half_a_pair_is_saved_with_the_replacement_character(client: AsyncClient):
    entry = await audit_logger.log_action(
        "user", "slo_target_edited", "Target \ud83d\ude00 changed \ud800",
        input_data={"slo_id": "s1"},
        person="sam\udc00", service="check\ud83dout", operation="POST /pay\ude00",
        outcome_detail="\ud800done", approved_by="kim\udfff",
    )

    expected = {
        "description": "Target \U0001f600 changed \ufffd", "actor": "sam\ufffd", "service": "check\ufffdout",
        "operation": "POST /pay\ufffd", "outcome_detail": "\ufffddone", "approved_by": "kim\ufffd",
    }
    assert await _stored(entry.id) == expected
    listed = await _listed(client, entry.id)
    assert {field: listed[field] for field in (*TEXT_FIELDS, "actor")} == expected


async def test_an_audit_rows_long_service_and_operation_are_kept_as_ingest_keeps_them(client: AsyncClient):
    long_service, long_operation = "s" * 300, "o" * 300
    entry = await audit_logger.log_action(
        "slo-agent", "burn_rate_alert", "Burn", input_data={"service": long_service, "operation": long_operation},
    )

    stored = await _stored(entry.id)
    assert (stored["service"], stored["operation"]) == ("s" * 256, "o" * 256)
    assert await _ids(client, f"service={long_service}") == [entry.id]
    assert await _ids(client, f"service={'s' * 256}") == [entry.id]
    assert await _ids(client, f"service={'s' * 255}") == []
    # Storage's own filter, as an agent reads it, cuts the name too.
    page = await storage.query_audit_entries(AuditQuery(service=long_service))
    assert [e.id for e in page.entries] == [entry.id]


async def test_a_backfilled_audit_rows_long_service_is_cut_as_a_new_rows_is(client: AsyncClient, _pg_storage):
    long_service = "s" * 300
    old = await _old_row(
        agent_id="slo-agent", action_type="burn_rate_alert", description="Burn",
        input_data={"service_name": long_service, "operation_name": "o" * 300},
    )

    await _pg_storage.backfill_audit_facts()

    stored = await _stored(old)
    assert (stored["service"], stored["operation"]) == ("s" * 256, "o" * 256)
    assert await _ids(client, f"service={long_service}") == [old]
    assert await _ids(client, f"service={'s' * 256}") == [old]


async def test_a_backfilled_audit_rows_service_is_cleaned_as_a_new_rows_is(client: AsyncClient, _pg_storage):
    old = await _old_row(
        agent_id="slo-agent", action_type="burn_rate_alert", description="Burn",
        input_data={"service_name": "check\ud800out", "operation_name": "POST /p\x00ay"},
    )

    await _pg_storage.backfill_audit_facts()

    stored = await _stored(old)
    assert (stored["service"], stored["operation"]) == ("check\ufffdout", "POST /pay")
