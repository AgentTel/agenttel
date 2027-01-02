"""The readable audit log: GET /api/audit.

Newest first (or oldest first, order=oldest) with keyset pagination, filters, routine
entries hidden by default, who acted (agent or person) with display names, plain-verb
labels for every action type the core records, tenant isolation, and rows written
before the audit facts existed.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from ulid import ULID

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.handlers import burn_alert_line, burn_cleared_line
from agenttel_server.auth.models import Role
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.agent import RECORDED_ONLY_STATUS
from agenttel_server.models.audit import RECORDED_ONLY_OUTCOME, AuditEntry, AuditQuery
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType
from agenttel_server.platform import audit_labels
from agenttel_server.platform.audit_labels import (
    ACTION_LABELS,
    PLAIN_FORMS,
    ROUTINE_ACTIONS,
    action_label,
    agent_display_name,
    plain_form,
)
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.policy import RECORDED_ONLY_RESULT

BACKEND = Path(__file__).resolve().parents[1]


async def _entry(
    *,
    agent_id: str = "slo-agent",
    action_type: str = "burn_rate_alert",
    status: str = "executed",
    at: datetime | None = None,
    input_data: dict | None = None,
    entry_id: str | None = None,
) -> AuditEntry:
    """Save an entry with a chosen time (the logger stamps 'now')."""
    entry = AuditEntry(
        id=entry_id or str(ULID()),
        agent_id=agent_id,
        action_type=action_type,
        description=f"{action_type} by {agent_id}",
        input_data=input_data or {},
        status=status,
        timestamp=at or datetime.now(timezone.utc),
    )
    await storage.save_audit_entry(entry)
    return entry


async def _pages(client: AsyncClient, query: str) -> list[list[dict]]:
    """Every page of a query, following next_cursor."""
    pages: list[list[dict]] = []
    cursor = None
    while True:
        url = f"/api/audit?{query}" + (f"&cursor={cursor}" if cursor else "")
        resp = await client.get(url)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        pages.append(body["data"])
        cursor = body["meta"]["next_cursor"]
        assert body["meta"]["has_more"] is (cursor is not None)
        if cursor is None:
            return pages
        assert len(pages) < 50, "pagination did not end"


async def _ids(client: AsyncClient, query: str = "") -> list[str]:
    resp = await client.get(f"/api/audit?limit=200&{query}")
    assert resp.status_code == 200, resp.text
    return [e["id"] for e in resp.json()["data"]]


# ---------------------------------------------------------------------------
# Order and pagination
# ---------------------------------------------------------------------------


async def test_newest_first_and_pages_have_no_duplicates_or_gaps(client: AsyncClient):
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    # Three entries share each of two timestamps, so pages split inside a tie;
    # one stamped on a whole second, the rest with microseconds.
    times = [base, base, base, base + timedelta(seconds=1), base + timedelta(seconds=1),
             base + timedelta(seconds=1), base + timedelta(minutes=5, microseconds=250_000)]
    saved = [await _entry(at=t) for t in times]
    expected = [e.id for e in sorted(saved, key=lambda e: (e.timestamp, e.id), reverse=True)]

    pages = await _pages(client, "limit=2")
    flat = [e["id"] for page in pages for e in page]
    assert flat == expected
    assert len(set(flat)) == len(saved)
    assert [len(p) for p in pages] == [2, 2, 2, 1]
    stamps = [datetime.fromisoformat(e["timestamp"]) for page in pages for e in page]
    assert stamps == sorted(stamps, reverse=True)


async def test_last_page_has_no_cursor_and_total_counts_every_match(client: AsyncClient):
    for _ in range(3):
        await _entry()
    resp = await client.get("/api/audit?limit=3")
    meta = resp.json()["meta"]
    assert meta == {"total": 3, "limit": 3, "offset": 0, "has_more": False, "next_cursor": None}


async def test_entries_written_after_the_first_page_do_not_shift_the_next(client: AsyncClient):
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    saved = [await _entry(at=old + timedelta(seconds=i)) for i in range(4)]
    first = (await client.get("/api/audit?limit=2")).json()
    await _entry()  # newer than everything: lands before the first page, not in the second
    second = (await client.get(f"/api/audit?limit=2&cursor={first['meta']['next_cursor']}")).json()
    assert [e["id"] for e in first["data"] + second["data"]] == [e.id for e in reversed(saved)]


# ---------------------------------------------------------------------------
# Oldest first: order=oldest reads a range from its start
# ---------------------------------------------------------------------------


def _url_time(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _cursor(*items: object) -> str:
    """A cursor made by hand, encoded the way the endpoint encodes its own."""
    return base64.urlsafe_b64encode(json.dumps(list(items), separators=(",", ":")).encode()).decode().rstrip("=")


async def test_oldest_first_breaks_ties_by_id_and_pages_have_no_duplicates_or_gaps(client: AsyncClient):
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    times = [base + timedelta(minutes=5, microseconds=250_000), base + timedelta(seconds=1), base,
             base + timedelta(seconds=1), base, base + timedelta(seconds=1), base]
    # Saved in the opposite order to their ids, so a tie can only come out by id.
    ids = sorted((str(ULID()) for _ in times), reverse=True)
    saved = [await _entry(at=t, entry_id=i) for t, i in zip(times, ids)]
    expected = [e.id for e in sorted(saved, key=lambda e: (e.timestamp, e.id))]

    pages = await _pages(client, "limit=2&order=oldest")
    flat = [e["id"] for page in pages for e in page]
    assert flat == expected
    assert [len(p) for p in pages] == [2, 2, 2, 1]
    stamps = [datetime.fromisoformat(e["timestamp"]) for page in pages for e in page]
    assert stamps == sorted(stamps)


async def test_oldest_first_entries_written_between_pages_come_once_at_the_end(client: AsyncClient):
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    saved = [await _entry(at=old + timedelta(seconds=i)) for i in range(4)]
    first = (await client.get("/api/audit?limit=2&order=oldest")).json()
    late = await _entry()  # newer than everything: read last, once
    backdated = await _entry(at=old - timedelta(seconds=5))  # before the cursor: the read is past it

    ids = [e["id"] for e in first["data"]]
    cursor = first["meta"]["next_cursor"]
    while cursor:
        body = (await client.get(f"/api/audit?limit=2&order=oldest&cursor={cursor}")).json()
        ids += [e["id"] for e in body["data"]]
        cursor = body["meta"]["next_cursor"]
        assert len(ids) <= 10, "pagination did not end"
    assert ids == [*(e.id for e in saved), late.id]
    assert backdated.id not in ids


async def test_paging_either_way_reads_every_entry_once(client: AsyncClient):
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    saved = [await _entry(at=base + timedelta(seconds=i // 3)) for i in range(10)]  # ties in threes

    newest = [e["id"] for page in await _pages(client, "limit=4") for e in page]
    oldest = [e["id"] for page in await _pages(client, "limit=4&order=oldest") for e in page]
    assert sorted(newest) == sorted(e.id for e in saved) and len(newest) == len(set(newest)) == 10
    assert oldest == list(reversed(newest))
    assert [e["id"] for page in await _pages(client, "limit=4&order=newest") for e in page] == newest

    # Older callers' offset paging works in either order.
    for order, expected in (("oldest", oldest), ("newest", newest)):
        by_offset = []
        for offset in range(0, 10, 4):
            body = (await client.get(f"/api/audit?limit=4&offset={offset}&order={order}")).json()
            assert body["meta"]["has_more"] is (offset + 4 < 10)
            by_offset += [e["id"] for e in body["data"]]
        assert by_offset == expected


async def test_oldest_first_over_a_range_returns_the_first_entries_from_its_start(client: AsyncClient):
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    end = start + timedelta(minutes=6)
    await _entry(at=start - timedelta(seconds=1))  # before from
    inside = [await _entry(at=start + timedelta(minutes=i)) for i in range(6)]  # from is inclusive
    routine = await _entry(action_type="generate_slo_report", at=start + timedelta(minutes=2, seconds=30))
    await _entry(at=end)  # to is exclusive
    await _entry()  # now
    span = f"from={_url_time(start)}&to={_url_time(end)}"

    first = (await client.get(f"/api/audit?{span}&order=oldest&limit=3")).json()
    assert [e["id"] for e in first["data"]] == [e.id for e in inside[:3]]
    assert (first["meta"]["total"], first["meta"]["has_more"]) == (6, True)
    rest = (await client.get(f"/api/audit?{span}&order=oldest&limit=3&cursor={first['meta']['next_cursor']}")).json()
    assert [e["id"] for e in rest["data"]] == [e.id for e in inside[3:]]
    assert (rest["meta"]["has_more"], rest["meta"]["next_cursor"]) == (False, None)

    # Every other filter reads the same: routine entries take their place when asked for.
    assert await _ids(client, f"{span}&order=oldest&include_routine=true") == [
        *(e.id for e in inside[:3]), routine.id, *(e.id for e in inside[3:]),
    ]
    assert await _ids(client, f"{span}&order=oldest&action=generate_slo_report") == [routine.id]
    # From with no to: the first entries from the start, up to now.
    assert (await _ids(client, f"from={_url_time(start)}&order=oldest"))[:6] == [e.id for e in inside]
    # And newest first over the same range is as before: its last entries first.
    assert await _ids(client, span) == [e.id for e in reversed(inside)]


async def test_a_cursor_is_refused_in_the_other_order(client: AsyncClient):
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    saved = [await _entry(at=old + timedelta(seconds=i)) for i in range(3)]
    newest_cursor = (await client.get("/api/audit?limit=1")).json()["meta"]["next_cursor"]
    oldest_cursor = (await client.get("/api/audit?limit=1&order=oldest")).json()["meta"]["next_cursor"]

    for query, order in (
        (f"order=oldest&cursor={newest_cursor}", "oldest"),
        (f"cursor={oldest_cursor}", "newest"),
        (f"order=newest&cursor={oldest_cursor}", "newest"),
    ):
        resp = await client.get(f"/api/audit?limit=1&{query}")
        assert resp.status_code == 422, query
        assert resp.json()["detail"] == f"cursor is not one this endpoint returned for order={order}"

    # In its own order each carries on.
    after_oldest = (await client.get(f"/api/audit?limit=1&order=oldest&cursor={oldest_cursor}")).json()
    assert [e["id"] for e in after_oldest["data"]] == [saved[1].id]
    after_newest = (await client.get(f"/api/audit?limit=1&order=newest&cursor={newest_cursor}")).json()
    assert [e["id"] for e in after_newest["data"]] == [saved[1].id]


async def test_a_cursor_from_before_it_named_its_order_is_newest_firsts(client: AsyncClient):
    """A page held across an upgrade carries on: [timestamp, id] is a newest-first cursor."""
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    saved = [await _entry(at=old + timedelta(seconds=i)) for i in range(3)]
    before = _cursor(saved[2].timestamp.isoformat(), saved[2].id)

    assert await _ids(client, f"cursor={before}") == [saved[1].id, saved[0].id]
    assert (await client.get(f"/api/audit?order=oldest&cursor={before}")).status_code == 422


@pytest.mark.parametrize("query", [
    "order=asc",
    "order=OLDEST",
    "order=",
    f"cursor={_cursor('sideways', '2026-10-27T00:00:00+00:00', '01')}",
    f"cursor={_cursor('oldest', '2026-10-27T00:00:00+00:00')}",
    f"cursor={_cursor('oldest', '2026-10-27T00:00:00+00:00', '01', 'x')}",
    f"cursor={_cursor('oldest', 'yesterday', '01')}",
    f"cursor={_cursor(['oldest'], '2026-10-27T00:00:00+00:00', '01')}",
    f"order=oldest&offset=5&cursor={_cursor('oldest', '2026-10-27T00:00:00+00:00', '01')}",
    # Nested deeper than json reads (a RecursionError), and still short enough for a request line.
    pytest.param(
        "cursor=" + base64.urlsafe_b64encode(b"[" * 10_000).decode().rstrip("="), id="cursor-nested-10000-deep",
    ),
])
async def test_invalid_orders_and_cursors_are_422(client: AsyncClient, query: str):
    assert (await client.get(f"/api/audit?{query}")).status_code == 422


async def test_the_logger_and_the_store_page_oldest_first():
    """AuditLogger.page and storage take the order in the query, the recorded-only read's too."""
    base = datetime.now(timezone.utc) - timedelta(hours=1)
    saved = [await _entry(at=base + timedelta(seconds=i)) for i in range(5)]
    skipped = audit_logger.entry("slo-agent", "propose_slo", "Would propose", status="skipped").model_copy(
        update={"timestamp": base + timedelta(seconds=2, microseconds=500)},
    )
    await storage.save_audit_entry(skipped)
    assert skipped.outcome == RECORDED_ONLY_OUTCOME

    first = await audit_logger.page(AuditQuery(order="oldest"), limit=3)
    second = await audit_logger.page(AuditQuery(order="oldest"), limit=3, after=first.next_key)
    assert [e.id for e in first.entries + second.entries] == [
        saved[0].id, saved[1].id, saved[2].id, skipped.id, saved[3].id, saved[4].id,
    ]
    assert second.next_key is None

    not_skipped = AuditQuery(order="oldest", exclude_outcomes=(RECORDED_ONLY_OUTCOME,))
    first = await storage.query_audit_entries(not_skipped, limit=3)
    second = await storage.query_audit_entries(not_skipped, limit=3, after=first.next_key)
    assert [e.id for e in first.entries + second.entries] == [e.id for e in saved]
    # Newest first stays the default.
    assert [e.id for e in (await audit_logger.page(AuditQuery(), limit=2)).entries] == [saved[4].id, saved[3].id]


