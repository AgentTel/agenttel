"""A PagerDuty channel through the API: saved, edited, shown masked, tested, and on record.

    create ─▶ a routing_key of 32 letters and digits and a region of us or eu, else 422 invalid_config naming it
    read ───▶ the key as …abcd, the region in clear, to anyone signed in
    edit ───▶ a JSON Merge Patch; the mask sent back keeps the key; a new region asks for the key again
    Test ───▶ a test alert and its resolve to PagerDuty, its words, last_test_status, an audit entry
    writes ─▶ admins only, each in the audit log with the keys changed and never a value
    a new key or region, or removing it ─▶ the old key's resolves, with the key's hash alone
    one saved before it took a routing_key ─▶ nothing sent, nothing stopped

PagerDuty here is a server on loopback.
"""

from __future__ import annotations

import json
import uuid

import pytest

from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.alert_events import sent_dedup_key
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.slo.burn_events import outage_key
from tests.fake_pagerduty import fake_pagerduty
from tests.test_alert_events import _budget, _settled
from tests.test_pagerduty_burn_alerts import _fire, _pagerduty_channel, _records, _slack_channel

API = "/api/notifications/channels"
KEY = "fake" * 7 + "abcd"  # 32 letters and digits, as an integration key is
NEW_KEY = "Fake" * 7 + "wxyz"
DELIVERED = "PagerDuty took a test alert and its resolve: the service shows one alert, already resolved"


@pytest.fixture
def pagerduty():
    """PagerDuty's Events API on loopback for both regions (tests/fake_pagerduty.py); it knows KEY and NEW_KEY."""
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as fake:
        yield fake


async def _create(client, config: dict, headers: dict | None = None):
    return await client.post(API, json={"channel_type": "pagerduty", "config": config}, headers=headers or {})


async def _created(client, config: dict) -> dict:
    answer = await _create(client, config)
    assert answer.status_code in (200, 201), answer.text
    return answer.json()["data"]


def _refusal(answer, code: str, field: str) -> None:
    assert answer.status_code == 422, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["field"]) == (code, field), error
    assert KEY not in answer.text and NEW_KEY not in answer.text


# --- saving -----------------------------------------------------------------------------------------


async def test_a_channel_is_saved_with_its_key_masked(client):
    data = await _created(client, {"routing_key": KEY, "region": "eu", "name": "Checkout on-call"})

    assert data["channel_type"] == "pagerduty"
    assert data["config_display"] == {"routing_key": "…abcd", "region": "eu", "name": "Checkout on-call"}
    assert (await storage.get_channel(data["id"])).config == {"routing_key": KEY, "region": "eu", "name": "Checkout on-call"}
    listed = await client.get(API)
    assert KEY not in listed.text


async def test_what_the_server_keeps_of_a_key_change_is_never_shown_or_taken(client):
    data = await _created(client, {"routing_key": KEY, "keyed": "mine"})
    assert "keyed" not in (await storage.get_channel(data["id"])).config

    answer = await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": NEW_KEY}})
    kept = (await storage.get_channel(data["id"])).config["keyed"]
    assert kept and "keyed" not in answer.text and "keyed" not in (await client.get(API)).text

    await client.patch(f"{API}/{data['id']}", json={"config": {"name": "Checkout on-call", "keyed": None}})
    assert (await storage.get_channel(data["id"])).config["keyed"] == kept

    again = await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": KEY}})
    assert again.status_code == 200 and (await storage.get_channel(data["id"])).config["keyed"] != kept


@pytest.mark.parametrize(("config", "field"), [
    ({}, "routing_key"),
    ({"routing_key": "short"}, "routing_key"),
    ({"routing_key": KEY + "x"}, "routing_key"),
    ({"routing_key": KEY[:-1] + "-"}, "routing_key"),
    ({"routing_key": KEY, "region": "mars"}, "region"),
    ({"routing_key": KEY, "region": "EU"}, "region"),
])
async def test_a_key_or_region_that_cant_be_used_is_a_422(client, config, field):
    answer = await _create(client, config)
    _refusal(answer, "invalid_config", field)
    assert answer.json()["error"]["message"] == {
        "routing_key": "routing_key must be a PagerDuty integration key: 32 letters and digits",
        "region": "region must be us or eu",
    }[field]
    assert (await client.get(API)).json()["data"] == []


# --- editing ----------------------------------------------------------------------------------------


async def test_the_mask_sent_back_keeps_the_key(client):
    data = await _created(client, {"routing_key": KEY, "name": "on-call"})

    answer = await client.patch(f"{API}/{data['id']}", json={"config": {**data["config_display"], "name": "Checkout on-call"}})

    assert answer.status_code == 200, answer.text
    assert (await storage.get_channel(data["id"])).config == {"routing_key": KEY, "name": "Checkout on-call"}


