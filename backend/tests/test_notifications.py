"""Notification system tests — channel CRUD, send, history."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform.dispatchers.base import DeliveryOutcome

# ---------------------------------------------------------------------------
# Channel CRUD
# ---------------------------------------------------------------------------


async def test_create_channel_via_api(client: AsyncClient):
    resp = await client.post(
        "/api/notifications/channels",
        json={"channel_type": "slack", "enabled": True, "config": {"webhook_url": "https://hooks.slack.com/test"}},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["channel_type"] == "slack"
    assert data["enabled"] is True
    # The URL is a secret: it comes back masked, and is stored as given.
    assert data["config_display"]["webhook_url"] == "hooks.slack.com/…"
    assert "https://hooks.slack.com/test" not in resp.text
    assert (await storage.get_channel(data["id"])).config["webhook_url"] == "https://hooks.slack.com/test"
    assert "id" in data
    assert "created_at" in data


async def test_list_channels_via_api(client: AsyncClient):
    # Create two channels
    await client.post(
        "/api/notifications/channels",
        json={"channel_type": "slack", "config": {}},
    )
    await client.post(
        "/api/notifications/channels",
        json={"channel_type": "email", "config": {"smtp_host": "mail.example.com"}},
    )

    resp = await client.get("/api/notifications/channels")
    assert resp.status_code == 200
    channels = resp.json()["data"]
    assert len(channels) == 2
    types = {ch["channel_type"] for ch in channels}
    assert types == {"slack", "email"}


async def test_delete_channel_via_api(client: AsyncClient):
    # Create a channel
    create_resp = await client.post(
        "/api/notifications/channels",
        json={"channel_type": "webhook", "config": {}},
    )
    channel_id = create_resp.json()["data"]["id"]

    # Delete it
    del_resp = await client.delete(f"/api/notifications/channels/{channel_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["data"]["deleted"] == channel_id

    # Verify it is gone
    list_resp = await client.get("/api/notifications/channels")
    ids = [ch["id"] for ch in list_resp.json()["data"]]
    assert channel_id not in ids


async def test_delete_nonexistent_channel_returns_404(client: AsyncClient):
    resp = await client.delete("/api/notifications/channels/nonexistent-id")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Notification send + persist
# ---------------------------------------------------------------------------


async def test_send_notification_persists_record():
    record = await notification_service.send(
        channel_type="in_app",
        recipient="ops-team",
        subject="Test alert",
        body="Something happened",
    )
    assert record.id is not None
    assert record.channel_type == "in_app"
    assert record.recipient == "ops-team"
    assert record.subject == "Test alert"
    assert record.body == "Something happened"
    assert record.status == "sent"


async def test_send_notification_appears_in_history():
    await notification_service.send(
        channel_type="in_app",
        recipient="dev-team",
        subject="Deploy complete",
        body="v1.2.3 is live",
    )

    records = await storage.list_notifications()
    assert len(records) >= 1
    subjects = [r.subject for r in records]
    assert "Deploy complete" in subjects


async def test_send_dispatches_through_enabled_channel():
    """When a matching enabled channel exists, the notification still persists."""
    channel = NotificationChannel(
        id="ch-slack-1",
        channel_type="slack",
        enabled=True,
        config={"webhook_url": "https://hooks.slack.com/test"},
    )
    await storage.save_channel(channel)

    with patch.object(
        notification_service,
        "_dispatch",
        new_callable=AsyncMock,
        return_value=DeliveryOutcome(delivered=True),
    ):
        record = await notification_service.send(
            channel_type="slack",
            recipient="#alerts",
            subject="Slack test",
            body="Testing slack dispatch",
        )
    assert record.channel_type == "slack"
    assert record.status == "sent"

    # Verify persisted
    records = await storage.list_notifications()
    ids = [r.id for r in records]
    assert record.id in ids


# ---------------------------------------------------------------------------
# List notifications via API
# ---------------------------------------------------------------------------


async def test_list_notifications_via_api(client: AsyncClient):
    # Send a couple of notifications
    await notification_service.send(
        channel_type="in_app",
        recipient="user-1",
        subject="First",
        body="body-1",
    )
    await notification_service.send(
        channel_type="in_app",
        recipient="user-2",
        subject="Second",
        body="body-2",
    )

    resp = await client.get("/api/notifications")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) >= 2
    subjects = {n["subject"] for n in data}
    assert "First" in subjects
    assert "Second" in subjects


async def test_list_notifications_respects_limit(client: AsyncClient):
    for i in range(5):
        await notification_service.send(
            channel_type="in_app",
            recipient="user",
            subject=f"Notification {i}",
            body=f"body {i}",
        )

    resp = await client.get("/api/notifications?limit=3")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert len(data) == 3


# ---------------------------------------------------------------------------
# Channel storage layer
# ---------------------------------------------------------------------------


async def test_storage_channel_crud():
    """Direct storage-level test for channel save/get/delete."""
    channel = NotificationChannel(
        id="ch-direct-1",
        channel_type="email",
        enabled=False,
        config={"smtp_host": "localhost"},
    )
    await storage.save_channel(channel)

    fetched = await storage.get_channel("ch-direct-1")
    assert fetched is not None
    assert fetched.channel_type == "email"
    assert fetched.enabled is False
    assert fetched.config["smtp_host"] == "localhost"

    deleted = await storage.delete_channel("ch-direct-1")
    assert deleted is True

    gone = await storage.get_channel("ch-direct-1")
    assert gone is None


# ---------------------------------------------------------------------------
# The two APIs that answered as if they worked are gone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/notification-history"),
    ("GET", "/api/notification-history/notif-001"),
    ("POST", "/api/notification-history/notif-003/retry"),
    ("GET", "/api/notification-channels"),
    ("POST", "/api/notification-channels"),
    ("POST", "/api/notification-channels/some-id/test"),
])
async def test_the_mock_history_and_in_memory_channel_routes_are_gone(client: AsyncClient, method: str, path: str):
    resp = await client.request(method, path, json={"name": "n", "channel_type": "webhook", "config": {}})
    assert resp.status_code == 404, resp.text
    assert "P99 latency exceeded" not in resp.text


# ---------------------------------------------------------------------------
# What installed plugins' channel and delivery screens rely on
# ---------------------------------------------------------------------------


async def test_a_channel_name_kept_in_the_config_is_shown_and_can_change_or_go(client: AsyncClient):
    created = await client.post("/api/notifications/channels", json={
        "channel_type": "slack", "enabled": True,
        "config": {"name": "on-call", "webhook_url": "https://hooks.slack.com/services/T0/B0/abcdefghijkl", "channel": "#ops"},
    })
    assert created.status_code == 200, created.text
    channel_id = created.json()["data"]["id"]
    assert created.json()["data"]["config_display"]["name"] == "on-call"

    # A merge patch: the webhook left out keeps its stored value, null removes a field
    renamed = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {"name": "pager", "channel": None}})

    assert renamed.status_code == 200, renamed.text
    assert (await storage.get_channel(channel_id)).config == {
        "name": "pager", "webhook_url": "https://hooks.slack.com/services/T0/B0/abcdefghijkl",
    }


async def test_the_delivery_list_filters_on_the_server_and_counts_past_the_page(client: AsyncClient):
    for index in range(3):
        await storage.save_notification(NotificationRecord(
            id=f"failed-{index}", channel_type="webhook", recipient="ops", subject="S", body="B", status="failed", note="Couldn't reach it",
        ))
    await storage.save_notification(NotificationRecord(id="sent-1", channel_type="slack", recipient="#ops", subject="S", body="B", status="sent"))

    resp = await client.get("/api/notifications?status=failed&limit=1")

    assert resp.status_code == 200
    assert resp.json()["meta"]["total"] == 3
    [record] = resp.json()["data"]
    assert (record["channel_type"], record["status"], record["note"]) == ("webhook", "failed", "Couldn't reach it")
    assert record["created_at"]
    only_slack = (await client.get("/api/notifications?channel_type=slack")).json()["data"]
    assert [r["id"] for r in only_slack] == ["sent-1"]