async def test_oldest_first_is_this_tenants_alone(client: AsyncClient):
    mine = [await _entry(at=datetime.now(timezone.utc) - timedelta(minutes=10 - i)) for i in range(3)]
    other_tenant = f"test_{uuid.uuid4().hex}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": other_tenant},
    ) as other:
        assert (await other.get("/api/audit?order=oldest&include_routine=true")).json()["data"] == []
        cursor = (await client.get("/api/audit?limit=1&order=oldest")).json()["meta"]["next_cursor"]
        assert (await other.get(f"/api/audit?order=oldest&cursor={cursor}")).json()["data"] == []
    assert await _ids(client, "order=oldest") == [e.id for e in mine]


async def test_viewers_and_their_api_keys_read_it_oldest_first(client: AsyncClient, as_role):
    viewer = await as_role(Role.VIEWER)
    old = datetime.now(timezone.utc) - timedelta(hours=1)
    saved = [await _entry(at=old + timedelta(seconds=i)) for i in range(2)]
    created = await client.post("/api/auth/api-keys", headers=viewer, json={"name": "k", "role": "viewer"})
    assert created.status_code == 201, created.text

    assert (await client.get("/api/audit?order=oldest")).status_code == 401
    for headers in (viewer, {"X-API-Key": created.json()["key"]}):
        resp = await client.get("/api/audit?order=oldest", headers=headers)
        assert resp.status_code == 200, resp.text
        assert [e["id"] for e in resp.json()["data"]] == [e.id for e in saved]


def _explain_sql(sql: str) -> str:
    return re.sub(r"\?", lambda _, n=iter(range(1, 99)): f"${next(n)}", sql)


@pytest.mark.parametrize(("query", "index"), [
    (AuditQuery(order="oldest"), "idx_audit_tenant_time"),
    (AuditQuery(
        order="oldest", exclude_action_types=("generate_slo_report",),
        start=datetime(2026, 10, 27, tzinfo=timezone.utc), end=datetime(2026, 10, 28, tzinfo=timezone.utc),
    ), "idx_audit_tenant_time"),
    (AuditQuery(order="oldest", exclude_outcomes=(RECORDED_ONLY_OUTCOME,)), "idx_audit_tenant_time_not_skipped"),
    # One SLO's entries are a filter on the rows the index reads, in its order, with or without a service-wide
    # SLO's operations' alerts (read ahead of the rows).
    (AuditQuery(
        order="oldest", slo_id="slo-payments",
        start=datetime(2026, 10, 27, tzinfo=timezone.utc), end=datetime(2026, 10, 28, tzinfo=timezone.utc),
    ), "idx_audit_tenant_time"),
    (AuditQuery(
        order="oldest", slo_id="slo-payments", operation_alerts=False,
        start=datetime(2026, 10, 27, tzinfo=timezone.utc), end=datetime(2026, 10, 28, tzinfo=timezone.utc),
    ), "idx_audit_tenant_time"),
])
async def test_oldest_first_reads_the_newest_first_indexes_backwards(_pg_storage, query: AuditQuery, index: str):
    """No index of its own: (tenant_id, timestamp DESC, id DESC) read backwards is oldest first,
    with nothing left to sort. Planner costs off that have nothing to do with this, sorting too:
    a tenant this small would be read and sorted, so only whether the index answers it in order.
    At volume the planner picks it on its own for a read with from/to (the chart drill-down's), and
    for an unbounded read when another tenant holds far more rows (600,000): 0.1 ms a page. An
    unbounded read over tenants of similar size takes idx_audit_ts and an incremental sort
    instead, as newest first does."""
    sql, params = _pg_storage._audit._page_sql(
        get_tenant_id(), query, limit=100, after=("2026-10-27T00:00:00+00:00", "01"),
    )
    async with _pg_storage._pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            if index == "idx_audit_tenant_time_not_skipped":
                # idx_audit_tenant_time has the same keys without the predicate, so the planner may take it at
                # about the same cost. Drop every other index but the primary key's for this one plan, rolled back.
                others = await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE tablename = 'audit_entries'"
                    " AND indexname <> 'idx_audit_tenant_time_not_skipped'"
                    " AND indexname NOT IN (SELECT conname FROM pg_constraint)"
                )
                for (name,) in others:
                    await conn.execute(f'DROP INDEX "{name}"')
            for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort", "enable_incremental_sort"):
                await conn.execute(f"SET LOCAL {setting} = off")
            plan = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {_explain_sql(sql)}", *params))
        finally:
            await tx.rollback()

    assert f"Index Scan Backward using {index} on audit_entries" in plan, plan
    assert "Sort" not in plan, plan


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


