"""A request for approval reaches every channel the tenant has on, and the bell.

    an agent or a person asks ──▶ the bell ──▶ each channel, on its own, whatever the risk
    every 30 s, while it waits ──▶ a channel that missed it, or that wasn't on yet, and nobody else
    approved, rejected or closed ──▶ no new try starts, to anyone

Who has a request is kept on the request itself, approvals.handed, so a restart and a second process know it too:

    {"<channel id>": {"missed_at": null}}      it has it, or it's on its way
    {"<channel id>": {"missed_at": "<when>"}}  it turned out not to reach it, so it's owed it again
    no record for a channel                    nobody has sent it there yet, so it's owed it
    NULL in place of all of it                 saved before requests went to channels: it stays in the app

Nothing here leaves the process but to a mail server on loopback. Each schema test runs in a schema of its own on a raw
connection, in a transaction that is rolled back.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision, ApprovalRequest
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.platform import destinations
from agenttel_server.platform.approval import (
    approval_workflow,
    close_freeze_requests,
    close_lift_requests,
)
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers import slack as slack_module
from agenttel_server.platform.dispatchers import webhook as webhook_module
from agenttel_server.platform.notifications import notification_service
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from agenttel_server.platform.storage.schema import approvals
from tests.test_alerts_reach_every_channel import (
    BELL,
    CONFIG,
    _budget,
    _channel,
    _cycle,
    _Receivers,
    _settled,
)
from tests.test_approval_workflow import _action, built_in  # noqa: F401  (built_in is a fixture)
from tests.test_mail_outcomes import _Smtp
from tests.test_slo_proposal_agent_target_storage import VERSIONS, _scratch_schema, _sql
from tests.test_slo_remove import _audit, _slo

ASK = "Record a deployment freeze on checkout?"
AGENT_ASKS = "The Error Budget agent is asking for your approval. Risk: high."
HAS_IT = {"missed_at": None}
MODULE = "agenttel_server.platform.approval_delivery"
APP = "https://agenttel.example.com"
named = pytest.mark.usefixtures("built_in")  # "The Error Budget agent": an agent has its name while it's registered


@pytest.fixture(autouse=True)
def _tried_at_every_sweep(monkeypatch):
    """The sweeps here run within milliseconds. How long a channel waits: test_a_channel_waits_as_long_as_for_a_burn_alert."""
    if importlib.util.find_spec(MODULE):
        monkeypatch.setattr(f"{MODULE}._LONGEST_WAIT", timedelta(0))


class _Servers(_Receivers):
    """The burn alerts' stand-in, for a send that is also asked whether it's still wanted."""

    async def __call__(self, *args, still_wanted=None, **kwargs):
        return await super().__call__(*args, **kwargs)


@pytest.fixture
def receivers(monkeypatch) -> _Servers:
    stand_in = _Servers()
    for dispatcher in notification_service._dispatchers.values():
        monkeypatch.setattr(dispatcher, "deliver_with_retry", stand_in)
    return stand_in


@pytest.fixture(autouse=True)
async def _nothing_left_running():
    yield
    await notification_service.stop_background_sends(grace_seconds=0)


async def _ask(description: str = ASK, *, risk: str = "high", person: str | None = None) -> ApprovalRequest:
    return await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_deployment_freeze",
        description=description, reasoning="Its budget is down to 4.2% left.", risk_level=risk,
        params={"service": "checkout", "budget_remaining": 0.042}, person=person,
    )


async def _row(request: ApprovalRequest) -> dict:
    """The request as it's stored, whichever tenant reads it and whatever columns there are."""
    async with storage.db.execute("SELECT to_jsonb(a) FROM approvals a WHERE id = ?", (request.id,)) as cur:
        return json.loads((await cur.fetchone())[0])


async def _take(request: ApprovalRequest, to: str, expected: dict | None = None) -> bool:
    return await storage.take_handover(request.id, to, expected)


async def _missed(request: ApprovalRequest, to: str) -> dict:
    """The record a miss leaves."""
    at = datetime.now(timezone.utc)
    await storage.missed_handover(request.id, to, at)
    return {"missed_at": at.isoformat()}


async def _send_owed(*, settle: bool = True) -> None:
    """A sweep, for the current tenant."""
    from agenttel_server.platform.approval_delivery import send_owed

    await send_owed()
    if settle:
        await _settled()


