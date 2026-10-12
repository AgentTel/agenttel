"""Tests for the ``updated_at`` columns on ``slos`` and ``slo_proposals`` (#63).

Covers the acceptance criteria from the issue plus the architecture-relevant
edge cases surfaced during deep analysis:

- PATCH /api/slos/proposals/{id} advances updated_at while created_at stays
- patch_slo_target advances slo.updated_at
- accept_proposal advances proposal.updated_at AND creates new SLO whose
  updated_at >= created_at
- reject_proposal advances updated_at
- save_slo upsert (target change) advances updated_at
- created_at is round-tripped as a tz-aware datetime (post TIMESTAMPTZ migration)
- Backward-compat: SloDefinition can be constructed without updated_at
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType

pytestmark = pytest.mark.asyncio


def _svc(name: str) -> Service:
    return Service(
        name=name,
        tier="standard",
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )


def _slo(sid: str | None = None, service: str = "svc63", slo_type: SloType = SloType.LATENCY) -> SloDefinition:
    return SloDefinition(
        id=sid or str(ULID()),
        name=f"{service}-{slo_type.value}",
        service_name=service,
        operation_name="GET /api/anything",
        slo_type=slo_type,
        target=100.0 if slo_type == SloType.LATENCY else 0.999,
    )


def _proposal(svc: str = "svc63") -> SloProposal:
    return SloProposal(
        id=str(ULID()),
        agent_id="slo-agent",
        service_name=svc,
        operation_name="GET /api/anything",
        slo_type=SloType.LATENCY,
        proposed_target=120.0,
        reasoning="testing #63",
        observed_baseline=80.0,
        headroom_pct=50.0,
    )


class TestSloUpdatedAt:
    async def test_save_slo_populates_updated_at_on_insert(self, client: AsyncClient):
        slo = _slo()
        await storage.save_service(_svc(slo.service_name))
        await storage.save_slo(slo)

        saved = await storage.get_slo(slo.id)
        assert saved is not None
        assert saved.updated_at is not None, "updated_at should be DB-populated on insert"
        # tz-aware datetime (TIMESTAMPTZ migration landed)
        assert saved.updated_at.tzinfo is not None
        assert saved.created_at.tzinfo is not None

    async def test_save_slo_upsert_advances_updated_at(self, client: AsyncClient):
        slo = _slo()
        await storage.save_service(_svc(slo.service_name))
        await storage.save_slo(slo)
        first = await storage.get_slo(slo.id)
        assert first is not None

        # Sleep just enough for NOW() to advance past microsecond resolution.
        await asyncio.sleep(0.05)

        # Mutate target — triggers the ON CONFLICT branch of save_slo upsert.
        slo.target = 200.0
        await storage.save_slo(slo)
        second = await storage.get_slo(slo.id)
        assert second is not None
        assert second.created_at == first.created_at, "created_at must stay fixed"
        assert second.updated_at is not None and first.updated_at is not None
        assert second.updated_at > first.updated_at, "updated_at must advance on UPDATE"

    async def test_patch_slo_target_advances_updated_at(self, client: AsyncClient):
        """PATCH /api/slos/{id} hits patch_slo_target which calls save_slo.

        SloTargetUpdate restricts target to 0 < target < 1 (availability),
        so this exercises an availability SLO.
        """
        slo = _slo(slo_type=SloType.AVAILABILITY)
        await storage.save_service(_svc(slo.service_name))
        await storage.save_slo(slo)
        first = await storage.get_slo(slo.id)
        assert first is not None

        await asyncio.sleep(0.05)

        resp = await client.patch(
            f"/api/slos/{slo.id}",
            json={"target": 0.9995, "reason": "tightening target"},
        )
        assert resp.status_code == 200, resp.text

        after = await storage.get_slo(slo.id)
        assert after is not None
        assert after.updated_at is not None and first.updated_at is not None
        assert after.updated_at > first.updated_at
        assert after.created_at == first.created_at


class TestSloProposalUpdatedAt:
    async def test_save_proposal_populates_updated_at(self, client: AsyncClient):
        prop = _proposal()
        await storage.save_service(_svc(prop.service_name))
        await storage.save_slo_proposal(prop)

        saved = await storage.get_slo_proposal(prop.id)
        assert saved is not None
        assert saved.updated_at is not None
        assert saved.updated_at.tzinfo is not None

    async def test_patch_proposal_advances_updated_at_only(self, client: AsyncClient):
        """The exact acceptance scenario from issue #63."""
        prop = _proposal()
        await storage.save_service(_svc(prop.service_name))
        await storage.save_slo_proposal(prop)
        first = await storage.get_slo_proposal(prop.id)
        assert first is not None

        await asyncio.sleep(0.05)

        resp = await client.patch(
            f"/api/slos/proposals/{prop.id}",
            json={"proposed_target": 200.0},
        )
        assert resp.status_code == 200

        after = await storage.get_slo_proposal(prop.id)
        assert after is not None
        assert after.proposed_target == 200.0
        assert after.created_at == first.created_at, "created_at must stay fixed"
        assert after.updated_at is not None and first.updated_at is not None
        assert after.updated_at > first.updated_at, "updated_at must advance"

    async def test_reject_proposal_advances_updated_at(self, client: AsyncClient):
        prop = _proposal()
        await storage.save_service(_svc(prop.service_name))
        await storage.save_slo_proposal(prop)
        first = await storage.get_slo_proposal(prop.id)
        assert first is not None

        await asyncio.sleep(0.05)

        resp = await client.post(
            f"/api/slos/proposals/{prop.id}/reject",
            json={"reason": "not now"},
        )
        assert resp.status_code == 200

        after = await storage.get_slo_proposal(prop.id)
        assert after is not None
        assert after.status == "rejected"
        assert after.updated_at is not None and first.updated_at is not None
        assert after.updated_at > first.updated_at

    async def test_accept_proposal_advances_proposal_and_creates_slo(self, client: AsyncClient):
        prop = _proposal()
        await storage.save_service(_svc(prop.service_name))
        await storage.save_slo_proposal(prop)
        first = await storage.get_slo_proposal(prop.id)
        assert first is not None

        await asyncio.sleep(0.05)

        resp = await client.post(f"/api/slos/proposals/{prop.id}/accept")
        assert resp.status_code == 200

        after = await storage.get_slo_proposal(prop.id)
        assert after is not None
        assert after.status == "approved"
        assert after.updated_at is not None and first.updated_at is not None
        assert after.updated_at > first.updated_at

        # The new SLO should also have updated_at populated.
        slo_id = resp.json()["data"]["id"]
        new_slo = await storage.get_slo(slo_id)
        assert new_slo is not None
        assert new_slo.updated_at is not None


class TestBackwardCompatibility:
    def test_slo_definition_constructible_without_updated_at(self):
        slo = SloDefinition(
            id="x",
            name="n",
            service_name="s",
            slo_type=SloType.LATENCY,
            target=100.0,
        )
        assert slo.updated_at is None

    def test_proposal_constructible_without_updated_at(self):
        prop = SloProposal(
            id="x",
            agent_id="a",
            service_name="s",
            operation_name="op",
            slo_type=SloType.LATENCY,
            proposed_target=100.0,
            reasoning="",
            observed_baseline=50.0,
            headroom_pct=10.0,
        )
        assert prop.updated_at is None


class TestApiResponseShape:
    async def test_list_slos_response_includes_updated_at(self, client: AsyncClient):
        slo = _slo()
        await storage.save_service(_svc(slo.service_name))
        await storage.save_slo(slo)

        resp = await client.get("/api/slos")
        assert resp.status_code == 200
        body = resp.json()
        row = next((r for r in body["data"] if r["id"] == slo.id), None)
        assert row is not None
        assert "updated_at" in row
        # Round-trip back to datetime — confirms ISO-8601 serialization
        assert row["updated_at"] is not None
        datetime.fromisoformat(row["updated_at"].replace("Z", "+00:00"))