@pytest.fixture
async def mixed_log() -> dict[str, str]:
    """One entry per kind of thing the filters tell apart; returns their ids by name."""
    log = {}
    log["alert"] = (await audit_logger.log_action(
        "slo-agent", "burn_rate_alert", "Burn alert",
        input_data={"service": "checkout", "operation": "POST /pay"},
    )).id
    log["pending"] = (await audit_logger.log_action(
        "error-budget-agent", "enforce_deployment_freeze", "Freeze search",
        input_data={"service": "search"}, status="pending_approval",
    )).id
    log["denied"] = (await audit_logger.log_action(
        "error-budget-agent", "lift_deployment_freeze", "Lift checkout",
        input_data={"service_name": "checkout"}, status="denied",
    )).id
    log["failed"] = (await audit_logger.log_action(
        "slo-agent", "propose_slo", "Propose", input_data={"service": "search", "operation_name": "GET /q"},
        output_data={"result": "store unavailable"}, status="failed",
    )).id
    log["person"] = (await audit_logger.log_action(
        "user", "slo_target_edited", "Target changed", input_data={"slo_id": "s1"},
        person="sam", service="checkout", operation="POST /pay",
    )).id
    log["report"] = (await audit_logger.log_action(
        "slo-agent", "generate_slo_report", "SLO Compliance Report: 1/1",
    )).id
    return log


async def test_each_filter_alone(client: AsyncClient, mixed_log: dict[str, str]):
    ids = mixed_log
    assert set(await _ids(client, "agent=error-budget-agent")) == {ids["pending"], ids["denied"]}
    assert await _ids(client, "action=propose_slo") == [ids["failed"]]
    assert await _ids(client, "outcome=pending") == [ids["pending"]]
    assert await _ids(client, "outcome=denied") == [ids["denied"]]
    assert await _ids(client, "outcome=failed") == [ids["failed"]]
    assert set(await _ids(client, "outcome=executed")) == {ids["alert"], ids["person"]}
    assert set(await _ids(client, "service=checkout")) == {ids["alert"], ids["denied"], ids["person"]}
    assert await _ids(client, "actor=person") == [ids["person"]]
    assert set(await _ids(client, "actor=agent")) == {ids["alert"], ids["pending"], ids["denied"], ids["failed"]}


async def test_filters_combine(client: AsyncClient, mixed_log: dict[str, str]):
    ids = mixed_log
    assert await _ids(client, "service=checkout&actor=agent&outcome=executed") == [ids["alert"]]
    assert await _ids(client, "service=search&agent=slo-agent") == [ids["failed"]]
    assert await _ids(client, "agent=slo-agent&include_routine=true&action=generate_slo_report") == [ids["report"]]
    # Asking for a routine action by name shows it without include_routine.
    assert await _ids(client, "agent=slo-agent&action=generate_slo_report") == [ids["report"]]
    assert await _ids(client, "service=checkout&outcome=pending") == []
    resp = await client.get("/api/audit?service=checkout&actor=agent")
    assert resp.json()["meta"]["total"] == 2


async def test_routine_entries_are_hidden_unless_asked_for(client: AsyncClient, mixed_log: dict[str, str]):
    await audit_logger.log_action("error-budget-agent", "generate_budget_report", "Budget report")
    await audit_logger.log_action("slo-agent", "recheck_slo_proposals", "Re-checked 2 proposals")

    default = (await client.get("/api/audit")).json()
    assert {e["action_type"] for e in default["data"]}.isdisjoint(ROUTINE_ACTIONS)
    assert default["meta"]["total"] == 5
    assert not any(e["routine"] for e in default["data"])

    shown = (await client.get("/api/audit?include_routine=true")).json()
    routine = {e["action_type"] for e in shown["data"] if e["routine"]}
    assert routine == {"generate_slo_report", "generate_budget_report", "recheck_slo_proposals"}
    assert shown["meta"]["total"] == 8


async def test_a_query_can_name_several_action_types():
    """AuditQuery.action_types matches any of them (the Report reads both kinds of SLO edit at once)."""
    for action_type in ("slo_target_edited", "adjust_slo_target", "propose_slo"):
        await audit_logger.log_action("slo-agent", action_type, action_type)

    page = await storage.query_audit_entries(AuditQuery(action_types=("slo_target_edited", "adjust_slo_target")))

    assert sorted(e.action_type for e in page.entries) == ["adjust_slo_target", "slo_target_edited"]
    assert await storage.count_audit_entries(query=AuditQuery(action_types=("propose_slo",))) == 1


async def test_from_and_to_bound_the_range(client: AsyncClient):
    now = datetime.now(timezone.utc)
    recent = await _entry(at=now - timedelta(minutes=30))
    older = await _entry(at=now - timedelta(hours=3))
    oldest = await _entry(at=now - timedelta(days=10))

    assert await _ids(client, "from=now-1h") == [recent.id]
    assert await _ids(client, "to=now-1h") == [older.id, oldest.id]
    assert await _ids(client, "from=now-1d&to=now-1h") == [older.id]
    start = (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    assert await _ids(client, f"from={start}&to=now") == [recent.id, older.id]
    assert await _ids(client, "from=now-30d&service=nowhere") == []


@pytest.mark.parametrize("query", [
    "outcome=done",
    "actor=robot",
    "limit=0",
    "limit=201",
    "include_routine=maybe",
    "cursor=not-a-cursor",
    "cursor=WyJ4Il0",  # base64 of ["x"]
    "from=yesterday",
    "from=now-2x",
    "to=now%2B1h",
    "from=now-91d",
    "from=now-1h&to=now-2h",
    "to=2999-01-01T00:00:00Z",
    "cursor=WyIyMDI2LTEwLTI3VDAwOjAwOjAwKzAwOjAwIiwiMDEiXQ&offset=5",
])
async def test_invalid_values_are_422(client: AsyncClient, query: str):
    assert (await client.get(f"/api/audit?{query}")).status_code == 422


async def test_limit_bounds_are_accepted(client: AsyncClient):
    for limit in (1, 200):
        assert (await client.get(f"/api/audit?limit={limit}")).status_code == 200


# ---------------------------------------------------------------------------
# One SLO's entries: slo= keeps those that name it, or name no SLO
# ---------------------------------------------------------------------------

_SLO = "slo-payments"


async def test_slo_keeps_the_entries_that_name_it_and_those_that_name_none(client: AsyncClient):
    """An entry names the SLOs in its input as an SLO chart's drill-down reads them: slo_id when it's
    a string, and each slo_id that's a string in slos when that's a list. Any other shape names none."""
    shapes: dict[str, tuple[dict, bool]] = {
        "its slo_id": ({"slo_id": _SLO}, True),
        "in its slos": ({"slos": [{"slo_id": "slo-cart"}, {"slo_id": _SLO}]}, True),
        "another's slo_id, it in slos": ({"slo_id": "slo-cart", "slos": [{"slo_id": _SLO}]}, True),
        "another's slo_id": ({"slo_id": "slo-cart"}, False),
        "another in slos": ({"slos": [{"slo_id": "slo-cart"}, {"slo_id": "slo-search"}]}, False),
        "another's beside elements naming none": ({"slos": [{"slo_id": 7}, {"slo_id": "slo-cart"}]}, False),
        "an empty slo_id": ({"slo_id": ""}, False),
        "another's id, cased differently": ({"slo_id": _SLO.upper()}, False),
        "nothing": ({}, True),
        "a service alone": ({"service": "checkout"}, True),
        # Shapes that name no SLO: only a string is an id, and only a list holds SLOs.
        "slo_id a number": ({"slo_id": 7}, True),
        "slo_id null": ({"slo_id": None}, True),
        "slo_id a list": ({"slo_id": ["slo-cart"]}, True),
        "slo_id an object": ({"slo_id": {"slo_id": "slo-cart"}}, True),
        "slos an object": ({"slos": {"slo_id": "slo-cart"}}, True),
        "slos a string": ({"slos": "slo-cart"}, True),
        "slos empty": ({"slos": []}, True),
        "slos without slo_ids": (
            {"slos": ["slo-cart", 3, None, ["slo-cart"], {"id": "slo-cart"}, {"slo_id": 3}, {"slo_id": None}]}, True,
        ),
        "an slo_id deeper down": ({"budget": {"slo_id": "slo-cart"}}, True),
    }
    saved = {name: (await _entry(input_data=data)).id for name, (data, _) in shapes.items()}
    # Stored as something other than an object: the API reads its input as {}, which names none.
    not_an_object = {}
    for name, text in (("a list", json.dumps([{"slo_id": "slo-cart"}])), ("a string", json.dumps("slo-cart"))):
        not_an_object[name] = str(ULID())
        await storage.db.execute(
            """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, description, input_data, status, timestamp)
               VALUES (?, ?, 'slo-agent', 'burn_rate_alert', 'Burn', ?, 'executed', ?)""",
            (not_an_object[name], get_tenant_id(), text, datetime.now(timezone.utc).isoformat()),
        )
    every = {**saved, **not_an_object}
    by_id = {entry_id: name for name, entry_id in every.items()}

    resp = await client.get(f"/api/audit?slo={_SLO}&limit=200")
    assert resp.status_code == 200, resp.text
    listed = {by_id[e["id"]] for e in resp.json()["data"]}
    assert listed == {name for name, (_, kept) in shapes.items() if kept} | set(not_an_object)
    assert resp.json()["meta"]["total"] == len(listed)
    assert all(e["input_data"] == {} for e in resp.json()["data"] if by_id[e["id"]] in not_an_object)
    # The store reads it the same way, and counts it.
    page = await storage.query_audit_entries(AuditQuery(slo_id=_SLO), limit=200)
    assert {by_id[e.id] for e in page.entries} == listed
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=_SLO)) == len(listed)
    # Without it, every entry; with it left empty, the same.
    assert set(await _ids(client)) == set(every.values())
    assert set(await _ids(client, "slo=")) == set(every.values())