async def _asked(**kwargs) -> ApprovalRequest:
    """``_ask``, and its first sends ended."""
    request = await _ask(**kwargs)
    await _settled()
    return request


async def _bell() -> list[tuple[str, str, str]]:
    return [(one.subject, one.body, one.link) for one, _read in await storage.list_inbox("someone", limit=50)]


def _held(servers, *channels: str) -> None:
    servers.held.update({channel: asyncio.Event() for channel in channels})


def _let_go(servers) -> None:
    for held in servers.held.values():
        held.set()
    servers.held.clear()


# --- who gets it ---------------------------------------------------------------------------------------


async def _error_budget_agent_asks(agents) -> None:
    await agents["error_budget"].act(_action(agents["error_budget"], "enforce_deployment_freeze", ASK))


async def _slo_agent_asks(agents) -> None:
    await agents["slo"].act(_action(agents["slo"], "create_slo", "Create an availability SLO for checkout POST /pay"))


async def _custom_agent_asks(_agents) -> None:
    agent = CustomAgent({"agent_id": "custom-stock", "name": "Stock Agent", "rules": []})
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="require-approval")
    agent_registry.register(agent)  # what gives it its name
    try:
        await agent.act(AgentAction(
            id="a1", agent_id=agent.id, action_type="custom_alert", description="Errors are high on checkout",
            params={"service": "checkout", "severity": "low"}, tenant_id=get_tenant_id(),
        ))
    finally:
        agent_registry.unregister(agent.id)


async def _a_person_asks(_agents) -> None:
    from agenttel_server.agents.error_budget.tools import (
        DeployFreezeInput,
        _tool_enforce_deploy_freeze,
    )

    await _tool_enforce_deploy_freeze(
        DeployFreezeInput(service="checkout", reason="a bad release"), ToolCallContext(tenant_id=get_tenant_id(), person="priya"),
    )


@pytest.mark.parametrize("asks,subject,who,risk", [
    (_error_budget_agent_asks, ASK, "The Error Budget agent", "high"),
    (_slo_agent_asks, "Create an availability SLO for checkout POST /pay", "The SLO agent", "medium"),
    (_custom_agent_asks, "Errors are high on checkout", "The Stock agent", "low"),
    (_a_person_asks, "Enforce deploy freeze on checkout: a bad release", "priya", "high"),
])
async def test_a_request_reaches_every_channel_once_and_the_bell(built_in, receivers, asks, subject, who, risk):  # noqa: F811
    channels = [await _channel("slack"), await _channel("webhook"), await _channel("webhook", "second"), await _channel("email")]

    await asks(built_in)
    await _settled()

    body = f"{who} is asking for your approval. Risk: {risk}."
    assert sorted(receivers.got) == sorted((channel, subject, body) for channel in channels)
    assert await _bell() == [(subject, body, "/decisions")]


@pytest.mark.parametrize("risk", ["low", "medium", "high", "critical"])
@named
async def test_it_goes_out_whatever_its_risk(receivers, risk):
    slack = await _channel("slack")

    await _asked(risk=risk)

    assert receivers.got == [(slack, ASK, f"The Error Budget agent is asking for your approval. Risk: {risk}.")]


async def test_a_channel_thats_off_gets_nothing(receivers):
    on = await _channel("slack")
    await _channel("webhook", enabled=False)

    await _asked()
    assert receivers.tried == [on]
    await _send_owed()

    assert receivers.tried == [on]


@named
async def test_with_no_channel_on_its_in_the_app_once(receivers):
    await _channel("slack", enabled=False)

    await _asked()
    assert await _bell() == [(ASK, AGENT_ASKS, "/decisions")]
    await _send_owed()

    assert len(await _bell()) == 1
    assert receivers.tried == []


@pytest.mark.parametrize("address", [APP, f"{APP}/"])
@named
async def test_a_channels_message_ends_with_where_to_answer(receivers, monkeypatch, address):
    monkeypatch.setattr(settings, "frontend_url", address)
    channels = [await _channel(channel_type) for channel_type in CONFIG]

    await _asked()

    assert sorted(receivers.got) == sorted((channel, ASK, f"{AGENT_ASKS}\n\n{APP}/decisions") for channel in channels)
    assert await _bell() == [(ASK, AGENT_ASKS, "/decisions")]
    assert {one.body for one in await storage.list_notifications()} == {AGENT_ASKS}


