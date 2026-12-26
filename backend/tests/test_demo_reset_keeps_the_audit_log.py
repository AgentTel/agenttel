"""POST /api/demo/reset wipes a tenant's demo data, never its audit log, and each demo change is audited.

The reset deleted audit_entries with the rest, so the one record of who wiped the data went with it, and the
endpoints wrote no entry of their own.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.main import app
from agenttel_server.platform.audit import audit_logger


@pytest.fixture
def as_admin():
    user = UserResponse(
        id="demo-admin", username="demo-admin", email="demo-admin@localhost", role=Role.ADMIN,
        tenant_id="default", created_at=datetime.now(timezone.utc).isoformat(),
    )
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


async def _entries() -> list:
    return await audit_logger.list_entries(limit=500)


async def test_a_reset_keeps_the_audit_log_and_says_who_reset(client, as_admin):
    before = await audit_logger.log_action("user", "update_slo", "An entry from before the reset", person="someone")

    resp = await client.post("/api/demo/reset")
    assert resp.status_code == 200
    assert "audit_entries" not in resp.json()["data"]["tables_cleared"]

    entries = await _entries()
    assert before.id in {e.id for e in entries}
    reset = [e for e in entries if e.action_type == "demo_reset"]
    assert len(reset) == 1
    assert reset[0].actor == "demo-admin"
    assert reset[0].agent_id == "demo"


@pytest.mark.parametrize(("path", "body", "action"), [
    ("/api/demo/clear", None, "demo_clear_failure"),
    ("/api/demo/inject", {"failure_type": "budget_burn"}, "demo_inject_failure"),
])
async def test_each_demo_change_is_audited(client, as_admin, path, body, action):
    resp = await client.post(path, json=body) if body else await client.post(path)
    assert resp.status_code == 200
    mine = [e for e in await _entries() if e.action_type == action]
    assert mine and mine[0].actor == "demo-admin"


async def test_seeding_is_audited(client, as_admin, monkeypatch):
    from agenttel_server.api import demo as demo_api

    async def seeded():  # the seed itself writes 24 hours of telemetry: only its audit entry is under test here
        return {"services": 0}

    monkeypatch.setattr(demo_api, "seed_demo_data", seeded)
    resp = await client.post("/api/demo/seed")
    assert resp.status_code == 200
    mine = [e for e in await _entries() if e.action_type == "demo_seed"]
    assert mine and mine[0].actor == "demo-admin" and mine[0].agent_id == "demo"