async def test_slo_pages_oldest_or_newest_first_with_the_cursor(client: AsyncClient):
    """The cursor carries on in the order of the entries kept: past a page's end, never into a row
    left out, and with a tie split across two pages."""
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    kept: list[AuditEntry] = []
    for i in range(12):
        at = base + timedelta(seconds=i // 2)  # in twos, so ties split across pages
        # Each kept entry has another SLO's around it, and every third names no SLO.
        await _entry(at=at, input_data={"slo_id": "slo-cart"})
        kept.append(await _entry(at=at, input_data={} if i % 3 == 0 else {"slos": [{"slo_id": _SLO}]}))
        await _entry(at=at, input_data={"slos": [{"slo_id": "slo-search"}]})
    oldest = [e.id for e in sorted(kept, key=lambda e: (e.timestamp, e.id))]

    pages = await _pages(client, f"slo={_SLO}&order=oldest&limit=5")
    assert [len(p) for p in pages] == [5, 5, 2]
    assert [e["id"] for page in pages for e in page] == oldest
    newest = [e["id"] for page in await _pages(client, f"slo={_SLO}&limit=5") for e in page]
    assert newest == list(reversed(oldest))
    # Every page counts the entries kept, not the ones read past.
    first = (await client.get(f"/api/audit?slo={_SLO}&order=oldest&limit=5")).json()
    second = (await client.get(f"/api/audit?slo={_SLO}&order=oldest&limit=5&cursor={first['meta']['next_cursor']}")).json()
    assert [(p["meta"]["total"], p["meta"]["has_more"]) for p in (first, second)] == [(12, True), (12, True)]
    # Offset paging, for older callers, keeps the same entries.
    by_offset = [i for offset in (0, 5, 10) for i in await _ids(client, f"slo={_SLO}&order=oldest&limit=5&offset={offset}")]
    assert by_offset == oldest


async def test_slo_with_a_service_and_a_range(client: AsyncClient):
    """What an SLO chart's drill-down reads: the service, from the selection's start, oldest first,
    and the SLO. Each filter still holds, and another tenant's entries naming it stay theirs."""
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    end = start + timedelta(minutes=75)
    named = {"service": "checkout", "slo_id": _SLO}
    await _entry(at=start - timedelta(seconds=1), input_data=named)  # before from
    inside = [
        await _entry(at=start, input_data=named),  # from is inclusive
        await _entry(at=start + timedelta(minutes=5), input_data={"service": "checkout"}),
        await _entry(at=start + timedelta(minutes=10), input_data={"service": "checkout", "slos": [{"slo_id": _SLO}]}),
    ]
    cart = await _entry(at=start + timedelta(minutes=6), input_data={"service": "checkout", "slo_id": "slo-cart"})
    await _entry(at=start + timedelta(minutes=7), input_data={"service": "search", "slo_id": _SLO})
    await _entry(at=start + timedelta(minutes=8), input_data={"service": "search"})
    routine = await _entry(at=start + timedelta(minutes=9), action_type="generate_slo_report", input_data=named)
    await _entry(at=end, input_data=named)  # to is exclusive
    span = f"service=checkout&from={_url_time(start)}&to={_url_time(end)}&order=oldest"

    body = (await client.get(f"/api/audit?{span}&slo={_SLO}&limit=101")).json()
    assert [e["id"] for e in body["data"]] == [e.id for e in inside]
    assert (body["meta"]["total"], body["meta"]["has_more"]) == (3, False)
    first = (await client.get(f"/api/audit?{span}&slo={_SLO}&limit=2")).json()
    assert [e["id"] for e in first["data"]] == [e.id for e in inside[:2]]
    assert first["meta"]["total"] == 3
    rest = await _ids(client, f"{span}&slo={_SLO}&cursor={first['meta']['next_cursor']}")
    assert rest == [inside[2].id]
    # Another SLO's chart reads its own and those naming none; the routine one when asked for.
    assert await _ids(client, f"{span}&slo=slo-cart") == [inside[1].id, cart.id]
    assert await _ids(client, f"{span}&slo={_SLO}&action=generate_slo_report") == [routine.id]
    assert await _ids(client, f"{span}&slo=slo-cart&action=generate_slo_report") == []

    other_tenant = f"test_{uuid.uuid4().hex}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": other_tenant},
    ) as other:
        assert (await other.get(f"/api/audit?slo={_SLO}&include_routine=true")).json()["meta"]["total"] == 0


# ---------------------------------------------------------------------------
# A service-wide SLO's entries take its operations' burn-rate alerts too
# ---------------------------------------------------------------------------

# The alert line of an availability SLO on POST /pay burning at 15x over the last hour, as burn_alert_line writes it.
_PAY_LINE = "POST /pay availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: page."


async def _slo(operation: str | None, *, service: str = "checkout", slo_type: SloType = SloType.AVAILABILITY) -> str:
    """An SLO of the current tenant's, on the operation (None: the whole service); returns its id."""
    slo = SloDefinition(
        id=str(ULID()), name=f"{operation or service} {slo_type.value}", service_name=service, operation_name=operation,
        slo_type=slo_type, target=0.995 if slo_type == SloType.AVAILABILITY else 300.0,
    )
    await storage.save_slo(slo)
    return slo.id


def _burning(
    slo_id: str, operation: str, *, service: str = "checkout", slo_type: str = "availability",
    hours: int = 1, rate: float = 15.0, left: float = 0.62, severity: str = "page",
) -> dict[str, object]:
    """One SLO's entry in a burn-rate alert, as the SLO agent decides it (_decide_burn_rate_alerts)."""
    return {
        "slo_id": slo_id, "slo_name": slo_id, "service": service, "operation": operation, "slo_type": slo_type,
        "burn_rate": rate, "budget_remaining": left, "severity": severity,
        "alert_window": {
            "long_window_hours": hours, "short_window_minutes": 5, "long_avg_burn_rate": rate, "short_avg_burn_rate": rate,
        },
        "projected_exhaustion_hours": None, "warming_up": False,
    }


async def _alert(
    *entries: dict[str, object], status: str = "executed", at: datetime | None = None, **row: object,
) -> AuditEntry:
    """A burn-rate alert's row as the SLO agent writes it, the worst SLO first: its fields, every SLO in slos, and
    its line. ``status`` and ``row`` say how it ended, as each writer records it."""
    entry = audit_logger.entry(
        "slo-agent", "burn_rate_alert", burn_alert_line(list(entries), str(entries[0]["severity"])),
        {**entries[0], "slos": list(entries)}, row.pop("output_data", None), status, **row,  # type: ignore[arg-type]
    )
    entry = entry.model_copy(update={"timestamp": at}) if at is not None else entry
    await storage.save_audit_entry(entry)
    return entry


async def _decision(alert: AuditEntry, verb: str, person: str, *, stored_as_agents: bool = False) -> AuditEntry:
    """A person's approval or rejection of an alert that asked, as approval.resolve writes it; ``stored_as_agents``:
    an approval from before a decision row was the person's own."""
    approved = verb == "Approved"
    return await audit_logger.log_action(
        "slo-agent", "burn_rate_alert", f"{verb} by {person}: {alert.description}",
        input_data=alert.input_data,
        output_data={
            "approval_id": str(ULID()), "comment": None,
            **({"run_logged": True, "execution_status": "executed", "execution_result": "raised"} if approved else {}),
        },
        status="approved" if approved else "rejected",
        person=None if stored_as_agents else person,
        approved_by=person if approved else None,
        outcome_detail=None if approved else f"Rejected by {person}",
    )


def _read(body: dict) -> list[tuple[str, str, str]]:
    """The rows as an SLO chart's drill-down lists them: how each ended, its label and its description."""
    return [(e["outcome"], e["action_label"], e["description"]) for e in body["data"]]