async def test_a_short_key_in_an_edit_is_a_422_and_changes_nothing(client):
    data = await _created(client, {"routing_key": KEY})

    _refusal(await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": "short"}}), "invalid_config", "routing_key")
    _refusal(await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": None}}), "invalid_config", "routing_key")
    _refusal(await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": NEW_KEY, "region": "mars"}}), "invalid_config", "region")
    assert (await storage.get_channel(data["id"])).config == {"routing_key": KEY}


async def test_a_new_region_with_the_key_kept_asks_for_the_key_again(client):
    data = await _created(client, {"routing_key": KEY})

    for config in ({"region": "eu"}, {"routing_key": "…abcd", "region": "eu"}):
        _refusal(await client.patch(f"{API}/{data['id']}", json={"config": config}), "destination_changed", "routing_key")
    assert (await storage.get_channel(data["id"])).config == {"routing_key": KEY}

    answer = await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": NEW_KEY, "region": "eu"}})
    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["config_display"] == {"routing_key": "…wxyz", "region": "eu"}


async def test_us_written_out_is_where_no_region_already_sends(client):
    data = await _created(client, {"routing_key": KEY})
    answer = await client.patch(f"{API}/{data['id']}", json={"config": {"region": "us"}})
    assert answer.status_code == 200, answer.text


# --- the Test ---------------------------------------------------------------------------------------


async def test_a_test_sends_a_test_alert_then_its_resolve(client, pagerduty):
    data = await _created(client, {"routing_key": KEY, "region": "eu"})

    answer = await client.post(f"{API}/{data['id']}/test")

    assert answer.json()["data"] == {"delivered": True, "message": DELIVERED, "channel_id": data["id"]}
    assert pagerduty.paths == ["/eu/v2/enqueue", "/eu/v2/enqueue"]
    trigger, resolve = pagerduty.taken
    assert (trigger["event_action"], resolve["event_action"]) == ("trigger", "resolve")
    assert trigger["dedup_key"] == resolve["dedup_key"]
    assert trigger["payload"]["severity"] == "info"
    assert trigger["payload"]["summary"] == "AgentTel test alert: resolved at once, nothing is wrong"
    assert pagerduty.open == {}  # one alert, already resolved
    assert (await client.get(f"{API}/{data['id']}")).json()["data"]["last_test_status"] == "delivered"


async def test_each_test_is_an_alert_of_its_own(client, pagerduty):
    data = await _created(client, {"routing_key": KEY})

    for _ in range(2):
        await client.post(f"{API}/{data['id']}/test")

    assert len({body["dedup_key"] for body in pagerduty.taken}) == 2 and pagerduty.alerts_opened == 2


async def test_a_refused_key_says_to_check_it(client, pagerduty):
    data = await _created(client, {"routing_key": "Unknown" * 4 + "1234"})

    answer = await client.post(f"{API}/{data['id']}/test")

    assert answer.json()["data"]["message"] == "PagerDuty refused the alert: check the integration key and the service region (400)"
    assert answer.json()["data"]["delivered"] is False
    assert len(pagerduty.events) == 1  # a Test is one try, and no resolve follows a refused trigger
    assert (await client.get(f"{API}/{data['id']}")).json()["data"]["last_test_status"] == "failed"


async def test_a_resolve_that_didnt_go_says_the_test_alert_is_still_open(client, pagerduty):
    data = await _created(client, {"routing_key": KEY})
    pagerduty.statuses = [202, 500]

    answer = await client.post(f"{API}/{data['id']}/test")

    assert answer.json()["data"]["delivered"] is False
    assert answer.json()["data"]["message"] == (
        "PagerDuty took the test alert but not its resolve, so it's still open: resolve it in PagerDuty. "
        "PagerDuty had a server error (500)"
    )


async def test_pagerduty_down_says_so(client):
    with fake_pagerduty() as pagerduty:
        data = await _created(client, {"routing_key": KEY})
        pagerduty.statuses = [503]
        answer = await client.post(f"{API}/{data['id']}/test")

    assert answer.json()["data"]["message"] == "PagerDuty had a server error (503)"


# --- who may, and the record ------------------------------------------------------------------------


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


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_only_an_admin_changes_or_tests_a_channel_and_reads_are_masked(client, auth_on, pagerduty, role):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    admin, other = await _headers(Role.ADMIN, tenant), await _headers(role, tenant)
    created = await _create(client, {"routing_key": KEY}, admin)
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]

    for method, path, body in (
        ("POST", API, {"channel_type": "pagerduty", "config": {"routing_key": NEW_KEY}}),
        ("PATCH", f"{API}/{channel_id}", {"config": {"routing_key": NEW_KEY}}),
        ("POST", f"{API}/{channel_id}/test", None),
        ("DELETE", f"{API}/{channel_id}", None),
    ):
        answer = await client.request(method, path, json=body, headers=other)
        assert answer.status_code == 403, (method, path)
    assert pagerduty.events == []

    read = await client.get(f"{API}/{channel_id}", headers=other)
    assert read.json()["data"]["config_display"] == {"routing_key": "…abcd"}
    assert KEY not in read.text


async def test_each_change_and_test_is_in_the_audit_log_without_the_key(client, pagerduty):
    data = await _created(client, {"routing_key": KEY})
    assert (await client.patch(f"{API}/{data['id']}", json={"config": {"routing_key": NEW_KEY, "region": "eu"}})).status_code == 200
    assert (await client.post(f"{API}/{data['id']}/test")).status_code == 200

    entries = (await client.get("/api/audit?actor=person&limit=200")).json()["data"]
    mine = [e for e in entries if e["input_data"].get("channel_id") == data["id"]]
    assert sorted(e["description"] for e in mine) == [
        "Added a notification channel (pagerduty)",
        "Changed a notification channel (pagerduty): region, routing_key",
        "Tested a notification channel (pagerduty)",
    ]
    assert KEY not in str(mine) and NEW_KEY not in str(mine)


# --- what an agent's alerts leave behind ------------------------------------------------------------


@pytest.fixture
def agent():
    from agenttel_server.agents.slo.agent import SloAgent

    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    yield agent


@pytest.fixture
async def sends_stop():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


@pytest.mark.parametrize("change", ["key", "region", "removed"])
async def test_a_resolve_sent_as_the_key_changes_carries_the_hash_alone(client, agent, sends_stop, change):
    """The old key's resolves are sent by the notification service, as a page is: with the same hash as the trigger,
    so they close its alert, and never the key we keep, which names the tenant."""
    with fake_pagerduty(keys=frozenset({KEY, NEW_KEY})) as pd:
        channel_id = await _pagerduty_channel(key=KEY)
        await _fire(agent, _budget("s1"))

        if change == "removed":
            assert (await client.delete(f"{API}/{channel_id}")).status_code == 200
        else:
            config = {"routing_key": NEW_KEY} if change == "key" else {"routing_key": KEY, "region": "eu"}
            assert (await client.patch(f"{API}/{channel_id}", json={"config": config})).status_code == 200
        await _settled()

    sent = sent_dedup_key(outage_key(get_tenant_id(), "checkout"))
    assert [(body["event_action"], body["routing_key"], body["dedup_key"]) for body in pd.taken] == [
        ("trigger", KEY, sent), ("resolve", KEY, sent),
    ]
    assert pd.open == {}
    for body in pd.events:
        assert get_tenant_id() not in json.dumps(body)


async def test_a_pagerduty_channel_saved_before_sends_nothing_and_stops_nothing(client, agent, sends_stop, monkeypatch):
    """A channel saved with the fields PagerDuty's config once had (an integration_key, no routing_key) has nothing to
    send with: it is listed as such, and the other channels and the bell get the alert as before."""
    slack: list[str] = []

    async def deliver(channel, recipient, subject, body, max_retries=3, still_wanted=None):
        slack.append(subject)
        return dispatchers_base.DeliveryOutcome(delivered=True)

    monkeypatch.setattr(notification_service._dispatchers["slack"], "deliver_with_retry", deliver)
    channel_id = f"pd-{uuid.uuid4().hex[:6]}"
    await storage.save_channel(NotificationChannel(
        id=channel_id, channel_type="pagerduty",
        config={"integration_key": KEY, "service_name": "Checkout on-call", "severity_mapping": {}},
    ))
    await _slack_channel()

    with fake_pagerduty() as pd:
        await _fire(agent, _budget("s1"))

    assert pd.events == []
    assert await _pagerduty_records() == [
        ("failed", "This channel has no integration key saved"),
    ]
    assert slack == ["POST /pay on checkout is burning its availability budget (99.9%)"]
    assert [subject for subject, _ in await _records("in_app")] == slack
    read = await client.get(f"{API}/{channel_id}")
    assert read.status_code == 200 and KEY not in read.text


async def _pagerduty_records() -> list[tuple[str, str | None]]:
    return [(n.status, n.note) for n in await storage.list_notifications(limit=None) if n.channel_type == "pagerduty"]
