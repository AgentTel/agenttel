"""Regression tests for how a created SLO is named and who it says created it.

- Agent-accept paths must use `slo_type.value` (lowercase string) when
  composing the SLO name. Otherwise on Python 3.11+, `f"{enum_value}"`
  produces `"SloType.LATENCY"` instead of `"latency"`, polluting the
  stored name.
- `slos.created_by` for manually-created SLOs must come from the
  authenticated user, not the literal string `"manual"`.

The Create SLO dialog's +/- buttons are exercised by the frontend; no
backend test applies.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloProposal, SloType

pytestmark = pytest.mark.asyncio


def _make_service(name: str) -> Service:
    return Service(
        name=name,
        tier="standard",
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )


def _make_proposal(
    service: str = "checkout-service",
    operation: str = "POST /api/carts",
    slo_type: SloType = SloType.LATENCY,
) -> SloProposal:
    return SloProposal(
        id=str(ULID()),
        agent_id="slo-agent",
        service_name=service,
        operation_name=operation,
        slo_type=slo_type,
        proposed_target=100.0 if slo_type == SloType.LATENCY else 0.999,
        reasoning="baseline + headroom",
        observed_baseline=80.0,
        headroom_pct=20.0,
    )


class TestCreatedByFromAuthenticatedUser:
    """The server overrides created_by with the authenticated user."""

    async def test_created_by_uses_authenticated_username(self, client: AsyncClient):
        await storage.save_service(_make_service("test-svc-created-by"))
        resp = await client.post(
            "/api/slos",
            json={
                "name": "test-svc-created-by-latency-GET /api/x",
                "service_name": "test-svc-created-by",
                "operation_name": "GET /api/x",
                "slo_type": "latency",
                "target": 100.0,
                "window_days": 30,
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        # Auth-disabled mode returns synthetic "admin" user; the point is
        # that it is NOT the literal "manual" placeholder.
        assert data["created_by"] != "manual"
        assert data["created_by"]


class TestAcceptProposalNameFormat:
    """The accept-proposal name uses lowercase slo_type, not the enum repr."""

    async def test_accept_proposal_name_uses_lowercase_slo_type(self, client: AsyncClient):
        await storage.save_service(_make_service("checkout-service-named"))
        proposal = _make_proposal(service="checkout-service-named", slo_type=SloType.LATENCY)
        await storage.save_slo_proposal(proposal)

        resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert "SloType.LATENCY" not in data["name"]
        assert data["name"] == "checkout-service-named-latency-POST /api/carts"

    async def test_accept_proposal_availability_name(self, client: AsyncClient):
        await storage.save_service(_make_service("orders-service-named"))
        proposal = _make_proposal(
            service="orders-service-named",
            operation="GET /api/orders",
            slo_type=SloType.AVAILABILITY,
        )
        await storage.save_slo_proposal(proposal)

        resp = await client.post(f"/api/slos/proposals/{proposal.id}/accept")
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert "SloType.AVAILABILITY" not in data["name"]
        assert data["name"] == "orders-service-named-availability-GET /api/orders"


class TestAcceptAllProposalsNameFormat:
    """Accept-all-proposals composes both the dedupe key and the SLO
    name from slo_type. Both must use .value."""

    async def test_accept_all_proposals_lowercase_in_name(self, client: AsyncClient):
        await storage.save_service(_make_service("ledger-service-named"))
        proposal = _make_proposal(
            service="ledger-service-named",
            operation="POST /api/ledger/post",
            slo_type=SloType.LATENCY,
        )
        await storage.save_slo_proposal(proposal)

        resp = await client.post("/api/slos/proposals/accept-all")
        assert resp.status_code == 200, resp.text

        slos = await storage.list_slos(service_name="ledger-service-named")
        names = [s.name for s in slos]
        assert any("SloType.LATENCY" not in n and "-latency-" in n for n in names), names