async def test_a_service_wide_slo_lists_its_operations_burn_rate_alerts(client: AsyncClient):
    """Every form of an operation SLO's alert comes in on its service's service-wide SLO: raised alone, also
    burning beside another of the service's SLOs, and named past the tenth (matched in slos, never in the words),
    only recorded, failed, refused, and asked; and one of an operation SLO since removed. Nothing else comes in."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    cart = await _slo("GET /cart")
    whole_latency = await _slo(None, slo_type=SloType.LATENCY)
    paying = _burning(pay, "POST /pay")
    # Ids of SLOs this tenant has none of: only the operation's SLO, past the tenth, brings the third in
    unheld = [_burning(str(ULID()), f"GET /item/{i}") for i in range(11)]
    forms = [
        ((paying,), {}),
        ((_burning(whole_latency, "", slo_type="latency", hours=6, rate=7.5, left=0.4, severity="ticket"), paying), {}),
        ((*unheld, paying), {}),
        ((paying,), {"status": RECORDED_ONLY_STATUS, "output_data": {"action_id": "a-4", "result": RECORDED_ONLY_RESULT}}),
        ((paying,), {"status": "failed", "output_data": {"result": ACTION_FAILED_MESSAGE}}),
        ((paying,), {"status": "denied"}),
        ((paying,), {"status": "pending_approval"}),
        ((_burning(cart, "GET /cart"),), {}),
    ]
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    saved = [await _alert(*entries, at=base + timedelta(minutes=i), **row) for i, (entries, row) in enumerate(forms)]
    assert (await client.delete(f"/api/slos/{cart}")).status_code == 200, "its slo_removed row names only it"
    await _entry(input_data={"service": "checkout", "slos": [{"slo_id": str(ULID())}]})  # an alert of an SLO not held

    body = (await client.get(f"/api/audit?service=checkout&slo={whole}&order=oldest&limit=101")).json()
    assert [e["id"] for e in body["data"]] == [e.id for e in saved]
    raised = ("executed", "Raised a burn-rate alert")
    assert _read(body) == [
        (*raised, _PAY_LINE),
        (*raised, "checkout latency is burning at 7.5× over the last 6 hours, with 40.0% of its budget left. "
                  "Severity: ticket. Also burning: POST /pay availability."),
        (*raised, "GET /item/0 availability is burning at 15× over the last hour, with 62.0% of its budget left. "
                  "Severity: page. Also burning: GET /item/1 availability, GET /item/2 availability, GET /item/3 "
                  "availability, GET /item/4 availability, GET /item/5 availability, GET /item/6 availability, "
                  "GET /item/7 availability, GET /item/8 availability, GET /item/9 availability and 2 more."),
        ("skipped", "Would have raised a burn-rate alert", _PAY_LINE),
        ("failed", "Tried to raise a burn-rate alert", _PAY_LINE),
        ("denied", "Tried to raise a burn-rate alert", _PAY_LINE),
        ("pending", "Asked to raise a burn-rate alert", _PAY_LINE),
        (*raised, "GET /cart availability is burning at 15× over the last hour, with 62.0% of its budget left. Severity: page."),
    ]
    assert (body["meta"]["total"], body["meta"]["has_more"]) == (8, False)
    # The store reads and counts them the same way; without them, the entries naming it or none, as before: none
    page = await storage.query_audit_entries(AuditQuery(slo_id=whole), limit=200)
    assert [e.id for e in page.entries] == [e.id for e in reversed(saved)]
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=whole)) == 8
    assert await _ids(client, f"slo={whole}&operation_alerts=false") == []
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=whole, operation_alerts=False)) == 0


async def _clear(*entries: dict[str, object], status: str = "executed", at: datetime | None = None, **row: object) -> AuditEntry:
    """The row of a clear of burn-rate alerts as the SLO agent writes it: the first SLO's fields, every SLO in slos."""
    slos = [
        {**{key: e[key] for key in ("slo_id", "slo_name", "service", "operation", "slo_type", "budget_remaining")},
         "reason": "stopped_firing", "severities": [{"severity": "critical", "fired_at": "2030-01-01T00:00:00+00:00"}]}
        for e in entries
    ]
    entry = audit_logger.entry(
        "slo-agent", "burn_rate_alert_cleared", burn_cleared_line(slos), {**slos[0], "slos": slos},
        row.pop("output_data", None), status, **row,  # type: ignore[arg-type]
    )
    entry = entry.model_copy(update={"timestamp": at}) if at is not None else entry
    await storage.save_audit_entry(entry)
    return entry


async def test_a_service_wide_slo_lists_its_operations_cleared_alerts_as_it_lists_the_alerts(client: AsyncClient):
    """An operation's alert and the clear that ended it both come in on the service-wide SLO, in every form the
    alert does; a person's decision on a clear doesn't, nor another service's. operation_alerts=false leaves the
    alert and the clear out."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    cart = await _slo("GET /cart")
    query = await _slo("GET /q", service="search")
    paying, base = _burning(pay, "POST /pay"), datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    listed = [
        await _alert(paying, at=base),
        await _clear(paying, at=base + timedelta(minutes=1)),
        await _clear(_burning(str(ULID()), "GET /gone"), _burning(cart, "GET /cart"), at=base + timedelta(minutes=2)),
        await _clear(paying, at=base + timedelta(minutes=3), status=RECORDED_ONLY_STATUS),
        await _clear(paying, at=base + timedelta(minutes=4), status="pending_approval"),
    ]
    await _clear(_burning(query, "GET /q", service="search"), at=base + timedelta(minutes=5))
    await _clear(
        paying, at=base + timedelta(minutes=6), status="rejected", output_data={"approval_id": str(ULID())}, person="kim",
    )
    own = await _clear(_burning(whole, ""), at=base + timedelta(minutes=7))

    body = (await client.get(f"/api/audit?slo={whole}&order=oldest")).json()
    assert [e["id"] for e in body["data"]] == [*(e.id for e in listed), own.id]
    assert [e["action_label"] for e in body["data"]][:2] == ["Raised a burn-rate alert", "Cleared a burn-rate alert"]
    assert body["meta"]["total"] == 6
    assert await _ids(client, f"slo={whole}&operation_alerts=false") == [own.id]
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=whole, operation_alerts=False)) == 1


async def test_a_persons_decision_on_an_operations_alert_stays_on_the_operations_chart(client: AsyncClient):
    """An approval or a rejection of an operation SLO's alert reads its label alone, which names no SLO, so it
    doesn't come in on the service-wide SLO: an approval stored as the agent's, from before, neither. The ask
    and the alert raised once approved do."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    asked = await _alert(_burning(pay, "POST /pay"), status="pending_approval", at=base)
    raised = await _alert(_burning(pay, "POST /pay"), at=base + timedelta(minutes=1))
    decided = [
        await _decision(asked, "Approved", "sam"),
        await _decision(asked, "Rejected", "kim"),
        await _decision(asked, "Approved", "sam", stored_as_agents=True),
    ]

    assert await _ids(client, f"slo={whole}") == [raised.id, asked.id]
    assert (await client.get(f"/api/audit?slo={whole}")).json()["meta"]["total"] == 2
    # On the operation's own chart, all of them, as before
    on_pay = (await client.get(f"/api/audit?slo={pay}&order=oldest")).json()
    assert [e["id"] for e in on_pay["data"]] == [asked.id, raised.id, *(e.id for e in decided)]
    assert [e["action_label"] for e in on_pay["data"]][2:] == [
        "Approved a request to raise a burn-rate alert",
        "Rejected a request to raise a burn-rate alert",
        "Approved a request to raise a burn-rate alert",
    ]


async def test_a_service_wide_slo_takes_only_its_own_services_operation_alerts(client: AsyncClient):
    """Another service's operation alerts stay out, with or without the service filter, and so does every other
    type naming one of its operations' SLOs: budget and risk warnings, a freeze. The rows naming it or none stay."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    search_query = await _slo("GET /q", service="search")
    await _slo(None, service="search")
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    kept = [
        await _alert(_burning(pay, "POST /pay"), at=base),
        await _entry(at=base + timedelta(minutes=1), action_type="enforce_deployment_freeze", input_data={"service": "checkout", "slo_id": whole}),
        await _entry(at=base + timedelta(minutes=2), action_type="note", input_data={"service": "checkout"}),
    ]
    await _alert(_burning(search_query, "GET /q", service="search"), at=base + timedelta(minutes=3))
    for minute, (action_type, input_data) in enumerate([
        ("budget_warning", {"service": "checkout", "zone": "orange", "severity": "high", "budget_remaining": 0.18, "slo_id": pay}),
        ("slo_risk_warning", {"service": "checkout", "operation": "POST /pay", "slo_id": pay, "slo_type": "availability"}),
        ("enforce_deployment_freeze", {"service": "checkout", "zone": "red", "slo_id": pay}),
        ("recommend_target_adjustment", {"service": "checkout", "operation": "POST /pay", "slo_id": pay}),
    ], start=4):
        await _entry(at=base + timedelta(minutes=minute), action_type=action_type, input_data=input_data)

    span = f"from={_url_time(base)}&to={_url_time(base + timedelta(minutes=10))}&order=oldest"
    assert await _ids(client, f"{span}&slo={whole}") == [e.id for e in kept]
    assert await _ids(client, f"{span}&slo={whole}&service=checkout") == [e.id for e in kept]
    assert (await client.get(f"/api/audit?{span}&slo={whole}")).json()["meta"]["total"] == 3


async def test_a_row_naming_the_service_wide_slo_and_its_operations_comes_once(client: AsyncClient):
    """An alert naming the service-wide SLO and two of its operations' SLOs is one row, listed and counted once,
    beside an alert naming one of those operations' alone."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    cart = await _slo("GET /cart")
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    both = await _alert(_burning(whole, ""), _burning(pay, "POST /pay"), _burning(cart, "GET /cart"), at=base)
    pay_alone = await _alert(_burning(pay, "POST /pay"), at=base + timedelta(minutes=1))

    body = (await client.get(f"/api/audit?slo={whole}&order=oldest&limit=101")).json()
    assert [e["id"] for e in body["data"]] == [both.id, pay_alone.id]
    assert body["meta"]["total"] == 2
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=whole)) == 2


