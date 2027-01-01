"""What a channel that keeps an alert open gets: burn alerts' events, one alert per outage, and nothing else.

    a critical or high burn alert fires ─────▶ a trigger, keyed by the outage (its service)
    it turns critical, or another SLO joins ─▶ a trigger with the same key: the same alert there
    a clear that leaves one open ────────────▶ nothing
    the clear that ends the outage ──────────▶ a resolve with the same key, whatever severity cleared last
    a request for approval, any notice ──────▶ nothing, and it isn't put down as owed

The channel is the kit's stand-in type whose dispatcher takes events (tests/kit/pager.py), registered for the test.
The SLO agent sends through the real ``send_alert``, its records and its resends; only the waits between tries are
skipped.
"""

from __future__ import annotations

import ast
import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import agenttel_server
from agenttel_server.agents.error_budget import warning_delivery
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.slo import alert_delivery
from agenttel_server.agents.slo import handlers as slo_handlers
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.platform import approval_delivery
from agenttel_server.platform.alert_events import (
    SUMMARY_LIMIT,
    AlertEvent,
    page_summary,
    sent_dedup_key,
)
from agenttel_server.platform.approval import approval_workflow, waiting_handovers
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.dispatchers import base as dispatchers_base
from agenttel_server.platform.notifications import Alert, notification_service
from agenttel_server.platform.slo.burn_events import OPEN_BURN_ALERTS, outage_key
from tests.alert_text import figures_of
from tests.kit.pager import pager_fixture  # noqa: F401 - the kit's fixture, pager
from tests.kit.receivers import (  # noqa: F401 - receivers is the kit's fixture
    Receivers,
    add_channel,
    receivers,
)

