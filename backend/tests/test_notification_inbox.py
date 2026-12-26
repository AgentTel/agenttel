"""The in-app inbox behind the bell and the channel test.

    notification_service.send(...) ──▶ notification_history (channel_type 'in_app')
                                            │
    GET  /api/notifications/inbox ◀─────────┤ LEFT JOIN notification_reads (per user)
    POST /api/notifications/{id}/read ──────┤
    POST /api/notifications/mark-all-read ──┘
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

from agenttel_server.agents.slo.handlers import execute_burn_rate_alert
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.notifications import inbox_severity, notification_service


async def _notify(subject: str = "Budget burning", **extra) -> str:
    record = await notification_service.send(
        channel_type="in_app", recipient="ops-team", subject=subject, body="details",
        event_type=extra.pop("event_type", "slo_alert"), severity=extra.pop("severity", "high"),
        link=extra.pop("link", "/slos/s1"),
    )
    return record.id


async def test_the_inbox_shows_in_app_notifications_newest_first(client):
    first = await _notify("first")
    second = await _notify("second", event_type="approval", severity="medium", link="/approvals")

    body = (await client.get("/api/notifications/inbox")).json()

    assert [n["id"] for n in body["data"]] == [second, first]
    assert body["data"][0] == {
        "id": second, "type": "approval", "title": "second", "body": "details",
        "severity": "medium", "link": "/approvals", "read": False,
        "created_at": body["data"][0]["created_at"],
    }
    assert body["meta"]["unread"] == 2


async def test_a_notification_for_a_channel_that_isnt_set_up_lands_in_the_inbox(client):
    """Critical alerts go to Slack; with no Slack channel they must not vanish."""
    record = await notification_service.send(
        channel_type="slack", recipient="ops", subject="Critical burn", body="b",
        event_type="slo_alert", severity="critical",
    )

    assert record.channel_type == "in_app"
    assert [n["title"] for n in (await client.get("/api/notifications/inbox")).json()["data"]] == ["Critical burn"]


async def test_marking_read_is_per_user(client, as_role):
    notification = await _notify()
    alice, bob = await as_role(Role.OPERATOR), await as_role(Role.VIEWER)

    resp = await client.post(f"/api/notifications/{notification}/read", headers=alice)
    assert resp.status_code == 200, resp.text

    alice_inbox = (await client.get("/api/notifications/inbox", headers=alice)).json()
    bob_inbox = (await client.get("/api/notifications/inbox", headers=bob)).json()
    assert alice_inbox["data"][0]["read"] is True and alice_inbox["meta"]["unread"] == 0
    assert bob_inbox["data"][0]["read"] is False and bob_inbox["meta"]["unread"] == 1


async def test_marking_read_twice_is_fine_and_unknown_ids_are_404(client):
    notification = await _notify()
    assert (await client.post(f"/api/notifications/{notification}/read")).status_code == 200
    assert (await client.post(f"/api/notifications/{notification}/read")).status_code == 200
    assert (await client.post("/api/notifications/nope/read")).status_code == 404


async def test_mark_all_read_and_the_unread_filter(client):
    for i in range(3):
        await _notify(f"n{i}")

    marked = (await client.post("/api/notifications/mark-all-read")).json()["data"]["marked_read"]

    assert marked == 3
    assert (await client.get("/api/notifications/inbox?unread_only=true")).json()["data"] == []
    await _notify("new")
    unread = (await client.get("/api/notifications/inbox?unread_only=true")).json()
    assert [n["title"] for n in unread["data"]] == ["new"] and unread["meta"]["unread"] == 1


async def test_one_tenant_cant_see_or_read_anothers_notifications(client, isolated_test_tenant):
    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    theirs = await _notify("someone else's")
    set_tenant_id(isolated_test_tenant)

    assert (await client.get("/api/notifications/inbox")).json()["data"] == []
    assert (await client.post(f"/api/notifications/{theirs}/read")).status_code == 404


async def test_an_slo_burn_alert_reaches_the_inbox_with_a_link(client):
    action = AgentAction(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_type="burn_rate_alert", description="d",
        params={"slo_id": "slo-9", "slo_name": "checkout", "severity": "medium", "burn_rate": 2.0,
                "budget_remaining": 0.4},
        tenant_id=get_tenant_id(),
    )
    from agenttel_server.agents.memory import memory_for

    with in_the_gate("slo-agent"):
        await execute_burn_rate_alert("slo-agent", await memory_for("slo-agent"), action)

    item = (await client.get("/api/notifications/inbox")).json()["data"][0]
    assert (item["type"], item["severity"], item["link"]) == ("slo_alert", "medium", "/slos/slo-9")


def test_agent_severities_map_to_the_inbox_ones():
    assert [inbox_severity(v) for v in ("CRITICAL", "warning", "error", "page", "weird", None)] == [
        "critical", "medium", "high", "critical", "info", "info",
    ]


# --- channel test (it imported a module that no longer exists, so it always failed) ---


async def _webhook_channel() -> NotificationChannel:
    channel = NotificationChannel(
        id=f"ch-{uuid.uuid4().hex[:8]}", name="hook", channel_type="webhook",
        config={"url": "https://example.com/hook"},
    )
    await storage.save_channel(channel)
    return channel


async def test_the_channel_test_reports_delivery(client):
    channel = await _webhook_channel()
    with patch.object(
        notification_service._dispatchers["webhook"], "deliver",
        new_callable=AsyncMock, return_value=DeliveryOutcome(delivered=True, status_code=200),
    ) as deliver:
        data = (await client.post(f"/api/notifications/channels/{channel.id}/test")).json()["data"]

    assert data == {"delivered": True, "message": "Delivered to example.com", "channel_id": channel.id}
    deliver.assert_awaited_once()


async def test_the_channel_test_reports_a_failed_delivery(client):
    channel = await _webhook_channel()
    with patch.object(
        notification_service._dispatchers["webhook"], "deliver",
        new_callable=AsyncMock, return_value=DeliveryOutcome(delivered=False, problem="error"),
    ):
        data = (await client.post(f"/api/notifications/channels/{channel.id}/test")).json()["data"]

    assert data["delivered"] is False and data["message"] == "The test message didn't reach example.com"