async def test_a_service_wide_slos_operation_alerts_are_its_tenants_own(client: AsyncClient, isolated_test_tenant: str):
    """The operations' SLOs are read in the tenant: another tenant's rows never come in, nor a row naming another
    tenant's operation SLO on a service of the same name; and another tenant reading this SLO's id gets none of
    its own operations' alerts by it."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    other = f"test_{uuid.uuid4().hex}"
    set_tenant_id(other)
    try:
        their_pay = await _slo("POST /pay")
        their_whole = await _slo(None)
        theirs = await _alert(_burning(their_pay, "POST /pay"))
        await _alert(_burning(pay, "POST /pay"))  # names this tenant's SLO's id
    finally:
        set_tenant_id(isolated_test_tenant)
    mine = await _alert(_burning(pay, "POST /pay"))
    await _alert(_burning(their_pay, "POST /pay"))

    assert await _ids(client, f"slo={whole}") == [mine.id]
    assert await _ids(client, f"slo={their_whole}") == []
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": other},
    ) as them:
        assert [e["id"] for e in (await them.get(f"/api/audit?slo={their_whole}")).json()["data"]] == [theirs.id]
        assert (await them.get(f"/api/audit?slo={whole}")).json()["meta"]["total"] == 0


async def test_a_service_wide_slos_operation_alerts_count_toward_its_pages(client: AsyncClient):
    """The drill-down's read, oldest first from a span's start with one row more than it lists: an operation's
    alerts take their places among the rows naming the SLO or none, the 101st included, and in the total."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    listed: list[AuditEntry] = []
    for i in range(101):
        at = base + timedelta(seconds=10 * i)
        # Every third an operation's alert, the 101st too, with another SLO's row and a warning between them
        if i % 3 == 2 or i == 100:
            listed.append(await _alert(_burning(pay, "POST /pay"), at=at))
        else:
            named = {"service": "checkout"} if i % 2 else {"service": "checkout", "slo_id": whole}
            listed.append(await _entry(at=at, action_type="note", input_data=named))
        await _entry(at=at + timedelta(seconds=1), input_data={"service": "checkout", "slo_id": str(ULID())})
        await _entry(at=at + timedelta(seconds=2), action_type="budget_warning", input_data={"service": "checkout", "slo_id": pay})
    span = f"service=checkout&slo={whole}&from={_url_time(base)}&to={_url_time(base + timedelta(hours=1))}&order=oldest"

    full = (await client.get(f"/api/audit?{span}&limit=101")).json()
    assert [e["id"] for e in full["data"]] == [e.id for e in listed]
    first = (await client.get(f"/api/audit?{span}&limit=100")).json()
    assert [e["id"] for e in first["data"]] == [e.id for e in listed[:100]]
    assert (first["meta"]["total"], first["meta"]["has_more"]) == (101, True)
    rest = (await client.get(f"/api/audit?{span}&limit=100&cursor={first['meta']['next_cursor']}")).json()
    assert [(e["id"], e["action_label"]) for e in rest["data"]] == [(listed[100].id, "Raised a burn-rate alert")]
    assert sum(e["action_type"] == "burn_rate_alert" for e in full["data"]) == 34


async def test_an_operation_slos_entries_are_as_before(client: AsyncClient):
    """An operation SLO's chart gains nothing: not its service-wide SLO's rows, nor another operation's alerts.
    Its service-wide SLO's chart takes them both."""
    whole = await _slo(None)
    pay = await _slo("POST /pay")
    cart = await _slo("GET /cart")
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    whole_alert = await _alert(_burning(whole, ""), at=base)
    pay_alert = await _alert(_burning(pay, "POST /pay"), at=base + timedelta(minutes=1))
    cart_alert = await _alert(_burning(cart, "GET /cart"), at=base + timedelta(minutes=2))
    none = await _entry(at=base + timedelta(minutes=3), action_type="note", input_data={"service": "checkout"})
    both = await _alert(_burning(whole, ""), _burning(pay, "POST /pay"), at=base + timedelta(minutes=4))

    on_pay = [pay_alert.id, none.id, both.id]
    assert await _ids(client, f"slo={pay}&order=oldest") == on_pay
    assert await _ids(client, f"slo={pay}&order=oldest&operation_alerts=false") == on_pay
    assert await storage.count_audit_entries(query=AuditQuery(slo_id=pay)) == 3
    assert await _ids(client, f"slo={whole}&order=oldest") == [whole_alert.id, pay_alert.id, cart_alert.id, none.id, both.id]
    assert await _ids(client, f"slo={whole}&order=oldest&operation_alerts=false") == [whole_alert.id, none.id, both.id]


async def test_a_service_wide_slos_read_takes_its_operations_slos_once(_pg_storage):
    """Its operations' SLOs are read once, ahead of the rows (CTE operation_slos): inside the filter, Postgres
    costs that read once a row, and a 7-day count of 20,000 rows went past its JIT threshold."""
    query = AuditQuery(slo_id="slo-checkout", start=datetime(2026, 10, 27, tzinfo=timezone.utc))
    sql, params = _pg_storage._audit._page_sql(get_tenant_id(), query, limit=100)
    async with _pg_storage._pool.acquire() as conn:
        explained = "\n".join(r[0] for r in await conn.fetch(f"EXPLAIN {_explain_sql(sql)}", *params))
    assert "CTE operation_slos" in explained, explained


async def test_what_postgres_cant_read_as_json_is_replaced_when_written(client: AsyncClient):
    """Python's json writes NaN and the infinities, and escapes a NUL or half a surrogate pair: Postgres
    reads none of them as jsonb, so one such row in a range would fail the whole read with slo. A float
    value that isn't finite is written as null, and a NUL is dropped and half a pair is U+FFFD, in keys
    too. A float key that isn't finite is written as json wrote it ("Infinity"), which Postgres reads."""
    nan, inf = float("nan"), float("inf")
    entry = await audit_logger.log_action(
        "slo-agent", "burn_rate_alert", "Burn",
        input_data={
            "slos": [{"slo_id": _SLO, "burn_rate": nan, "windows": [inf, -inf, 14.4]}],
            "span\x00": {"name": "GET /pay\x00ments", "status": "half \ud800 pair", "\udc00": "\ud83d\ude00"},
            "exhausted_in": {inf: "never", -inf: nan},
        },
        output_data={"result": {"ratio": -inf, "note": "\x00"}, "seen": [nan, None, 0, "ok"],
                     "error": ValueError("bad\x00byte")},
    )
    other = await audit_logger.log_action("slo-agent", "burn_rate_alert", "Burn", input_data={"slo_id": "slo-cart"})
    expected_input = {
        "slos": [{"slo_id": _SLO, "burn_rate": None, "windows": [None, None, 14.4]}],
        "span": {"name": "GET /payments", "status": "half \ufffd pair", "\ufffd": "\U0001f600"},
        "exhausted_in": {"Infinity": "never", "-Infinity": None},
    }
    expected_output = {"result": {"ratio": None, "note": ""}, "seen": [None, None, 0, "ok"], "error": "badbyte"}

    async with storage.db.execute(
        "SELECT input_data::jsonb::text AS input_json, output_data::jsonb::text AS output_json"
        " FROM audit_entries WHERE id = ?",
        (entry.id,),
    ) as cur:
        row = await cur.fetchone()
    assert (json.loads(row["input_json"]), json.loads(row["output_json"])) == (expected_input, expected_output)
    # The read with slo, which casts every row in range, and the read without it.
    resp = await client.get(f"/api/audit?slo={_SLO}")
    assert resp.status_code == 200, resp.text
    assert [e["id"] for e in resp.json()["data"]] == [entry.id]
    assert resp.json()["meta"]["total"] == 1
    listed = {e["id"]: e for e in (await client.get("/api/audit")).json()["data"]}
    assert set(listed) == {entry.id, other.id}
    assert (listed[entry.id]["input_data"], listed[entry.id]["output_data"]) == (expected_input, expected_output)
    (stored,) = (await storage.query_audit_entries(AuditQuery(slo_id=_SLO))).entries
    assert (stored.input_data, stored.output_data) == (expected_input, expected_output)
    # The summary casts the output of each row it counts.
    summary = await client.get("/api/audit/summary")
    assert summary.status_code == 200, summary.text


async def test_everything_else_is_stored_as_it_was_written(client: AsyncClient):
    """Finite numbers, text without a NUL or half a pair, keys of every kind JSON takes (a float that isn't
    finite too: Postgres reads the "NaN" json writes for it), a list held twice and values it has no type
    for (written as their str) are stored as plain json.dumps wrote them."""
    nan, inf = float("nan"), float("inf")
    twice = [1, "a"]
    data = {
        "slo_id": _SLO, "count": 3, "wide": 2**70, "ratio": 0.999, "zero": -0.0, "tiny": 5e-324, "large": 1.7e308,
        "on": True, "note": None, "text": "é ✓ \U0001f600 \t\n\"\\", "pair": "\ud83d\ude00",
        "nested": [1, "a", [2.5, {"b": False}]], "kept": (1, 2), "at": datetime(2026, 11, 15, 9, 30),
        "keys": {7: "int", 1.5: "float", False: "bool", None: "null", nan: "nan", inf: "inf", -inf: "-inf"},
        "twice": [twice, {"again": twice}],
    }
    entry = await audit_logger.log_action("slo-agent", "burn_rate_alert", "Burn", input_data=data, output_data=data)
    async with storage.db.execute("SELECT input_data, output_data FROM audit_entries WHERE id = ?", (entry.id,)) as cur:
        row = await cur.fetchone()
    assert (row["input_data"], row["output_data"]) == (json.dumps(data, default=str),) * 2


async def test_nesting_json_writes_is_stored_however_deep(client: AsyncClient):
    """The data is walked with a stack: nesting deeper than Python's recursion limit (1,000), which json.dumps
    writes (to about 10,000 on 3.12), is stored as it wrote it, a NaN at the bottom as null."""
    depth = 5_000
    deep: object = float("nan")
    for _ in range(depth):
        deep = [deep]
    entry = await audit_logger.log_action("slo-agent", "burn_rate_alert", "Burn", input_data={"slo_id": _SLO, "deep": deep})
    async with storage.db.execute(
        "SELECT input_data, jsonb_typeof(input_data::jsonb -> 'deep') AS deep FROM audit_entries WHERE id = ?", (entry.id,),
    ) as cur:
        row = await cur.fetchone()
    assert row["input_data"] == f'{{"slo_id": "{_SLO}", "deep": {"[" * depth}null{"]" * depth}}}'
    assert row["deep"] == "array"


