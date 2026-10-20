"""The demo endpoints wipe and reseed data, and /api/health lists services: both need a login.

POST /api/demo/reset deletes the tenant's services, SLOs, metrics, incidents and
audit trail. Without auth it could be triggered by any page the user visits
(a plain cross-site POST to the frontend proxy).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.config import Settings, settings
from agenttel_server.main import app


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def as_role():
    def use(role: Role) -> None:
        user = UserResponse(
            id=f"{role.value}-1", username=role.value, email=f"{role.value}@localhost", role=role,
            tenant_id="default", created_at=datetime.now(timezone.utc).isoformat(),
        )
        app.dependency_overrides[get_current_user] = lambda: user

    yield use
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/api/demo/reset"),
    ("POST", "/api/demo/clear"),
    ("POST", "/api/demo/seed"),
    ("GET", "/api/demo/topology"),
    ("GET", "/api/health/summary"),
    ("GET", "/api/health/detail"),
    ("GET", "/api/health/services"),
])
async def test_no_login_no_access(client, auth_on, method, path):
    assert (await client.request(method, path)).status_code == 401


@pytest.mark.parametrize("path", ["/api/demo/reset", "/api/demo/clear", "/api/demo/seed", "/api/demo/inject"])
async def test_only_admins_change_demo_data(client, as_role, path):
    as_role(Role.OPERATOR)
    assert (await client.post(path, json={"failure_type": "budget_burn"})).status_code == 403


async def test_probes_stay_public(client, auth_on):
    assert (await client.get("/health")).status_code == 200


def test_demo_endpoints_are_off_unless_asked_for():
    assert Settings.model_fields["demo_endpoints_enabled"].default is False