ROWS = {"critical": (1, 14.4), "high": (6, 6.0), "medium": (24, 3.0)}


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch):
    """Between a send's tries, and before whoever missed one is due again: the cycles here run within milliseconds."""
    async def sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(dispatchers_base, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(alert_delivery, "_LONGEST_WAIT", timedelta(0))


@pytest.fixture
def agent() -> SloAgent:
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    return agent


def _budget(slo_id: str, severity: str = "critical", *, slo_type: str = "availability", service: str = "checkout") -> dict:
    hours, threshold = ROWS[severity]
    return {
        "slo_id": slo_id, "slo_name": f"name-{slo_id}", "service": service, "operation": "POST /pay",
        "slo_type": slo_type, "statement_short": "99.9%" if slo_type == "availability" else "99% under 250 ms",
        "budget_remaining": 0.5, "burn_rate": 20.0,
        "burn_alerts": [{"severity": severity, "threshold": threshold, "long_window_hours": hours, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }


async def _settled() -> None:
    await notification_service.stop_background_sends(grace_seconds=5)


async def _fire(agent: SloAgent, *budgets: dict) -> None:
    await agent.act_on_decided(await agent._decide_burn_rate_alerts(list(budgets)))
    await _settled()


async def _clear(agent: SloAgent, *cleared: tuple[str, str]) -> None:
    """Clears these (SLO, severity) alerts in one run, from what the agent has open."""
    opened = agent.memory.get(OPEN_BURN_ALERTS)
    entries = [
        {
            "slo_id": slo_id, "slo_name": f"name-{slo_id}", "service": opened[slo_id][severity]["service"],
            "operation": "POST /pay", "slo_type": "availability", "statement_short": "99.9%", "budget_remaining": 0.4,
            "reason": "stopped_firing", "severities": [{"severity": severity, "fired_at": opened[slo_id][severity]["fired_at"]}],
        }
        for slo_id, severity in cleared
    ]
    await agent.act_on_decided(await agent._decide_cleared_burn_alerts(entries))
    await _settled()


async def _resend(agent: SloAgent) -> None:
    await agent.act_on_decided(await agent._decide_resolve_resends())
    await _settled()


async def _restarted(agent: SloAgent) -> SloAgent:
    """A new agent, as after a restart: only what's in Postgres is shared, loaded as its cycle loads it."""
    fresh = SloAgent()
    fresh.status, fresh.config = agent.status, agent.config
    await fresh.memory.ensure_loaded()
    return fresh


async def test_a_burn_alert_opens_one_alert_and_the_clear_that_ends_the_outage_closes_it(agent, pager, receivers: Receivers):  # noqa: F811
    slack = await add_channel("slack")

    await _fire(agent, _budget("s1"))

    [trigger] = pager.of("trigger")
    assert trigger.dedup_key == sent_dedup_key(outage_key(get_tenant_id(), "checkout"))  # the hash alone
    assert (trigger.severity, trigger.source, trigger.group, trigger.component) == ("critical", "checkout", "checkout", "POST /pay")
    assert figures_of(trigger.summary) == (
        "POST /pay on checkout is burning its availability budget (99.9%): "
        "Burning at 20× over the last hour, with 50.0% of its budget left. Severity: critical."
    )
    assert (trigger.link, trigger.details["slo"]) == ("/slos/s1", "name-s1")
    assert receivers.copies() == {slack: 1}  # the others still get the words

    await _clear(agent, ("s1", "critical"))

    [resolve] = pager.of("resolve")
    assert resolve.dedup_key == trigger.dedup_key and pager.open == {}
    assert figures_of(resolve.summary).startswith(
        "POST /pay on checkout has stopped burning its availability budget (99.9%): Its critical burn-rate alert cleared"
    )
    assert receivers.copies() == {slack: 2} and len(pager.events) == 2


async def test_a_burn_that_comes_back_after_its_outage_ended_opens_a_new_alert(agent, pager):
    await _fire(agent, _budget("s1"))
    await _clear(agent, ("s1", "critical"))
    await _fire(agent, _budget("s1"))

    assert [event.action for event in pager.events] == ["trigger", "resolve", "trigger"] and pager.opened == 2


async def test_two_slos_on_one_service_are_one_alert_from_the_worst(agent, pager):
    await _fire(agent, _budget("lat", "high", slo_type="latency"), _budget("avail", "critical"))

    [trigger] = pager.of("trigger")
    assert (trigger.severity, trigger.details["slo"]) == ("critical", "name-avail")

    await _clear(agent, ("avail", "critical"))
    assert pager.of("resolve") == [] and len(pager.open) == 1  # latency still burns

    await _clear(agent, ("lat", "high"))
    assert len(pager.of("resolve")) == 1 and pager.open == {} and pager.opened == 1


async def test_two_slos_that_clear_together_send_one_resolve(agent, pager):
    await _fire(agent, _budget("lat", "high", slo_type="latency"), _budget("avail", "critical"))

    await _clear(agent, ("avail", "critical"), ("lat", "high"))

    assert len(pager.of("resolve")) == 1 and pager.open == {}


async def test_two_services_are_two_alerts(agent, pager):
    await _fire(agent, _budget("s1"), _budget("s2", service="cart"))

    assert len(pager.open) == 2
    await _clear(agent, ("s1", "critical"))
    assert list(pager.open) == [sent_dedup_key(outage_key(get_tenant_id(), "cart"))]


async def test_high_turning_critical_updates_the_alert_and_an_intermediate_clear_sends_nothing(agent, pager):
    await _fire(agent, _budget("s1", "high"))
    await _fire(agent, _budget("s1", "critical"))

    assert [event.severity for event in pager.of("trigger")] == ["high", "critical"] and pager.opened == 1

    await _clear(agent, ("s1", "critical"))  # its high alert is still open
    assert pager.of("resolve") == [] and len(pager.open) == 1

    await _clear(agent, ("s1", "high"))
    assert len(pager.of("resolve")) == 1 and pager.open == {}


async def test_a_medium_alert_opens_nothing(agent, pager):
    await _fire(agent, _budget("s1", "medium"))

    assert pager.events == []


async def test_a_medium_alert_that_clears_last_closes_what_critical_opened(agent, pager, receivers: Receivers):  # noqa: F811
    """The channel's alert is the outage's, so the clear that ends the outage closes it. A medium one's resolve still
    goes to no channel that takes messages."""
    await add_channel("slack")
    await _fire(agent, _budget("s1", "critical"))
    await _fire(agent, _budget("s2", "medium"))
    await _clear(agent, ("s1", "critical"))
    assert pager.of("resolve") == [] and len(pager.open) == 1
    told = receivers.copies()

    await _clear(agent, ("s2", "medium"))

    assert len(pager.of("resolve")) == 1 and pager.open == {}
    assert receivers.copies() == told


async def test_a_resolve_that_missed_goes_after_a_restart(agent, pager):
    await _fire(agent, _budget("s1"))
    pager.down = True
    await _clear(agent, ("s1", "critical"))
    assert pager.tries == 4 and len(pager.open) == 1  # the trigger, then the resolve's three tries

    pager.down = False
    fresh = await _restarted(agent)
    await _resend(fresh)
    await _resend(fresh)

    assert len(pager.of("resolve")) == 1 and pager.open == {}


async def _stopped_after(step: str, agent: SloAgent, monkeypatch) -> SloAgent:
    """The server stops right after this step of a clear's; what comes back up has only what was saved."""
    ran = getattr(slo_handlers, step)

    async def then_stop(*args, **kwargs):
        await ran(*args, **kwargs)
        raise asyncio.CancelledError

    with monkeypatch.context() as stopping:
        stopping.setattr(slo_handlers, step, then_stop)
        with pytest.raises(asyncio.CancelledError):
            await _clear(agent, ("s1", "critical"))
    monkeypatch.setattr(alert_delivery, "_FIRST_SEND_WAIT", timedelta(0))
    return await _restarted(agent)


async def test_a_server_that_stops_once_a_clear_forgot_its_alert_still_sends_the_resolve(agent, pager, monkeypatch):
    """No later cycle decides that clear again."""
    await _fire(agent, _budget("s1"))
    fresh = await _stopped_after("_forget_open_burns", agent, monkeypatch)
    assert not fresh.memory.get(OPEN_BURN_ALERTS) and len(pager.open) == 1

    await _resend(fresh)

    assert len(pager.of("resolve")) == 1 and pager.open == {}


@pytest.mark.parametrize("step", ["_give_back_alert_stamps", "_mark_clears_ran", "_forget_open_burns"])
async def test_a_burn_that_comes_back_after_a_stop_during_its_clear_is_alerted_on(agent, pager, monkeypatch, step):
    await _fire(agent, _budget("s1"))
    fresh = await _stopped_after(step, agent, monkeypatch)

    await _fire(fresh, _budget("s1"))
    await _resend(fresh)

    assert len(pager.of("trigger")) == 2 and len(pager.open) == 1


async def test_a_stop_during_a_clear_leaves_the_slos_other_open_alert_its_stamp(agent, pager, monkeypatch):
    await _fire(agent, _budget("s1", "high"))
    await _fire(agent, _budget("s1", "critical"))

    fresh = await _stopped_after("_give_back_alert_stamps", agent, monkeypatch)

    assert fresh.memory.get("alert_fired_s1_high") and not fresh.memory.get("alert_fired_s1_critical")


async def test_a_resolve_that_missed_is_dropped_once_another_slo_opens_a_new_outage(agent, pager):
    """Sent late, it would close the new outage's alert, which has the same key."""
    await _fire(agent, _budget("s1"))
    pager.down = True
    await _clear(agent, ("s1", "critical"))
    pager.down = False

    await _fire(agent, _budget("s2"))
    await _resend(agent)
    assert pager.of("resolve") == [] and len(pager.open) == 1

    await _clear(agent, ("s2", "critical"))
    assert len(pager.of("resolve")) == 1 and pager.open == {}


async def test_a_resolve_that_missed_is_not_sent_there_while_which_channels_page_cant_be_read(agent, pager, monkeypatch):
    """The send reads the channels again and could find the pager among them: a late resolve would then be judged as
    a message's, by its own SLO, and close the new outage's alert."""
    await _fire(agent, _budget("s1"))
    pager.down = True
    await _clear(agent, ("s1", "critical"))
    pager.down = False
    await _fire(agent, _budget("s2"))

    async def unreadable() -> set[str]:
        raise ConnectionError("down")

    monkeypatch.setattr(notification_service, "pages_on", unreadable)
    await _resend(agent)
    assert pager.of("resolve") == [] and len(pager.open) == 1


async def test_a_trigger_that_missed_goes_once_after_a_restart(agent, pager):
    pager.down = True
    await _fire(agent, _budget("s1"))
    pager.down = False

    fresh = await _restarted(agent)
    await _fire(fresh, _budget("s1"))
    await _fire(fresh, _budget("s1"))

    assert len(pager.of("trigger")) == 1


async def test_a_request_for_approval_never_goes_there_and_is_not_owed(pager, receivers: Receivers):  # noqa: F811
    slack = await add_channel("slack")

    request = await approval_workflow.create_request(
        agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="enforce_freeze",
        description="Freeze deploys to checkout", reasoning="The budget is spent", risk_level="critical",
        params={"service": "checkout"},
    )
    await _settled()
    await approval_delivery.send_owed()  # the sweep: anyone still owed it
    await _settled()

    assert pager.tries == 0 and receivers.copies() == {slack: 1}
    [waiting] = [one for one in await waiting_handovers() if one.request.id == request.id]
    assert slack in waiting.handed and pager.channel_id not in waiting.handed


class _Notice:
    """An agent's own notice, owed to everyone, with or without page events."""

    def __init__(self, page: tuple[AlertEvent, ...] = ()) -> None:
        self.page = page
        self.took: list[str] = []

    def owed(self, to: str) -> Alert | None:
        return Alert(subject="slo-agent has stopped", body="paused", severity="critical", link="/agents/slo-agent", page=self.page)

    async def still_wanted(self, to: str) -> bool:
        return True

    async def taken(self, to: str) -> bool:
        self.took.append(to)
        return True

    async def not_sent(self, to: str) -> None:
        return None


@pytest.mark.parametrize("event_type", ["agent_error", "approval"])
async def test_no_other_event_type_goes_there_even_with_page_events(pager, receivers: Receivers, event_type):  # noqa: F811
    slack = await add_channel("slack")
    notice = _Notice((AlertEvent(action="trigger", dedup_key="k", severity="critical", summary="s", source="checkout"),))

    await notification_service.send_alert(notice, recipient="ops-team", event_type=event_type, every_channel=True)
    await _settled()

    assert pager.tries == 0 and pager.channel_id not in notice.took and receivers.copies() == {slack: 1}


async def test_an_slo_notice_without_page_events_does_not_go_there(pager):
    notice = _Notice()

    await notification_service.send_alert(notice, recipient="ops-team", event_type="slo_alert", every_channel=True)
    await _settled()

    assert pager.tries == 0 and pager.channel_id not in notice.took


async def test_a_budget_warning_is_not_owed_to_a_channel_that_never_gets_one(pager, receivers: Receivers, monkeypatch):  # noqa: F811
    """It carries no page events, so it's never handed to one: were that channel owed it, it would be sent again every
    cycle. A message channel that was down when it went out is owed it, until it has it."""
    monkeypatch.setattr(warning_delivery, "_LONGEST_WAIT", timedelta(0))
    slack, webhook = await add_channel("slack"), await add_channel("webhook")
    receivers.down.add(webhook)
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    warning = warning_delivery.KeptWarning(
        "checkout", "orange", datetime.now(timezone.utc), Alert("t", "b", "high", "/agents/error-budget-agent"),
    )

    async def send(*, first: bool) -> None:
        delivery = warning_delivery.WarningDelivery(agent.memory, warning, await warning_delivery.channels_now())
        if first:
            await delivery.keep()
        await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert")
        await _settled()

    await send(first=True)
    assert receivers.copies() == {slack: 1} and pager.tries == 0
    zones = {"checkout": {"zone": "orange"}}
    assert [action.params["service"] for action in await agent._warnings_to_send_again(zones, [])] == ["checkout"]

    receivers.down.clear()
    await send(first=False)  # as the agent's resend does
    assert receivers.copies() == {slack: 1, webhook: 1} and pager.tries == 0
    assert await agent._warnings_to_send_again(zones, []) == []


def test_the_key_that_leaves_is_a_hash_with_nothing_of_the_tenant():
    key = outage_key("tenant-42", "checkout")

    sent = sent_dedup_key(key)
    assert len(sent) == 64 and set(sent) <= set("0123456789abcdef")
    assert sent == sent_dedup_key(key) != sent_dedup_key(outage_key("tenant-43", "checkout"))


def test_a_summary_is_the_title_then_the_body_within_the_limit():
    assert page_summary("Checkout is burning", "At 15×.") == "Checkout is burning: At 15×."
    long = page_summary("Checkout is burning", "x" * 2000)
    assert len(long) == SUMMARY_LIMIT and long.endswith("…")


# The modules that say something opened or ended: the SLO agent's burn alert and its clear, and PagerDuty's own Test.
_BUILDS_EVENTS = {"agents/slo/handlers.py", "platform/dispatchers/pagerduty.py"}
# And the one that only ends them: a channel's alerts are resolved as its account changes or it's removed.
_ONLY_RESOLVES = "platform/notifications.py"
# A second way to send an alert, past ``send_alert`` and who it goes to: none may come back.
_ANOTHER_WAY = frozenset({"burn_delivery", "SEVERITY_ROUTES", "send_routed"})


def test_only_the_burn_alert_path_builds_page_events():
    """Whatever else could wake whoever is on call would have to build one, and this fails when it does."""
    root = Path(agenttel_server.__file__).parent
    built = [
        (path.relative_to(root).as_posix(), node)
        for path in root.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and "AlertEvent" in (getattr(node.func, "id", ""), getattr(node.func, "attr", ""))
    ]
    assert {module for module, _ in built} == {*_BUILDS_EVENTS, _ONLY_RESOLVES}
    for module, call in built:
        if module == _ONLY_RESOLVES:
            [action] = [keyword.value for keyword in call.keywords if keyword.arg == "action"]
            assert isinstance(action, ast.Constant) and action.value == "resolve"


def _names(node: ast.AST) -> set[str]:
    """The names a node defines, imports, assigns or reads."""
    if isinstance(node, ast.alias):
        return {*node.name.split("."), node.asname or ""}
    if isinstance(node, ast.ImportFrom):
        return set((node.module or "").split("."))
    return {str(getattr(node, field)) for field in ("name", "id", "attr") if isinstance(getattr(node, field, None), str)}


def test_alerts_have_one_way_out():
    """``send_alert`` alone decides who an alert goes to: nothing defines, imports or uses another way."""
    root = Path(agenttel_server.__file__).parent
    found = {
        (path.relative_to(root).as_posix(), name)
        for path in root.rglob("*.py")
        for name in _ANOTHER_WAY & {path.stem, *(n for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))) for n in _names(node))}
    }
    assert found == set()