async def test_data_holding_itself_is_refused_as_json_refuses_it(client: AsyncClient):
    """A list inside itself can't be written: the write fails with json's own error, as it always did, and
    stores nothing. The walk copies each list once, so it ends."""
    looped: list[object] = [_SLO]
    looped.append(looped)
    with pytest.raises(ValueError, match="Circular reference detected"):
        await audit_logger.log_action("slo-agent", "burn_rate_alert", "Burn", input_data={"slos": looped})
    assert await storage.count_audit_entries() == 0


# ---------------------------------------------------------------------------
# Who acted, and what it's called
# ---------------------------------------------------------------------------


async def test_agents_read_as_their_display_names(client: AsyncClient, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    monkeypatch.setitem(agent_registry._agents, "error-budget-agent", ErrorBudgetAgent())
    await audit_logger.log_action("slo-agent", "propose_slo", "Proposed", input_data={"service": "checkout"})
    await audit_logger.log_action("error-budget-agent", "budget_warning", "Warned")
    await audit_logger.log_action("responder-agent", "open_ticket", "Opened a ticket")

    entries = {e["agent_id"]: e for e in (await client.get("/api/audit")).json()["data"]}
    slo = entries["slo-agent"]
    assert (slo["actor_kind"], slo["actor"], slo["actor_label"]) == ("agent", "slo-agent", "SLO agent")
    assert slo["action_label"] == "Proposed an SLO"
    assert entries["error-budget-agent"]["actor_label"] == "Error Budget agent"
    assert entries["error-budget-agent"]["action_label"] == "Raised a budget warning"
    # Not registered here: its id's words, and an unlabelled type reads as its words.
    assert entries["responder-agent"]["actor_label"] == "Responder agent"
    assert entries["responder-agent"]["action_label"] == "Open ticket"


async def test_a_person_reads_as_their_username(client: AsyncClient):
    await audit_logger.log_action(
        "error-budget-agent", "enforce_deployment_freeze", "Manual freeze: search by sam@example.com",
        input_data={"note": None}, person="sam@example.com", service="search",
    )
    [entry] = (await client.get("/api/audit?actor=person")).json()["data"]
    assert entry["actor_kind"] == "person"
    assert entry["actor"] == entry["actor_label"] == "sam@example.com"
    assert entry["agent_id"] == "error-budget-agent"
    assert entry["action_label"] == "Recorded a freeze"
    assert entry["service"] == "search"


async def test_the_api_records_people_as_the_actor(client: AsyncClient):
    """A manual freeze and an agent setting change through the API are the signed-in person's."""
    assert (await client.post("/api/error-budget/services/search/freeze", json={"note": "release"})).status_code == 200
    entries = (await client.get("/api/audit?actor=person")).json()["data"]
    [freeze] = [e for e in entries if e["action_type"] == "enforce_deployment_freeze"]
    assert (freeze["actor"], freeze["actor_label"], freeze["service"]) == ("admin", "admin", "search")
    assert freeze["outcome"] == "executed"


async def test_slo_decisions_through_the_api_are_the_persons(client: AsyncClient, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    proposals = []
    for operation in ("POST /pay", "GET /cart", "GET /items"):
        proposal = SloProposal(
            id=str(ULID()), agent_id="slo-agent", service_name="checkout", operation_name=operation,
            slo_type=SloType.LATENCY, proposed_target=250.0, reasoning="baseline + headroom",
            observed_baseline=200.0, headroom_pct=20.0,
        )
        await storage.save_slo_proposal(proposal)
        proposals.append(proposal)
    accept, snooze, dismiss = proposals

    slo_id = (await client.post(f"/api/slos/proposals/{accept.id}/accept")).json()["data"]["id"]
    await client.post(f"/api/slos/proposals/{snooze.id}/reject", json={"reason": "snoozed_7d"})
    await client.post(f"/api/slos/proposals/{dismiss.id}/reject", json={"reason": "permanent_skip"})
    resp = await client.patch(f"/api/slos/{slo_id}", json={"target": 300.0, "reason": "loosen"})
    assert resp.status_code == 200, resp.text

    entries = (await client.get("/api/audit?actor=person&service=checkout")).json()["data"]
    assert [(e["action_label"], e["operation"]) for e in entries] == [
        ("Changed an SLO target", "POST /pay"),
        ("Dismissed an SLO proposal", "GET /items"),
        ("Snoozed an SLO proposal", "GET /cart"),
        ("Accepted an SLO proposal", "POST /pay"),
    ]
    assert {(e["actor"], e["actor_label"]) for e in entries} == {("admin", "admin")}
    # A person's decision about the SLO agent's proposal is found under that agent too.
    assert len(await _ids(client, "agent=slo-agent&actor=person")) == 3


async def test_snooze_and_dismiss_endpoints_are_recorded_as_the_persons(client: AsyncClient, monkeypatch):
    monkeypatch.setitem(agent_registry._agents, "slo-agent", SloAgent())
    proposals = []
    for operation in ("GET /cart", "GET /items"):
        proposal = SloProposal(
            id=str(ULID()), agent_id="slo-agent", service_name="basket", operation_name=operation,
            slo_type=SloType.LATENCY, proposed_target=250.0, reasoning="baseline + headroom",
            observed_baseline=200.0, headroom_pct=20.0,
        )
        await storage.save_slo_proposal(proposal)
        proposals.append(proposal)
    snooze, dismiss = proposals

    assert (await client.post(f"/api/slos/proposals/{snooze.id}/snooze", json={"days": 3})).status_code == 200
    assert (await client.post(f"/api/slos/proposals/{dismiss.id}/dismiss")).status_code == 200

    entries = (await client.get("/api/audit?actor=person&service=basket")).json()["data"]
    assert [(e["action_label"], e["operation"], e["actor"]) for e in entries] == [
        ("Dismissed an SLO proposal", "GET /items", "admin"),
        ("Snoozed an SLO proposal", "GET /cart", "admin"),
    ]
    assert entries[1]["input_data"]["days"] == 3


async def test_outcomes_and_details(client: AsyncClient):
    await audit_logger.log_action("slo-agent", "propose_slo", "Ask", status="pending_approval")
    await audit_logger.log_action(
        "error-budget-agent", "enforce_deployment_freeze", "Approved by sam: Freeze search",
        output_data={"execution_status": "executed"}, status="approved", approved_by="sam",
    )
    await audit_logger.log_action(
        "error-budget-agent", "lift_deployment_freeze", "Approved by sam: Lift",
        output_data={"execution_status": "failed", "execution_result": "freeze not found"},
        status="approved", approved_by="sam",
    )
    await audit_logger.log_action(
        "error-budget-agent", "enforce_deployment_freeze", "Rejected by kim: Freeze", status="rejected",
        outcome_detail="Rejected by kim",
    )
    by_desc = {e["description"]: e for e in (await client.get("/api/audit")).json()["data"]}
    assert (by_desc["Ask"]["outcome"], by_desc["Ask"]["outcome_detail"]) == ("pending", "Waiting for approval")
    approved = by_desc["Approved by sam: Freeze search"]
    assert (approved["outcome"], approved["approved_by"], approved["outcome_detail"]) == (
        "executed", "sam", "Approved by sam",
    )
    failed = by_desc["Approved by sam: Lift"]
    assert (failed["outcome"], failed["outcome_detail"]) == ("failed", "freeze not found")
    rejected = by_desc["Rejected by kim: Freeze"]
    assert (rejected["outcome"], rejected["outcome_detail"], rejected["approved_by"]) == (
        "denied", "Rejected by kim", None,
    )


def test_agent_display_names_come_from_the_agents_metadata():
    assert agent_display_name(SloAgent().name) == "SLO agent"
    assert agent_display_name(ErrorBudgetAgent().name) == "Error Budget agent"
    assert agent_display_name("Payments watcher") == "Payments watcher"


def _literals(expr: ast.expr, constants: dict[str, str] | None = None) -> set[str]:
    """The action types an expression can name: "x", a module's NAME = "x", "x" if c else "y",
    str(...), and the default in .get("action_type", "x")."""
    constants = constants or {}
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.Name) and expr.id in constants:
        return {constants[expr.id]}
    if isinstance(expr, ast.IfExp):
        return _literals(expr.body, constants) | _literals(expr.orelse, constants)
    if isinstance(expr, ast.Call):
        name = expr.func.attr if isinstance(expr.func, ast.Attribute) else getattr(expr.func, "id", "")
        if name == "str" and expr.args:
            return _literals(expr.args[0], constants)
        if name == "get" and len(expr.args) == 2:
            return _literals(expr.args[1], constants)
    return set()


def _string_constants(tree: ast.Module) -> dict[str, str]:
    """A module's own NAME = "x" (and NAME: str = "x") at its top level."""
    found: dict[str, str] = {}
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        value = getattr(node, "value", None)
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            found.update({t.id: value.value for t in targets if isinstance(t, ast.Name)})
    return found


# Calls whose first argument is the action type (platform/actions.py)
_TYPE_FIRST = {"execute_or_propose"}


def _recorded_action_types() -> set[str]:
    """Every action type the core writes literally: action_type= arguments (not the
    agents' cycle log) and custom-agent rule templates ({"action_type": ...})."""
    found: set[str] = set()
    package = BACKEND / "agenttel_server"
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text())
        constants = _string_constants(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "_emit_log":
                    continue  # an agent's cycle log (observe, reason, ...), not the audit log
                if name in _TYPE_FIRST and node.args:
                    found |= _literals(node.args[0], constants)
                for kw in node.keywords:
                    if kw.arg == "action_type":
                        found |= _literals(kw.value, constants)
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "action_type" and value is not None:
                        found |= _literals(value, constants)
    return found


def test_every_action_type_the_core_records_has_a_label():
    recorded = _recorded_action_types()
    assert {
        "propose_slo", "burn_rate_alert", "slo_target_edited", "accept_slo_proposal",
        "dismiss_slo_proposal", "custom_alert", "cardinality_warning", "call_external_tool",
    } <= recorded
    missing = sorted(recorded - ACTION_LABELS.keys())
    assert not missing, f"add plain-verb labels to platform/audit_labels.py for: {missing}"
    assert ACTION_LABELS.keys() >= ROUTINE_ACTIONS
    for label in ACTION_LABELS.values():
        assert label[0].isupper() and not label.endswith(".")


# Every label as done, and the plain form its rows read from when asked, decided or tried.
PLAIN_FORM_OF_LABEL = {
    "Proposed an SLO": "propose an SLO",
    "Skipped proposing an SLO": "skip proposing an SLO",
    "Closed a freeze request": "close a freeze request",
    "Created an SLO": "create an SLO",
    "Changed an SLO target": "change an SLO target",
    "Raised a burn-rate alert": "raise a burn-rate alert",
    "Cleared a burn-rate alert": "clear a burn-rate alert",
    "Warned that an SLO is at risk": "warn that an SLO is at risk",
    "Recommended a new SLO target": "recommend a new SLO target",
    "Wrote the SLO report": "write the SLO report",
    "Re-checked SLO proposals": "re-check SLO proposals",
    "Raised a budget warning": "raise a budget warning",
    "Recorded a freeze": "record a freeze",
    "Lifted a freeze": "lift a freeze",
    "Overrode a freeze": "override a freeze",
    "Recommended moving error budget": "recommend moving error budget",
    "Wrote the budget report": "write the budget report",
    "Raised an alert": "raise an alert",
    "Alerted on-call": "alert on-call",
    "Removed an SLO": "remove an SLO",
    "Added a correction window": "add a correction window",
    "Removed a correction": "remove a correction",
    "Accepted an SLO proposal": "accept an SLO proposal",
    "Dismissed an SLO proposal": "dismiss an SLO proposal",
    "Snoozed an SLO proposal": "snooze an SLO proposal",
    "Brought back an SLO proposal": "bring back an SLO proposal",
    "Changed an agent's settings": "change an agent's settings",
    "Added a notification channel": "add a notification channel",
    "Changed a notification channel": "change a notification channel",
    "Removed a notification channel": "remove a notification channel",
    "Tested a notification channel": "test a notification channel",
    "Warned about too many operations": "warn about too many operations",
    # And two more, in the same pattern.
    "Closed a request to lift a freeze": "close a request to lift a freeze",
    "Measured an incident's budget impact": "measure an incident's budget impact",
    "Called an external tool": "call an external tool",
    "Closed a request to call an external tool": "close a request to call an external tool",
    "Marked an approved action's outcome unknown": "mark an approved action's outcome unknown",
}


def test_every_label_has_its_plain_form_written_out():
    assert PLAIN_FORMS.keys() == ACTION_LABELS.keys()
    for action_type, label in ACTION_LABELS.items():
        assert PLAIN_FORMS[action_type] == PLAIN_FORM_OF_LABEL[label], action_type
    assert set(PLAIN_FORM_OF_LABEL) == set(ACTION_LABELS.values())
    for words in PLAIN_FORMS.values():
        assert words == words.strip() and words[0].islower() and not words.endswith(".")


def test_plugins_label_their_own_actions_but_not_the_cores(monkeypatch):
    monkeypatch.setattr(audit_labels, "_plugin_labels", {})
    monkeypatch.setattr(audit_labels, "_plugin_plain", {})
    monkeypatch.setattr(audit_labels, "_plugin_routine", set())
    audit_labels.register_action_labels(
        {"open_ticket": "Opened a ticket", "propose_slo": "Something else", "nightly_digest": "Wrote the digest"},
        plain={"open_ticket": "open a ticket", "propose_slo": "do something else"},
        routine=["nightly_digest"],
    )
    assert action_label("open_ticket") == "Opened a ticket"
    assert action_label("propose_slo") == "Proposed an SLO"
    assert audit_labels.is_routine("nightly_digest")
    assert "nightly_digest" in audit_labels.routine_action_types()
    assert action_label("rotate_keys") == "Rotate keys"
    assert plain_form("open_ticket") == "open a ticket"
    assert plain_form("propose_slo") == "propose an SLO"
    assert plain_form("nightly_digest") is None  # labelled, with no plain form given
    assert plain_form("rotate_keys") is None


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------


async def test_tenants_see_only_their_own_entries(client: AsyncClient):
    mine = [await _entry(input_data={"service": "checkout"}) for _ in range(3)]
    other_tenant = f"test_{uuid.uuid4().hex}"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": other_tenant},
    ) as other:
        assert (await other.get("/api/audit?include_routine=true")).json()["data"] == []
        assert (await other.get("/api/audit?service=checkout")).json()["meta"]["total"] == 0
        # A cursor from this tenant's page reads nothing of this tenant's in the other.
        cursor = (await client.get("/api/audit?limit=1")).json()["meta"]["next_cursor"]
        assert (await other.get(f"/api/audit?cursor={cursor}")).json()["data"] == []
    assert set(await _ids(client)) == {e.id for e in mine}


