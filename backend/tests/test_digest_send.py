"""POST /api/digest/send mails an address of the caller's choosing through the channels: admins only."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationRecord


def _record(status: str) -> NotificationRecord:
    return NotificationRecord(
        id=str(uuid.uuid4()), channel_type="email", recipient="a@example.com", subject="S", body="B", status=status,
    )


@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock(return_value=_record("sent"))
    monkeypatch.setattr(notification_service, "send", mock)
    return mock


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _signed_in(role: Role) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_anyone_but_an_admin_is_refused_and_nothing_is_sent(client, auth_on, send, role):
    answer = await client.post(
        "/api/digest/send", json={"recipients": ["outsider@example.com"]}, headers=await _signed_in(role),
    )
    assert answer.status_code == 403
    assert answer.json()["error"] == {"code": "forbidden_role", "message": "Requires role: admin"}
    send.assert_not_awaited()


async def test_signing_in_is_needed(client, auth_on, send):
    assert (await client.post("/api/digest/send", json={"recipients": ["a@example.com"]})).status_code == 401
    send.assert_not_awaited()


async def test_an_admin_sends_it(client, auth_on, send):
    answer = await client.post("/api/digest/send", json={"recipients": ["a@example.com"]}, headers=await _signed_in(Role.ADMIN))
    assert answer.status_code == 200
    assert answer.json()["data"]["status"] == "sent"
    assert answer.json()["data"]["recipients_count"] == 1
    assert send.await_args.kwargs["recipient"] == "a@example.com"


@pytest.mark.parametrize(("statuses", "status", "count"), [
    (["sent", "sent"], "sent", 2),
    (["sent", "failed"], "sent", 1),
    (["failed", "failed"], "generated", 0),
])
async def test_only_a_sent_record_is_counted(client, send, statuses, status, count):
    send.side_effect = [_record(one) for one in statuses]
    answer = await client.post("/api/digest/send", json={"recipients": [f"a{i}@example.com" for i in range(len(statuses))]})
    assert answer.status_code == 200
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == (status, count)


async def test_no_recipients_generates_it_and_sends_nothing(client, send):
    answer = await client.post("/api/digest/send")
    assert answer.status_code == 200
    assert (answer.json()["data"]["status"], answer.json()["data"]["recipients_count"]) == ("generated", 0)
    send.assert_not_awaited()