@pytest.mark.parametrize("address", ["", "agenttel.example.com", "javascript:alert(1)"])
@named
async def test_with_no_address_for_the_app_a_message_has_no_link(receivers, monkeypatch, address):
    monkeypatch.setattr(settings, "frontend_url", address)
    slack = await _channel("slack")

    await _asked()

    assert receivers.got == [(slack, ASK, AGENT_ASKS)]


async def test_a_tenants_request_goes_to_its_own_channels_only(receivers, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    set_tenant_id(second)
    theirs = await _channel("webhook")
    set_tenant_id(first)
    ours = await _channel("webhook")
    receivers.down.add(ours)

    await _asked()
    assert set(receivers.tried) == {ours}
    receivers.down.clear()
    set_tenant_id(second)
    await _send_owed()
    assert receivers.got == [] and await storage.list_notifications() == []
    set_tenant_id(first)
    await _send_owed()

    assert receivers.copies() == {ours: 1}
    assert theirs not in receivers.tried


@pytest.fixture
def posted(monkeypatch) -> list[httpx.Request]:
    """What the real Slack and webhook dispatchers post, answered by ``posted.answer`` (200)."""
    class Posted(list):
        @staticmethod
        async def answer(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

    requests = Posted()

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return await requests.answer(request)

    async def allowed(url):
        return None

    for module in (slack_module, webhook_module):
        monkeypatch.setattr(module, "check_url", allowed)
        monkeypatch.setattr(module, "delivery_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    return requests


@named
async def test_each_kind_of_channel_gets_it_in_its_own_form(posted, monkeypatch, no_mail_settings):
    """Slack's markup escaped, the webhook signed, the mail plain, through the real dispatchers."""
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    monkeypatch.setattr(settings, "frontend_url", APP)
    destinations._parse_allowlist.cache_clear()
    server = _Smtp()
    try:
        await _channel("slack")
        await _channel("webhook", config={**CONFIG["webhook"], "secret": "shared"})
        await _channel("email", config={"smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False, "to": "ops@example.com"})
        await _asked(description="Scale <!channel> up?")
    finally:
        server.stop()
        destinations._parse_allowlist.cache_clear()

    by_host = {request.url.host: request for request in posted}
    assert set(by_host) == {"hooks.slack.com", "pager.example.com"} and len(posted) == 2
    text = json.loads(by_host["hooks.slack.com"].content)["text"]
    assert "Scale &lt;!channel&gt; up?" in text and f"{APP}/decisions" in text
    hook = by_host["pager.example.com"]
    payload = json.loads(hook.content)
    assert (payload["subject"], payload["body"]) == ("Scale <!channel> up?", f"{AGENT_ASKS}\n\n{APP}/decisions")
    assert hook.headers["X-AgentTel-Signature"] == hmac.new(b"shared", hook.content, hashlib.sha256).hexdigest()
    assert sorted((one.channel_type, one.status) for one in await storage.list_notifications()) == [
        ("email", "sent"), (BELL, "sent"), ("slack", "sent"), ("webhook", "sent"),
    ]


@named
async def test_slack_is_named_no_role_for_a_request_or_a_burn_alert(posted):
    """A request is for "approvers" and a burn alert for "ops-team": neither is a Slack channel, so neither reaches
    Slack as its ``channel``, and the webhook's own channel stands. One the channel's own settings name still goes,
    also from ``channel`` when ``channel_name`` is only spaces."""
    await _channel("slack")
    await _channel("slack", "named", config={**CONFIG["slack"], "channel_name": "#reliability"})
    await _channel("slack", "blank", config={**CONFIG["slack"], "channel_name": "   ", "channel": "#ops"})

    agent = SloAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy="auto-approve")

    await _asked()
    await _cycle(agent, _budget())

    sent = sorted(
        ("burning" in payload["text"], payload.get("channel", "")) for payload in (json.loads(one.content) for one in posted)
    )
    assert sent == [(False, ""), (False, "#ops"), (False, "#reliability"), (True, ""), (True, "#ops"), (True, "#reliability")]


# --- one that misses it --------------------------------------------------------------------------------


async def test_one_thats_down_gets_it_when_its_back_and_nobody_gets_it_twice(receivers):
    slack, webhook, email = await _channel("slack"), await _channel("webhook"), await _channel("email")
    receivers.down.add(email)

    await _asked()
    assert receivers.copies() == {slack: 1, webhook: 1}
    await _send_owed()
    assert receivers.tried.count(email) == 2
    receivers.down.clear()
    for _ in range(3):
        await _send_owed()

    assert receivers.copies() == {email: 1, slack: 1, webhook: 1}
    assert receivers.tried.count(email) == 3
    assert len(await _bell()) == 1


async def _approved(request) -> None:
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=True, decided_by="priya"))


async def _rejected(request) -> None:
    await approval_workflow.resolve(request.id, ApprovalDecision(approved=False, decided_by="priya"))


async def _freeze_requests_closed(_request) -> None:
    assert await close_freeze_requests(["checkout"], "Budget recovered")


async def _lift_requests_closed(request) -> None:
    assert await close_lift_requests([request.id], "Freeze ended")


async def _slo_removed(_request) -> None:
    slo = await _slo("checkout")
    await storage.remove_slo(slo.id, "ops", _audit(slo))


@pytest.mark.parametrize("answered", [_approved, _rejected, _freeze_requests_closed, _lift_requests_closed, _slo_removed])
async def test_nothing_goes_out_once_its_answered_or_closed(receivers, answered):
    slack, webhook = await _channel("slack"), await _channel("webhook")
    receivers.down.add(webhook)
    if answered is _lift_requests_closed:
        request = await approval_workflow.create_request(
            agent_id="error-budget-agent", action_id="a", action_type="lift_deploy_freeze", description=ASK, reasoning="r",
            params={"service": "checkout", "freeze_id": "f-1"},
        )
        await _settled()
    else:
        request = await _asked()
    assert (receivers.copies(), receivers.tried.count(webhook)) == ({slack: 1}, 1)

    await answered(request)
    assert (await storage.get_approval(request.id)).status.value != "pending"
    receivers.down.clear()
    await _channel("email")  # and one added since
    tried = list(receivers.tried)
    for _ in range(2):
        await _send_owed()

    assert receivers.tried == tried


async def test_one_answered_while_its_in_line_doesnt_go(receivers):
    slack = await _channel("slack")
    _held(receivers, slack)
    await _ask("The first?")
    second = await _ask("The second?")
    await asyncio.sleep(0.1)
    assert receivers.tried == [slack]  # the second waits for the first

    await _rejected(second)
    _let_go(receivers)
    await _settled()

    assert [subject for _, subject, _ in receivers.got] == ["The first?"]


async def test_one_answered_between_two_tries_isnt_tried_again(posted):
    """Through the real dispatcher, whose send makes three tries when nobody answers the request."""
    await _channel("webhook")
    await _ask("The first?")

    async def refused(_request) -> httpx.Response:
        return httpx.Response(503)

    async def refused_as_a_person_answers(_request) -> httpx.Response:
        for request in await approval_workflow.list_pending():
            await _rejected(request)
        return httpx.Response(503)

    await _settled()
    assert len(posted) == 1
    posted.answer = refused
    await _ask("The second?")
    await _settled()
    assert len(posted) == 4
    posted.answer = refused_as_a_person_answers
    await _ask("The third?")
    await _settled()

    assert len(posted) == 5


async def test_a_miss_the_database_didnt_take_is_written_when_its_back(receivers, monkeypatch):
    slack, webhook = await _channel("slack"), await _channel("webhook")
    receivers.down.add(webhook)
    await _asked(description="The first?")
    assert (receivers.copies(), receivers.tried.count(webhook)) == ({slack: 1}, 1)
    monkeypatch.setattr(f"{MODULE}._WRITE_AGAIN_SECONDS", 0.01)
    write, failures = storage.missed_handover, []

    async def down_twice(*args):
        if len(failures) < 2:
            failures.append(args)
            raise ConnectionError("db-secret")
        await write(*args)

    monkeypatch.setattr(storage, "missed_handover", down_twice)
    request = await _asked(description="The second?")
    async with asyncio.timeout(5):
        while (await _row(request))["handed"][webhook] == HAS_IT:
            await asyncio.sleep(0.02)
    receivers.down.clear()
    await _send_owed()

    assert len(failures) == 2
    assert receivers.copies() == {slack: 2, webhook: 2}


async def test_sweeps_at_once_send_one_copy(receivers):
    slack, webhook = await _channel("slack"), await _channel("webhook")
    receivers.down.update((slack, webhook))
    await _asked()
    assert sorted(receivers.tried) == sorted((slack, webhook))
    receivers.down.clear()

    await asyncio.gather(*(_send_owed(settle=False) for _ in range(6)))
    await _settled()

    assert receivers.copies() == {slack: 1, webhook: 1}
    assert len(await _bell()) == 1


async def test_two_who_read_the_same_send_one_copy(receivers):
    """As two processes would, each with what it read before the other wrote."""
    slack = await _channel("slack")
    receivers.down.add(slack)
    await _asked()
    assert receivers.tried == [slack]
    receivers.down.clear()
    from agenttel_server.platform.approval_delivery import send

    [waiting] = await storage.list_waiting_handovers()
    for _ in range(2):
        await send(waiting.request, waiting.handed)
    await _settled()

    assert receivers.copies() == {slack: 1}


async def test_a_sweep_that_races_the_first_send_adds_no_copy(receivers, monkeypatch):
    """The sweep reads the request, and sends it to everyone, before the first send has put anyone down."""
    channels = [await _channel("webhook", f"w{n}") for n in range(4)]
    await _asked(description="The first?")
    assert receivers.copies() == dict.fromkeys(sorted(channels), 1)
    take, reached, swept = storage.take_handover, asyncio.Event(), asyncio.Event()

    async def held_for_the_sweep(*args):
        if not reached.is_set():
            reached.set()
            await swept.wait()
        return await take(*args)

    monkeypatch.setattr(storage, "take_handover", held_for_the_sweep)
    asking = asyncio.create_task(_ask("The second?"))
    await reached.wait()
    await _send_owed()
    assert receivers.copies() == dict.fromkeys(sorted(channels), 2)
    swept.set()
    await asking
    await _settled()

    assert receivers.copies() == dict.fromkeys(sorted(channels), 2)
    assert len(await _bell()) == 2


async def test_after_a_restart_only_one_the_stop_cut_off_gets_it(receivers):
    slack, stuck = await _channel("slack"), await _channel("webhook", "stuck")
    _held(receivers, stuck)
    await _ask()
    await asyncio.sleep(0.2)
    assert receivers.copies() == {slack: 1}

    await notification_service.stop_background_sends(grace_seconds=0)
    receivers.held.clear()
    for _ in range(2):
        await _send_owed()

    assert receivers.copies() == {slack: 1, stuck: 1}


async def test_a_channel_added_or_turned_on_while_it_waits_gets_it(receivers):
    slack, off = await _channel("slack"), await _channel("webhook", enabled=False)
    await _asked()
    assert receivers.copies() == {slack: 1}

    added = await _channel("email")
    row = await storage.get_channel(off)
    await storage.save_channel(row.model_copy(update={"enabled": True}))
    for _ in range(2):
        await _send_owed()

    assert receivers.copies() == dict.fromkeys(sorted((slack, off, added)), 1)


@named
async def test_one_saved_before_requests_went_to_channels_stays_in_the_app(receivers):
    slack = await _channel("slack")
    before = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_id="a", action_type="create_slo", description="An old one?", reasoning="r",
    )
    await storage.save_approval(before)

    await _asked()
    assert receivers.got == [(slack, ASK, AGENT_ASKS)]
    await _send_owed()

    assert receivers.got == [(slack, ASK, AGENT_ASKS)]
    assert [subject for subject, _, _ in await _bell()] == [ASK]


async def test_no_secret_is_logged_or_kept_in_a_record(posted, monkeypatch, caplog, no_mail_settings):
    """Through the real dispatchers: delivered, refused, cut off with the address in the error, and channels that can't be read."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "127.0.0.1")
    destinations._parse_allowlist.cache_clear()
    server = _Smtp()
    server.stop()  # nobody listens there
    for channel_type in ("slack", "webhook"):
        await _channel(channel_type)
    await _channel("email", config={**CONFIG["email"], "smtp_host": "127.0.0.1", "smtp_port": server.port, "use_tls": False})

    async def refused(_request) -> httpx.Response:
        return httpx.Response(500, text="secret in the answer: url-secret")

    async def broken(request) -> httpx.Response:
        raise httpx.ConnectError(f"no route to {request.url} {request.headers}")

    async def no_channels(*args, **kwargs):
        raise RuntimeError(json.dumps(CONFIG))

    await _asked()
    assert len(posted) == 2
    for posted.answer in (refused, broken):
        await _asked()
    with monkeypatch.context() as unreadable:
        unreadable.setattr(notification_service, "channels_on", no_channels)
        await _ask()
        await _sweep_these(unreadable, get_tenant_id())
    destinations._parse_allowlist.cache_clear()

    records = await storage.list_notifications(limit=None)
    assert {(one.channel_type, one.status) for one in records} >= {
        ("slack", "sent"), ("slack", "failed"), ("webhook", "sent"), ("webhook", "failed"), ("email", "failed"),
    }
    assert "is saved, but telling people about it failed: RuntimeError" in caplog.text
    assert f"Requests for approval not sent again for tenant {get_tenant_id()}: RuntimeError" in caplog.text
    written = caplog.text + "".join(one.model_dump_json() for one in records)
    for secret in ("slack-secret", "url-secret", "header-secret", "mail-secret"):
        assert secret not in written


# --- the sweep over every tenant -----------------------------------------------------------------------


async def _sweep_these(monkeypatch, *tenants: str) -> None:
    from agenttel_server.platform.approval_delivery import sweep_once

    async def these() -> list[str]:
        return list(tenants)

    monkeypatch.setattr(storage, "list_active_tenant_ids", these)
    await sweep_once()
    await _settled()


async def test_a_tenant_whose_sweep_fails_doesnt_stop_the_next(receivers, monkeypatch, isolated_test_tenant):
    first, second = f"{isolated_test_tenant}-a", f"{isolated_test_tenant}-b"
    channels = []
    for tenant in (first, second):
        set_tenant_id(tenant)
        channels.append(await _channel("webhook", tenant[-1]))
        receivers.down.add(channels[-1])
        await _asked()
    assert sorted(receivers.tried) == sorted(channels)
    receivers.down.clear()
    set_tenant_id(isolated_test_tenant)
    channels_on = notification_service.channels_on

    async def down_for_the_first(*args, **kwargs):
        if get_tenant_id() == first:
            raise RuntimeError("down")
        return await channels_on(*args, **kwargs)

    monkeypatch.setattr(notification_service, "channels_on", down_for_the_first)
    await _sweep_these(monkeypatch, first, second)

    assert receivers.copies() == {channels[1]: 1}
    assert get_tenant_id() == isolated_test_tenant


async def test_the_loop_outlives_a_sweep_that_cant_list_the_tenants(monkeypatch, caplog):
    """New: the loop, and that a sweep's failure is one line with the error's type."""
    from agenttel_server.platform import approval_delivery

    tried = asyncio.Event()
    calls: list[int] = []

    async def down():
        calls.append(1)
        if len(calls) == 2:
            tried.set()
        raise RuntimeError("postgres://user:db-secret@db")

    monkeypatch.setattr(storage, "list_active_tenant_ids", down)
    monkeypatch.setattr(approval_delivery, "_SWEEP_SECONDS", 0)
    loop = asyncio.create_task(approval_delivery.sweep_loop())
    await asyncio.wait_for(tried.wait(), 5)
    loop.cancel()

    assert "Requests for approval not sent again: RuntimeError" in caplog.text
    assert "db-secret" not in caplog.text


# --- the delivery itself (new: units of the module) ----------------------------------------------------


@pytest.mark.parametrize("out_for,waits", [(1, 0.5), (60, 30), (240, 120), (86_400, 120)])
def test_a_channel_waits_as_long_as_for_a_burn_alert(out_for, waits):
    from agenttel_server.agents.slo.alert_delivery import _owed_now
    from agenttel_server.platform.notifications import due_again

    raised_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    missed_at = raised_at + timedelta(seconds=out_for)
    burn = {"raised_at": raised_at.isoformat(), "missed_at": missed_at.isoformat()}

    for after, due in ((waits - 0.1, False), (waits, True)):
        now = missed_at + timedelta(seconds=after)
        assert due_again(raised_at, missed_at, now, timedelta(minutes=2)) is due
        assert _owed_now(burn, raised_at, now) is due


async def test_a_stop_as_a_channel_is_put_down_leaves_it_owed(monkeypatch):
    """The write is made, but the server stops before the send hears of it."""
    from agenttel_server.platform.approval_delivery import ApprovalDelivery

    request = await _ask()
    take, writing = storage.take_handover, asyncio.Event()

    async def slow(*args):
        writing.set()
        await asyncio.sleep(0.05)
        return await take(*args)

    monkeypatch.setattr(storage, "take_handover", slow)
    delivery = ApprovalDelivery(request, {})
    sending = asyncio.create_task(delivery.taken("c-1"))
    await writing.wait()
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert (await _row(request))["handed"]["c-1"] == HAS_IT
    await delivery.not_sent("c-1")

    assert (await _row(request))["handed"]["c-1"]["missed_at"] is not None


async def test_one_who_didnt_take_it_cant_mark_it_missed():
    from agenttel_server.platform.approval_delivery import ApprovalDelivery

    request = await _ask()
    first, second = ApprovalDelivery(request, {}), ApprovalDelivery(request, {})
    assert await first.taken("c-1") is True
    assert await second.taken("c-1") is False
    await second.not_sent("c-1")

    assert (await _row(request))["handed"]["c-1"] == HAS_IT


async def test_a_write_that_fails_sends_nothing_and_says_only_what_kind_it_was(monkeypatch, caplog):
    from agenttel_server.platform.approval_delivery import ApprovalDelivery

    request = await _ask()

    async def down(*args):
        raise RuntimeError("db-secret")

    monkeypatch.setattr(storage, "take_handover", down)

    assert await ApprovalDelivery(request, {}).taken("c-1") is False
    assert "RuntimeError" in caplog.text and "db-secret" not in caplog.text


# --- who has a request, kept on it ---------------------------------------------------------------------


async def test_a_request_keeps_who_asked_and_that_it_goes_to_channels():
    persons, agents = await _row(await _ask(person="priya")), await _row(await _ask())

    assert (persons.get("asked_by"), agents.get("asked_by")) == ("priya", None)
    assert "asked_by" in agents
    assert isinstance(persons["handed"], dict) and isinstance(agents["handed"], dict)


async def test_a_channel_is_put_down_as_having_it_once_until_it_misses():
    request = await _ask()
    assert "c-1" not in (await _row(request)).get("handed", {"c-1": "not kept"})

    assert await _take(request, "c-1") is True
    assert (await _row(request))["handed"]["c-1"] == HAS_IT
    assert await _take(request, "c-1") is False
    assert await _take(request, "c-1", HAS_IT) is True  # what the record says is what's compared, not that there is one
    missed = await _missed(request, "c-1")
    assert (await _row(request))["handed"]["c-1"] == missed
    await _missed(request, "c-1")
    assert (await _row(request))["handed"]["c-1"] == missed  # a miss keeps its time
    assert await _take(request, "c-1") is False
    assert await _take(request, "c-1", missed) is True
    assert (await _row(request))["handed"]["c-1"] == HAS_IT


async def test_a_miss_makes_no_record_for_one_nobody_sent_it_to():
    request = await _ask()
    before = (await _row(request)).get("handed")
    assert before is not None

    await _missed(request, "c-1")

    assert (await _row(request))["handed"] == before


async def test_of_many_who_send_it_to_one_channel_at_once_one_does():
    request = await _ask()
    assert (await _row(request)).get("handed") is not None

    took = await asyncio.gather(*(_take(request, "c-1") for _ in range(8)))
    others = await asyncio.gather(*(_take(request, f"c-{i}") for i in range(2, 8)))

    assert sorted(took) == [False] * 7 + [True]
    assert all(others)
    assert {f"c-{i}" for i in range(1, 8)} <= set((await _row(request))["handed"])  # none of the writes lost another's


@pytest.mark.parametrize("approved", [True, False])
async def test_nobody_is_put_down_as_having_one_thats_answered(approved):
    request = await _ask()
    assert (await _row(request)).get("handed") is not None
    assert await _take(request, "c-1") is True

    await approval_workflow.resolve(request.id, ApprovalDecision(approved=approved, decided_by="priya"))

    assert await _take(request, "c-2") is False
    assert "c-2" not in (await _row(request))["handed"]
    assert await storage.list_waiting_handovers() == []


async def test_another_tenant_neither_sees_nor_changes_who_has_it(isolated_test_tenant):
    request = await _ask(person="priya")
    before = (await _row(request)).get("handed")
    assert before is not None

    set_tenant_id(f"{isolated_test_tenant}-other")
    assert await storage.list_waiting_handovers() == []
    assert await _take(request, "c-1") is False
    set_tenant_id(isolated_test_tenant)
    assert await _take(request, "c-1") is True
    set_tenant_id(f"{isolated_test_tenant}-other")
    await _missed(request, "c-1")
    set_tenant_id(isolated_test_tenant)

    assert (await _row(request))["handed"] == {**before, "c-1": HAS_IT}
    [waiting] = await storage.list_waiting_handovers()
    assert (waiting.request, waiting.asked_by, waiting.handed) == (
        await storage.get_approval(request.id), "priya", {**before, "c-1": HAS_IT},
    )


async def test_saving_a_request_again_leaves_who_has_it():
    request = await _ask(person="priya")
    assert (await _row(request)).get("handed") is not None
    await _take(request, "c-1")
    before = await _row(request)

    await storage.save_approval(request)
    await storage.save_approval(request, asked_by="sam", handed={})

    assert await _row(request) == before


async def test_one_saved_before_requests_went_to_channels_is_never_waiting_to():
    request = ApprovalRequest(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_id="a", action_type="create_slo", description=ASK, reasoning="r",
    )
    await storage.save_approval(request)

    row = await _row(request)
    assert (row.get("handed", "not kept"), row.get("asked_by", "not kept")) == (None, None)
    assert await storage.list_waiting_handovers() == []
    assert await _take(request, "c-1") is False
    await _missed(request, "c-1")
    assert (await _row(request))["handed"] is None


async def test_the_api_says_neither_who_asked_nor_who_has_it(client):
    request = await _ask(person="priya")
    assert (await _row(request)).get("asked_by") == "priya"

    listed = await client.get("/api/approvals")
    answered = await client.post(f"/api/approvals/{request.id}", json={"approved": False, "decided_by": "priya"})

    [one] = [r for r in listed.json()["data"] if r["id"] == request.id]
    assert answered.status_code == 200
    for answer in (one, answered.json()["data"], request.model_dump()):
        assert not {"asked_by", "handed"} & set(answer)


# --- the schema: revision 021, the storage bootstrap and schema.py --------------------------------------


NEW_COLUMNS = {"asked_by": ("text", "YES", None), "handed": ("jsonb", "YES", None)}


def _revision() -> Path:
    (path,) = VERSIONS.glob("021_*.py")
    return path


async def _columns(conn, schema: str) -> dict[str, tuple]:
    rows = await conn.fetch(
        """SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns
           WHERE table_schema = $1 AND table_name = 'approvals'""",
        schema,
    )
    return {r["column_name"]: (r["data_type"], r["is_nullable"], r["column_default"]) for r in rows}


def test_schema_py_has_both_columns_and_the_revision_follows_020():
    assert NEW_COLUMNS.keys() <= set(approvals.c.keys())
    assert all(approvals.c[name].nullable for name in NEW_COLUMNS)
    text = _revision().read_text()
    assert 'revision: str = "021"' in text and 'down_revision: str | None = "020"' in text


async def test_the_bootstrap_has_the_columns_the_revision_adds_and_takes_away(_pg_storage):
    """From approvals as it was before them (the bootstrap's, less both), up twice and back down, and the bootstrap over it."""
    async with _scratch_schema(_pg_storage) as (conn, schema):
        await conn.execute(_PG_SCHEMA)
        fresh = await _columns(conn, schema)
        assert {name: fresh.get(name) for name in NEW_COLUMNS} == NEW_COLUMNS

        for name in NEW_COLUMNS:
            await conn.execute(f"ALTER TABLE approvals DROP COLUMN {name}")
        before = await _columns(conn, schema)
        await conn.execute(
            """INSERT INTO approvals (id, tenant_id, agent_id, action_id, action_type, created_at)
               VALUES ('r1', 't1', 'slo-agent', 'a1', 'create_slo', '2026-12-01T00:00:00+00:00')""",
        )
        for _ in range(2):  # IF NOT EXISTS: a second run changes nothing
            for statement in _sql(_revision(), "upgrade"):
                await conn.execute(statement)
            assert await _columns(conn, schema) == fresh
        assert await conn.fetchval("SELECT to_jsonb(a) -> 'handed' FROM approvals a WHERE id = 'r1'") == "null"  # no backfill

        for statement in _sql(_revision(), "downgrade"):
            await conn.execute(statement)
        assert await _columns(conn, schema) == before
        await conn.execute(_PG_SCHEMA)
        assert await _columns(conn, schema) == fresh
