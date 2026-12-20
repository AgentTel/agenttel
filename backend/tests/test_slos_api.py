"""Tests for the paginated, batched ``GET /api/slos`` endpoint.

Covers what the rewrite needs to get right:
- LEFT JOIN to slo_budgets — response carries burn_rate / budget_remaining
- Default sort = burn_rate DESC NULLS LAST so degraded SLOs surface on page 1
- Search filter applied server-side (both list AND count) so meta.total stays accurate
- X-Total-Count header set to filtered total
- Pagination: limit/offset slice correctly and meta.has_more is honest

Uses the autouse fixtures from conftest.py (isolated tenant per test).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType

pytestmark = pytest.mark.asyncio


def _svc(name: str) -> Service:
    return Service(
        name=name,
        tier="standard",
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )


def _slo(name: str, service: str, slo_type: SloType = SloType.LATENCY) -> SloDefinition:
    return SloDefinition(
        id=str(ULID()),
        name=name,
        service_name=service,
        slo_type=slo_type,
        target=100.0 if slo_type == SloType.LATENCY else 0.999,
    )


async def _seed(num: int, service: str = "test-svc") -> list[SloDefinition]:
    await storage.save_service(_svc(service))
    slos = [_slo(f"slo-{i}", service) for i in range(num)]
    for s in slos:
        await storage.save_slo(s)
    return slos


async def _set_budget(
    slo_id: str, burn_rate: float, budget_remaining: float = 0.5, *, warming_up: bool = False,
) -> None:
    await storage.save_slo_budget(
        SloBudget(
            slo_id=slo_id,
            budget_remaining=budget_remaining,
            burn_rate=burn_rate,
            budget_minutes_remaining=10.0,
            warming_up=warming_up,
        )
    )


class TestSloListBatched:
    """The /api/slos endpoint returns SLOs with budgets joined in one query."""

    async def test_response_includes_budget_fields(self, client: AsyncClient):
        slos = await _seed(2)
        await _set_budget(slos[0].id, burn_rate=14.4, budget_remaining=0.1)

        resp = await client.get("/api/slos")
        assert resp.status_code == 200
        body = resp.json()
        # Every row has the new optional budget fields (set or None).
        for row in body["data"]:
            assert "burn_rate" in row
            assert "budget_remaining" in row

        # The SLO with a budget should show the joined values.
        with_budget = next(r for r in body["data"] if r["id"] == slos[0].id)
        assert with_budget["burn_rate"] == 14.4
        assert with_budget["budget_remaining"] == 0.1

    async def test_default_sort_is_burn_rate_desc(self, client: AsyncClient):
        """Without ?sort_by, hottest SLOs land on page 1 — the core bug this fixes."""
        slos = await _seed(3)
        await _set_budget(slos[0].id, burn_rate=2.0)
        await _set_budget(slos[1].id, burn_rate=14.4)  # hottest
        await _set_budget(slos[2].id, burn_rate=0.5)

        resp = await client.get("/api/slos")
        body = resp.json()
        ids_in_order = [r["id"] for r in body["data"]]
        # Top of the list = highest burn_rate
        assert ids_in_order[0] == slos[1].id
        assert ids_in_order[1] == slos[0].id

    async def test_slos_without_budgets_sort_last_under_desc(self, client: AsyncClient):
        """NULLS LAST: a brand-new SLO (no budget yet) must not pollute page 1."""
        slos = await _seed(3)
        await _set_budget(slos[0].id, burn_rate=5.0)
        # slos[1] and slos[2] have no budget rows at all

        resp = await client.get("/api/slos?sort_by=burn_rate&sort_order=desc")
        body = resp.json()
        ids_in_order = [r["id"] for r in body["data"]]
        assert ids_in_order[0] == slos[0].id  # the one with a budget is first
        # Other two appear after (order between them is stable but unimportant here)
        assert set(ids_in_order[1:]) == {slos[1].id, slos[2].id}

    async def test_x_total_count_header_set(self, client: AsyncClient):
        await _seed(5)
        resp = await client.get("/api/slos?limit=2")
        assert resp.status_code == 200
        assert resp.headers.get("X-Total-Count") == "5"


class TestSloListPagination:
    """limit/offset slice correctly and meta.total reflects the filtered total."""

    async def test_meta_total_matches_x_total_count(self, client: AsyncClient):
        await _seed(7)
        resp = await client.get("/api/slos?limit=3&offset=2")
        body = resp.json()
        assert body["meta"]["total"] == 7
        assert body["meta"]["limit"] == 3
        assert body["meta"]["offset"] == 2
        assert body["meta"]["has_more"] is True
        assert len(body["data"]) == 3
        assert resp.headers.get("X-Total-Count") == "7"

    async def test_has_more_false_on_last_page(self, client: AsyncClient):
        await _seed(5)
        resp = await client.get("/api/slos?limit=3&offset=3")
        body = resp.json()
        assert body["meta"]["has_more"] is False
        assert len(body["data"]) == 2


class TestSloSearchServerSide:
    """Search filter is applied in the SQL, so count() and the row list agree."""

    async def test_search_filters_by_name(self, client: AsyncClient):
        await _seed(0)  # ensure service exists
        await storage.save_service(_svc("payments-service"))
        await storage.save_slo(_slo("payment-availability", "payments-service"))
        await storage.save_slo(_slo("checkout-latency", "checkout-service"))
        await storage.save_service(_svc("checkout-service"))

        resp = await client.get("/api/slos?search=payment")
        body = resp.json()
        assert body["meta"]["total"] == 1  # count_slos applies search
        assert len(body["data"]) == 1
        assert body["data"][0]["name"] == "payment-availability"
        assert resp.headers.get("X-Total-Count") == "1"

    async def test_search_filters_by_service_name(self, client: AsyncClient):
        await storage.save_service(_svc("billing-service"))
        await storage.save_slo(_slo("any-name", "billing-service"))
        await storage.save_service(_svc("checkout-service"))
        await storage.save_slo(_slo("another-name", "checkout-service"))

        resp = await client.get("/api/slos?search=billing")
        body = resp.json()
        assert body["meta"]["total"] == 1
        assert body["data"][0]["service_name"] == "billing-service"

    @pytest.mark.parametrize(("search", "found"), [
        ("a_b", ["a_b latency"]), ("100%", ["100% of carts"]), ("c\\d", ["c\\d latency"]),
    ])
    async def test_search_takes_wildcards_as_text(self, client: AsyncClient, search: str, found: list[str]):
        for name in ("a_b latency", "axb latency", "100% of carts", "100 carts", "c\\d latency", "cd latency"):
            await storage.save_slo(_slo(name, "shop"))

        body = (await client.get("/api/slos", params={"search": search})).json()
        assert ([row["name"] for row in body["data"]], body["meta"]["total"]) == (found, len(found))

    async def test_search_pagination_math_holds_under_filter(self, client: AsyncClient):
        """The pre-fix bug: count_slos ignored search, so meta.total was wrong.

        After this fix, count and list both apply search, so meta.total == row count
        for the filtered set.
        """
        await storage.save_service(_svc("alpha-svc"))
        await storage.save_service(_svc("beta-svc"))
        for i in range(5):
            await storage.save_slo(_slo(f"alpha-slo-{i}", "alpha-svc"))
        for i in range(3):
            await storage.save_slo(_slo(f"beta-slo-{i}", "beta-svc"))

        resp = await client.get("/api/slos?search=alpha&limit=10")
        body = resp.json()
        assert body["meta"]["total"] == 5
        assert len(body["data"]) == 5


class TestSloListGlobalSummary:
    """`summary` block carries global aggregate counts across the FILTERED set.

    Regression for the dashboard-stats bug where the UI was counting the
    current page only — stats flickered every time the user paginated.
    """

    async def test_summary_counts_global_across_pages(self, client: AsyncClient):
        await storage.save_service(_svc("svc-x"))
        slos = []
        for i in range(7):
            s = _slo(f"slo-{i}", "svc-x")
            await storage.save_slo(s)
            slos.append(s)
        # By status (platform/slo/status.py): breached, at risk, warming up, 2 healthy, 2 no budget
        await _set_budget(slos[0].id, burn_rate=14.0, budget_remaining=0.0)
        await _set_budget(slos[1].id, burn_rate=2.5, budget_remaining=0.1)
        await _set_budget(slos[2].id, burn_rate=1.5, warming_up=True)
        await _set_budget(slos[3].id, burn_rate=0.5)
        await _set_budget(slos[4].id, burn_rate=0.1)
        # slos[5] and slos[6] have no budget

        # Even with limit=2 (only 2 rows on this page), summary should reflect global.
        resp = await client.get("/api/slos?limit=2")
        s = resp.json()["summary"]
        assert {k: s[k] for k in ("healthy", "at_risk", "breached", "warming_up", "no_data")} == {
            "healthy": 2, "at_risk": 1, "breached": 1, "warming_up": 1, "no_data": 2,
        }
        assert s["burning"] == 3  # the old count, kept for one release
        # Sanity check: the statuses add up to meta.total
        assert sum(s[k] for k in ("healthy", "at_risk", "breached", "warming_up", "no_data")) == resp.json()["meta"]["total"]

    async def test_summary_respects_filters(self, client: AsyncClient):
        await storage.save_service(_svc("alpha"))
        await storage.save_service(_svc("beta"))
        for i in range(3):
            s = _slo(f"alpha-{i}", "alpha")
            await storage.save_slo(s)
            await _set_budget(s.id, burn_rate=14.0, budget_remaining=0.1)  # all at risk
        for i in range(2):
            s = _slo(f"beta-{i}", "beta")
            await storage.save_slo(s)
            await _set_budget(s.id, burn_rate=0.5)  # all healthy

        # Filter to alpha only: 3 at risk, none healthy
        resp = await client.get("/api/slos?service_name=alpha")
        body = resp.json()
        assert body["summary"]["at_risk"] == 3
        assert body["summary"]["healthy"] == 0


class TestSloListBackwardCompatibility:
    """Old shape still works — adding optional fields is additive."""

    async def test_response_envelope_unchanged(self, client: AsyncClient):
        await _seed(1)
        resp = await client.get("/api/slos")
        body = resp.json()
        # The envelope keys clients depend on are still present
        assert set(body.keys()) >= {"data", "meta", "error"}
        # SLO row still has the original fields
        row = body["data"][0]
        assert set(row.keys()) >= {
            "id", "name", "service_name", "slo_type", "target",
            "window_days", "created_at",
        }