# The one method that hands a dispatcher an event, with the key hashed (``sent_dedup_key``). The dispatchers' own
# code, the Test among it, is under ``platform/dispatchers/``.
_HANDS_OVER_EVENTS = ("platform/notifications.py", "_send_event")
_SENDS_EVENTS = frozenset({"deliver_event", "deliver_event_with_retry"})


def _event_sends(tree: ast.AST, function: str = "") -> set[str]:
    """The functions in ``tree`` (by name; "" outside any) that call or take ``deliver_event`` or
    ``deliver_event_with_retry``."""
    found: set[str] = set()
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found |= _event_sends(node, node.name)
            continue
        # A call, or the method taken to call later (``partial(dispatcher.deliver_event_with_retry, ...)``).
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
        if name in _SENDS_EVENTS:
            found.add(function)
        found |= _event_sends(node, function)
    return found


def test_only_the_notification_service_hands_a_dispatcher_an_event():
    """Every way an event reaches a dispatcher (a page, its resends, the resolves as a key changes or a channel goes)
    passes the one step that hashes its key: a call from anywhere else could send the tenant's own key."""
    root = Path(agenttel_server.__file__).parent
    calls = {
        (module, function)
        for path in root.rglob("*.py")
        if not (module := path.relative_to(root).as_posix()).startswith("platform/dispatchers/")
        for function in _event_sends(ast.parse(path.read_text(encoding="utf-8")))
    }
    assert calls == {_HANDS_OVER_EVENTS}
