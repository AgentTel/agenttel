"""Who may change a notification channel, and the trace it leaves.

    create, change, remove, Test ──▶ admins only: where a channel sends decides where
                                     incident data goes. Anyone else: 403 forbidden_role
    reads ─────────────────────────▶ anyone signed in, with secrets masked
    every change by a person ──────▶ the audit log, with the keys changed and never a value
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.audit_labels import ACTION_LABELS
from agenttel_server.platform.channel_secrets import changed_config_keys

CHANNEL_APIS = ("/api/notifications/channels", "/api/notification-channels")
SECRET = "sk_live_NOTREALNOTREAL9a1b2"
PATH_SECRET = "T0FAKE000B0FAKE000xyz"
URL = f"https://hooks.example.com/services/{PATH_SECRET}"
CONFIG = {"url": URL, "headers": {"Authorization": f"Bearer {SECRET}"}}


def _forbidden() -> dict:
    message = "Requires role: admin"
    return {"data": None, "error": {"code": "forbidden_role", "message": message}, "detail": message}


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _headers(role: Role, tenant: str) -> dict:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


def _create_body(api: str) -> dict:
    body = {"channel_type": "webhook", "config": CONFIG}
    if api == "/api/notification-channels":
        body["name"] = "on-call"
    return body


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_only_an_admin_can_change_a_channel(client, auth_on, api, role):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    admin, other = await _headers(Role.ADMIN, tenant), await _headers(role, tenant)
    created = await client.post(api, json=_create_body(api), headers=admin)
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]

    attempts = [
        ("POST", api, _create_body(api)),
        ("PATCH", f"{api}/{channel_id}", {"enabled": False}),
        ("PATCH", f"{api}/{channel_id}", {"config": {"url": "https://attacker.example.com/in"}}),
        ("POST", f"{api}/{channel_id}/test", None),
        ("DELETE", f"{api}/{channel_id}", None),
    ]
    with patch("httpx.AsyncClient", side_effect=AssertionError("a test message was sent")):
        for method, path, body in attempts:
            resp = await client.request(method, path, json=body, headers=other)
            assert (resp.status_code, resp.json()) == (403, _forbidden()), f"{method} {path}"

    # Nothing moved, and the channel is still there for the admin.
    got = await client.get(f"{api}/{channel_id}", headers=admin)
    assert got.status_code == 200
    assert got.json()["data"]["enabled"] is True
    assert got.json()["data"]["config_display"]["url"] == "example.com/…0xyz"


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_admin_can_do_every_write(client, auth_on, api):
    admin = await _headers(Role.ADMIN, f"t-{uuid.uuid4().hex[:6]}")
    created = await client.post(api, json=_create_body(api), headers=admin)
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]

    assert (await client.patch(f"{api}/{channel_id}", json={"enabled": False}, headers=admin)).status_code == 200
    http = MagicMock()
    http.__aenter__.return_value.post = AsyncMock(return_value=MagicMock(is_success=True, status_code=204))
    with patch("httpx.AsyncClient", return_value=http):
        assert (await client.post(f"{api}/{channel_id}/test", headers=admin)).status_code == 200
    assert (await client.delete(f"{api}/{channel_id}", headers=admin)).status_code == 200


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_reads_stay_open_and_masked(client, auth_on, api, role):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    admin, reader = await _headers(Role.ADMIN, tenant), await _headers(role, tenant)
    channel_id = (await client.post(api, json=_create_body(api), headers=admin)).json()["data"]["id"]

    listed = await client.get(api, headers=reader)
    one = await client.get(f"{api}/{channel_id}", headers=reader)

    assert (listed.status_code, one.status_code) == (200, 200)
    assert one.json()["data"]["config_display"]["headers"] == {"Authorization": "…a1b2"}
    for resp in (listed, one):
        assert SECRET not in resp.text and PATH_SECRET not in resp.text


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_signing_in_is_still_needed_to_read(client, auth_on, api):
    assert (await client.get(api)).status_code == 401


# ---------------------------------------------------------------------------
# The audit log
# ---------------------------------------------------------------------------


async def _entries(client) -> list[dict]:
    resp = await client.get("/api/audit?actor=person&limit=200")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


def _assert_no_value(entry: dict) -> None:
    text = str(entry)
    for secret in (SECRET, PATH_SECRET, "hooks.example.com", "typed-again", "new.example.com"):
        assert secret not in text


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_every_change_to_a_channel_is_the_persons_in_the_audit_log(client, api):
    created = await client.post(api, json=_create_body(api))
    channel_id = created.json()["data"]["id"]

    changed = await client.patch(f"{api}/{channel_id}", json={"config": {
        "url": "https://new.example.com/in", "headers": {"Authorization": "Bearer typed-again-1234"}, "channel": "#ops",
    }})
    assert changed.status_code == 200, changed.text
    assert (await client.patch(f"{api}/{channel_id}", json={"enabled": False})).status_code == 200
    http = MagicMock()
    http.__aenter__.return_value.post = AsyncMock(return_value=MagicMock(is_success=True, status_code=204))
    with patch("httpx.AsyncClient", return_value=http):
        assert (await client.post(f"{api}/{channel_id}/test")).status_code == 200
    assert (await client.delete(f"{api}/{channel_id}")).status_code == 200

    entries = [e for e in await _entries(client) if e["action_type"].endswith("_notification_channel")]
    by_action = {e["action_type"]: e for e in entries if e["action_type"] != "change_notification_channel"}
    changes = [e for e in entries if e["action_type"] == "change_notification_channel"]

    assert set(by_action) == {"add_notification_channel", "remove_notification_channel", "test_notification_channel"}
    assert len(changes) == 2
    for entry in entries:
        assert (entry["actor_kind"], entry["actor"]) == ("person", "admin")
        assert entry["input_data"]["channel_id"] == channel_id
        assert entry["input_data"]["channel_type"] == "webhook"
        _assert_no_value(entry)

    assert by_action["add_notification_channel"]["description"] == "Added a notification channel (webhook)"
    assert by_action["remove_notification_channel"]["description"] == "Removed a notification channel (webhook)"
    assert by_action["test_notification_channel"]["description"] == "Tested a notification channel (webhook)"
    assert by_action["test_notification_channel"]["outcome"] == "executed"
    described = sorted(e["description"] for e in changes)
    assert described == [
        "Changed a notification channel (webhook): channel, headers, url",
        "Changed a notification channel (webhook): enabled",
    ]
    assert sorted(tuple(e["input_data"]["changed_keys"]) for e in changes) == [("channel", "headers", "url"), ("enabled",)]


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_refused_or_empty_edit_and_a_refused_test_are_recorded_for_what_they_were(client, api):
    channel_id = (await client.post(api, json=_create_body(api))).json()["data"]["id"]

    refused = await client.patch(f"{api}/{channel_id}", json={"config": {"url": "http://10.0.0.1/in"}})
    assert refused.status_code == 422
    same = await client.patch(f"{api}/{channel_id}", json={"enabled": True})
    assert same.status_code == 200
    assert not [e for e in await _entries(client) if e["action_type"] == "change_notification_channel"]

    # An older row: Test refuses it, and that is on record as a failure.
    if api == CHANNEL_APIS[0]:
        channel = await storage.get_channel(channel_id)
        await storage.save_channel(channel.model_copy(update={"config": {"url": "http://10.0.0.1/in"}}))
    else:
        from agenttel_server.api.notification_channels import _channels

        _channels[channel_id]["config"] = {"url": "http://10.0.0.1/in"}
    await client.post(f"{api}/{channel_id}/test")
    [tested] = [e for e in await _entries(client) if e["action_type"] == "test_notification_channel"]
    assert tested["outcome"] == "failed"


async def test_a_sent_back_mask_isnt_a_change(client):
    api = CHANNEL_APIS[0]
    created = (await client.post(api, json=_create_body(api))).json()["data"]
    masked = created["config_display"]
    assert (await client.patch(f"{api}/{created['id']}", json={"config": {**masked, "channel": "#ops"}})).status_code == 200
    [change] = [e for e in await _entries(client) if e["action_type"] == "change_notification_channel"]
    assert change["input_data"]["changed_keys"] == ["channel"]


def test_a_changed_key_that_isnt_a_plain_name_is_masked_in_the_trace():
    stored = {"https://x.example/secret-key-1234": "v", "channel": "#a", "same": 1}
    assert changed_config_keys(stored, {"channel": "#b", "same": 1}) == ["channel", "…"]


def test_the_channel_actions_read_plainly():
    assert ACTION_LABELS["add_notification_channel"] == "Added a notification channel"
    assert ACTION_LABELS["change_notification_channel"] == "Changed a notification channel"
    assert ACTION_LABELS["remove_notification_channel"] == "Removed a notification channel"
    assert ACTION_LABELS["test_notification_channel"] == "Tested a notification channel"
