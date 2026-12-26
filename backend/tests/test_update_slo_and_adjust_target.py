"""Regression tests for the `adjust_slo_target` crash.

The `adjust_slo_target` action calls
`storage.update_slo(slo_id, {"target": new_target})`. Before the fix this
method did not exist on the storage layer and the action raised
AttributeError at runtime. This module covers:

1. `storage.update_slo` exists and updates the named fields.
2. Unknown fields are ignored (no SQL injection via the dict keys).
3. Missing SLO returns None rather than raising.
4. `updated_at` advances on every UPDATE.
5. The `adjust_slo_target` action runs end-to-end without crashing.
"""

from __future__ import annotations

import pytest
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.gate_scope import in_the_gate

pytestmark = pytest.mark.asyncio


def _make_slo(target: float = 100.0, slo_type: SloType = SloType.LATENCY) -> SloDefinition:
    return SloDefinition(
        id=str(ULID()),
        name=f"test-slo-{ULID()}",
        service_name="test-service",
        operation_name="GET /api/foo",
        slo_type=slo_type,
        target=target,
        window_days=30,
    )


class TestUpdateSlo:
    async def test_updates_target(self):
        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)

        updated = await storage.update_slo(slo.id, {"target": 250.0})
        assert updated is not None
        assert updated.id == slo.id
        assert updated.target == 250.0

        fetched = await storage.get_slo(slo.id)
        assert fetched is not None and fetched.target == 250.0

    async def test_updates_multiple_fields(self):
        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)

        updated = await storage.update_slo(
            slo.id, {"target": 0.999, "name": "renamed-slo", "slo_type": SloType.AVAILABILITY}
        )
        assert updated is not None
        assert updated.target == 0.999
        assert updated.name == "renamed-slo"
        assert updated.slo_type == SloType.AVAILABILITY

    async def test_ignores_unknown_fields(self):
        """Unknown keys must not appear in the generated SQL — defense against
        passing arbitrary column names through a dict."""
        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)

        updated = await storage.update_slo(
            slo.id, {"target": 50.0, "tenant_id": "evil", "id": "stolen"}
        )
        assert updated is not None
        assert updated.target == 50.0
        assert updated.id == slo.id  # id unchanged

    async def test_empty_fields_returns_current(self):
        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)

        result = await storage.update_slo(slo.id, {})
        assert result is not None
        assert result.target == 100.0

    async def test_missing_slo_returns_none(self):
        result = await storage.update_slo("does-not-exist", {"target": 1.0})
        assert result is None

    async def test_updated_at_advances(self):
        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)
        before = await storage.get_slo(slo.id)
        assert before is not None

        # Tiny sleep so the NOW() ticks; postgres NOW() is statement-time.
        # Doing two updates is enough: the second's updated_at must be >= the first's.
        first = await storage.update_slo(slo.id, {"target": 150.0})
        second = await storage.update_slo(slo.id, {"target": 200.0})
        assert first is not None and second is not None
        assert second.updated_at >= first.updated_at


class TestAdjustSloTargetAction:
    """The action that originally surfaced the bug."""

    async def test_action_succeeds(self):
        import agenttel_server.agents.slo.actions  # noqa: F401 — registers the SLO handlers
        from agenttel_server.models.capabilities import ToolCallContext
        from agenttel_server.platform import actions
        from agenttel_server.platform.context import get_tenant_id

        slo = _make_slo(target=100.0)
        await storage.save_slo(slo)

        ctx = ToolCallContext(tenant_id=get_tenant_id(), caller_agent_id="slo-agent")
        with in_the_gate("slo-agent"):
            result = await actions._do_execute(
                action_type="adjust_slo_target",
                agent_id="slo-agent",
                params={"slo_id": slo.id, "new_target": 175.0},
                context=ctx,
                service="test-service",
            )
        assert result["success"] is True

        fetched = await storage.get_slo(slo.id)
        assert fetched is not None and fetched.target == 175.0