# ---------------------------------------------------------------------------
# Rows written before the audit facts existed
# ---------------------------------------------------------------------------


async def _old_row(
    *, agent_id: str, action_type: str, description: str, input_data: dict, status: str = "executed",
    output_data: dict | None = None,
) -> str:
    entry_id = str(ULID())
    await storage.db.execute(
        """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, description,
               input_data, output_data, status, timestamp)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (entry_id, get_tenant_id(), agent_id, action_type, description, json.dumps(input_data),
         json.dumps(output_data or {}), status, datetime.now(timezone.utc).isoformat()),
    )
    return entry_id


async def test_old_rows_get_service_operation_and_actor_from_their_data(client: AsyncClient, _pg_storage):
    alert = await _old_row(
        agent_id="slo-agent", action_type="burn_rate_alert", description="Burn",
        input_data={"service_name": "checkout", "operation_name": "POST /pay"},
    )
    freeze = await _old_row(
        agent_id="error-budget-agent", action_type="enforce_deployment_freeze",
        description="Manual freeze: search by sam", input_data={"note": None},
    )
    edit = await _old_row(
        agent_id="user", action_type="slo_target_edited", description="SLO x target changed",
        input_data={"slo_id": "s1"},
    )
    approved = await _old_row(
        agent_id="slo-agent", action_type="propose_slo", description="Approved by kim: Propose",
        input_data={"service": "cart", "operation": "GET /cart"}, status="approved",
        output_data={"execution_status": "executed"},
    )

    # Read before the bootstrap filled them: derived from the row.
    entries = {e["id"]: e for e in (await client.get("/api/audit")).json()["data"]}
    assert (entries[alert]["service"], entries[alert]["operation"]) == ("checkout", "POST /pay")
    assert entries[alert]["actor_kind"] == "agent"
    assert (entries[freeze]["actor_kind"], entries[freeze]["actor"], entries[freeze]["service"]) == (
        "person", "sam", "search",
    )
    assert (entries[edit]["actor_kind"], entries[edit]["actor_label"]) == ("person", "Someone")
    assert (entries[approved]["approved_by"], entries[approved]["outcome"]) == ("kim", "executed")

    # The bootstrap fills the columns once, so the filters find them too.
    await _pg_storage.backfill_audit_facts()
    async with storage.db.execute(
        "SELECT id, actor_kind, actor, service, operation, outcome FROM audit_entries WHERE id = ANY(?::text[])",
        ([alert, freeze, edit, approved],),
    ) as cur:
        stored = {r["id"]: tuple(r)[1:] for r in await cur.fetchall()}
    assert stored[alert] == ("agent", "slo-agent", "checkout", "POST /pay", "executed")
    assert stored[freeze] == ("person", "sam", "search", None, "executed")
    assert await _ids(client, "service=checkout") == [alert]
    assert set(await _ids(client, "actor=person")) == {freeze, edit}


# ---------------------------------------------------------------------------
# Existing callers
# ---------------------------------------------------------------------------


async def test_older_callers_keep_their_fields_and_params(client: AsyncClient):
    for i in range(4):
        await audit_logger.log_action("agent-1", "test", f"action {i}", input_data={"i": i})
    await audit_logger.log_action("agent-2", "test", "other")

    body = (await client.get("/api/audit?agent=agent-1&limit=2&offset=2")).json()
    assert body["meta"]["total"] == 4
    assert (body["meta"]["offset"], body["meta"]["has_more"]) == (2, False)
    assert [e["description"] for e in body["data"]] == ["action 1", "action 0"]
    for field in ("id", "agent_id", "action_type", "description", "input_data", "output_data",
                  "status", "duration_ms", "timestamp"):
        assert field in body["data"][0]
    assert body["data"][0]["input_data"] == {"i": 1}
