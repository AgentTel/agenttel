"""Background LLM calls are bounded: the Error Budget agent asks only when its decision changed.

    every cycle (30 s) ─▶ may it ask? (key, switch, record-only, token budget) ── no ─▶ the rules' answer
                       └▶ no answer kept for what the budgets decide (the services shown, each one's zone,
                          freeze and lift) under the freezes on now, or it is an hour old, or a budget
                          moved by a point since it?                                           ─▶ ask
                       └▶ otherwise ─▶ that answer, opening with the budget as it is now
                                     └▶ none kept (it failed, or couldn't be read)            ─▶ the rules' answer

    get_provider_for_scope("background") ─▶ record-only agent's cycle  ─▶ refused, the rules answer
                                          └▶ agent past its token budget ─▶ refused, logged once

The budgets are saved again every cycle with figures that move a little, as the SLO agent saves them,
and the agent's clock moves 30 s a cycle. The model is a fake behind the provider agents get.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.error_budget import agent as agent_module
from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.error_budget.handlers import reasoning_opening
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import RECORDED_ONLY_STATUS, AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import dry_run, get_tenant_id, set_tenant_id
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse, get_provider_for_scope
from agenttel_server.platform.llm.killswitch import LLMDisabledError
from agenttel_server.platform.llm.resilience import ResilientLLMProvider

SERVICE = "checkout"
CYCLE = timedelta(seconds=30)
AN_HOUR_OF_CYCLES = 120
MODEL_SAID = "The model said so."
AGENT_ID = "error-budget-agent"


class FakeModel(LLMProvider):
    """Answers as the budgets decided, in words of its own (MODEL_SAID), and counts its calls. ``unreadable``:
    a reply that isn't JSON; ``flags`` False: one that says nothing of a freeze or a lift."""

    def __init__(self) -> None:
        self.calls = 0
        self.unreadable = False
        self.flags = True

    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False):
        raise AssertionError("the Error Budget agent asks through analyze()")

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.calls += 1
        if self.unreadable:
            return LLMResponse(content="Sorry, no JSON today.", model="fake", usage={"input_tokens": 1, "output_tokens": 1})
        assessments = [
            {
                "service": service,
                **({"needs_freeze": decided["needs_freeze"], "can_lift_freeze": decided["can_lift_freeze"]} if self.flags else {}),
                "deployment_recommendation": MODEL_SAID,
                "reasoning": f"{decided['opening']} {MODEL_SAID}",
            }
            for service, decided in data["budget_decisions"].items()
        ]
        return LLMResponse(
            content=json.dumps({
                "service_assessments": assessments, "reallocation_recommendations": [],
                "overall_summary": f"{len(assessments)} service(s) need attention. {MODEL_SAID}",
            }),
            model="fake", usage={"input_tokens": 1, "output_tokens": 1},
        )


class Clock:
    """The agent's clock, which the cycles move."""

    def __init__(self) -> None:
        self.at = datetime.now(timezone.utc)


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    """The fake as the configured provider, behind the resilient wrapper agents get, with no tokens counted yet."""
    fake = FakeModel()
    monkeypatch.setattr(settings, "llm_api_key", "fake-not-a-key")
    monkeypatch.setattr(llm_base, "_provider", ResilientLLMProvider(fake))
    monkeypatch.setattr(usage_tracker, "_agent_metrics", {})
    monkeypatch.setattr(usage_tracker, "_budget_spent_logged", set(), raising=False)
    return fake


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()

    class AgentClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at

    monkeypatch.setattr(agent_module, "datetime", AgentClock)
    return clock


def _agent(policy: str = "require-approval") -> ErrorBudgetAgent:
    agent = ErrorBudgetAgent()
    agent.status, agent.config = AgentStatus.RUNNING, AgentConfig(policy=policy)
    return agent


async def _slo() -> SloDefinition:
    slo = SloDefinition(id=str(uuid.uuid4()), name=f"{SERVICE} availability", service_name=SERVICE, slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    return slo


async def _cycles(agent: ErrorBudgetAgent, clock: Clock, slo: SloDefinition, budgets: list[float]) -> list[AgentAction]:
    """One cycle for each budget left: the budget saved as measured now, then the agent's run, 30 s apart."""
    done: list[AgentAction] = []
    for left in budgets:
        await storage.save_slo_budget(SloBudget(
            slo_id=slo.id, budget_remaining=left, burn_rate=0.5, bad=(1 - left) * 100, total=100_000.0,
            allowed_bad=100.0, computed_at=clock.at,
        ))
        done += await agent.run_cycle()
        clock.at += CYCLE
    return done


def _spend_the_days_budget() -> None:
    """The agent's calls used its token budget for the day, and so for the hour."""
    usage_tracker.record_llm_call(AGENT_ID, settings.llm_budget_per_agent_daily, 0)


def _steady(left: float, cycles: int) -> list[float]:
    """A budget that holds, with the small moves a re-measure gives it: under a tenth of a point."""
    return [left + 0.0003 * (i % 3) for i in range(cycles)]


def _reasoned(agent: ErrorBudgetAgent) -> list[str]:
    """What each of the agent's cycles reasoned from here on, as decide() gets it, as text."""
    reasoned: list[str] = []
    reason = agent.reason

    async def reasoning(observations):
        analysis = await reason(observations)
        reasoned.append(json.dumps(analysis, default=str))
        return analysis

    agent.reason = reasoning
    return reasoned


@pytest.fixture
def tracker_clock(monkeypatch) -> Clock:
    """The usage tracker's clock, which counts tokens by the hour and the day."""
    clock = Clock()
    clock.at = datetime(2026, 3, 2, 1, 30, tzinfo=timezone.utc)

    class TrackerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.at

    monkeypatch.setattr(usage_tracker, "datetime", TrackerClock)
    return clock


async def test_a_steady_yellow_service_asks_once_an_hour(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()

    await _cycles(agent, clock, slo, _steady(0.40, AN_HOUR_OF_CYCLES))
    assert model.calls == 1

    await _cycles(agent, clock, slo, [0.40])  # an hour after it was asked
    assert model.calls == 2


async def test_a_zone_change_asks_at_once(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    await _cycles(agent, clock, slo, _steady(0.255, 5))  # yellow
    assert model.calls == 1

    await _cycles(agent, clock, slo, [0.249])  # orange, by less than a point
    assert model.calls == 2

    await _cycles(agent, clock, slo, _steady(0.249, 10))
    assert model.calls == 2


async def test_a_budget_move_under_a_point_asks_nothing(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()

    await _cycles(agent, clock, slo, [0.40, 0.405, 0.4099, 0.3901, 0.40])
    assert model.calls == 1

    await _cycles(agent, clock, slo, [0.39])  # a point from where it was asked
    assert model.calls == 2

    await _cycles(agent, clock, slo, [0.385, 0.3801, 0.3999])
    assert model.calls == 2


async def test_a_change_in_one_service_asks_about_those_shown(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    other = SloDefinition(id=str(uuid.uuid4()), name="search availability", service_name="search", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(other)

    async def both(checkout: float, search: float) -> None:
        await storage.save_slo_budget(SloBudget(
            slo_id=other.id, budget_remaining=search, burn_rate=0.5, bad=(1 - search) * 100, total=100_000.0,
            allowed_bad=100.0, computed_at=clock.at,
        ))
        await _cycles(agent, clock, slo, [checkout])

    for checkout, search in zip(_steady(0.40, 3), _steady(0.30, 3)):
        await both(checkout, search)  # both yellow
    assert model.calls == 1

    await both(0.4003, 0.20)  # search orange
    assert model.calls == 2

    await both(0.4006, 0.2003)
    assert model.calls == 2


async def test_a_freeze_and_a_lift_each_ask_once(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    await _cycles(agent, clock, slo, _steady(0.20, 5))  # orange: no freeze needed, none to lift
    assert model.calls == 1

    await storage.start_deploy_freeze(SERVICE, reason="r", started_by="u-ops")
    await _cycles(agent, clock, slo, _steady(0.20, 5))
    assert model.calls == 2

    await storage.lift_deploy_freeze(SERVICE, lifted_by="u-ops")
    await _cycles(agent, clock, slo, _steady(0.20, 5))
    assert model.calls == 3


async def test_a_lift_the_agent_can_make_asks_at_once(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    await storage.start_deploy_freeze(SERVICE, reason="Enforce deployment freeze", started_by=AGENT_ID)
    await _cycles(agent, clock, slo, _steady(0.145, 5))  # under the line a freeze lifts over
    assert model.calls == 1

    await _cycles(agent, clock, slo, [0.151])  # over it, by less than a point
    assert model.calls == 2


async def test_a_record_only_agent_asks_nothing(model, clock, memory_telemetry_store):
    agent, slo = _agent("record-only"), await _slo()

    await _cycles(agent, clock, slo, _steady(0.40, 3) + _steady(0.05, 5) + _steady(0.30, 3))

    assert model.calls == 0
    # It still decides, on its rules: the freeze it would have asked for is recorded.
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("enforce_deployment_freeze",)), limit=5)).entries
    assert [row.status for row in rows] == [RECORDED_ONLY_STATUS]
    # Its cycle over, what runs next is asked about as its own agent's policy says.
    assert get_provider_for_scope("background") is llm_base._provider


async def test_a_record_only_agents_reactive_cycle_asks_nothing(model, clock, memory_telemetry_store):
    agent, slo = _agent("record-only"), await _slo()
    await _cycles(agent, clock, slo, [0.40])

    await agent.run_reactive_cycle()

    assert model.calls == 0


@pytest.mark.parametrize("spent", [True, False])
async def test_a_spent_token_budget_asks_nothing_and_the_rules_answer(spent, model, clock, memory_telemetry_store):
    if spent:
        _spend_the_days_budget()
    agent, slo = _agent(), await _slo()

    done = await _cycles(agent, clock, slo, _steady(0.05, 3))

    assert model.calls == (0 if spent else 1)
    reports = [a for a in done if a.action_type == "generate_budget_report"]
    assert reports, "a new SLO's budget is reported at once"
    assert (MODEL_SAID in str(reports[0].params["summary"])) is not spent
    requests = [a for a in await storage.list_approvals() if a.action_type == "enforce_deployment_freeze"]
    assert len(requests) == 1
    # The request comes on the second red cycle, which doesn't ask: the first one's answer, where there was one.
    assert (MODEL_SAID in requests[0].reasoning) is not spent


async def test_a_cycle_that_doesnt_ask_keeps_the_last_answer_with_the_budget_now(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()

    await _cycles(agent, clock, slo, [0.05, 0.053])  # the request comes on the second, which doesn't ask

    assert model.calls == 1
    [request] = [a for a in await storage.list_approvals() if a.action_type == "enforce_deployment_freeze"]
    now = reasoning_opening(SERVICE, 0.053, "red", frozen=False, lifts=False)
    assert request.reasoning == f"{now} {MODEL_SAID}"


async def test_with_no_answer_kept_the_rules_answer(model, clock, memory_telemetry_store):
    """An answer is about the decisions it was asked about: a reply that can't be read leaves none, and the
    one before it, about other decisions, isn't kept."""
    agent, slo = _agent(), await _slo()
    model.flags = False  # words that would stand for any decision
    await _cycles(agent, clock, slo, [0.40])
    model.unreadable = True

    await _cycles(agent, clock, slo, [0.05, 0.053])  # red: asked once, no answer it can read

    assert model.calls == 2
    [request] = [a for a in await storage.list_approvals() if a.action_type == "enforce_deployment_freeze"]
    assert MODEL_SAID not in request.reasoning


async def test_a_service_going_green_asks_about_the_rest(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    other = SloDefinition(id=str(uuid.uuid4()), name="search availability", service_name="search", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(other)

    async def both(checkout: float, search: float) -> None:
        await storage.save_slo_budget(SloBudget(
            slo_id=other.id, budget_remaining=search, burn_rate=0.5, bad=(1 - search) * 100, total=100_000.0,
            allowed_bad=100.0, computed_at=clock.at,
        ))
        await _cycles(agent, clock, slo, [checkout])

    await both(0.40, 0.30)
    await both(0.4003, 0.3003)
    assert model.calls == 1

    await both(0.4006, 0.90)  # search green: shown no more
    assert model.calls == 2

    await both(0.4003, 0.9003)
    assert model.calls == 2


async def test_a_spent_budget_is_logged_once(model, clock, memory_telemetry_store, caplog):
    usage_tracker.record_llm_call(AGENT_ID, settings.llm_budget_per_agent_hourly, 0)
    agent, slo = _agent(), await _slo()

    with caplog.at_level(logging.WARNING, logger=usage_tracker.logger.name):
        await _cycles(agent, clock, slo, [0.40, 0.20, 0.05, 0.40])  # each would ask

    assert model.calls == 0
    assert len([r for r in caplog.records if "exceeded hourly token budget" in r.getMessage()]) == 1


async def test_a_reactive_cycle_is_the_agents_own(model, clock, memory_telemetry_store):
    """An event can start one from inside another agent's cycle: the budget it counts against is its own."""
    _spend_the_days_budget()
    agent, slo = _agent(), await _slo()
    await _cycles(agent, clock, slo, [0.40])
    usage_tracker.set_current_agent("slo-agent")

    await agent.run_reactive_cycle()

    assert model.calls == 0
    assert usage_tracker.get_current_agent() == "slo-agent"


async def test_a_dry_run_leaves_the_next_runs_ask(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.40, burn_rate=0.5, bad=60.0, total=100_000.0, allowed_bad=100.0, computed_at=clock.at,
    ))
    with dry_run():
        await agent.reason(await agent.observe())
    assert model.calls == 1

    await _cycles(agent, clock, slo, [0.40])
    assert model.calls == 2


async def test_a_call_that_fails_isnt_made_again_until_something_changes(clock, memory_telemetry_store, monkeypatch):
    asked: list[str] = []

    class Failing:
        async def analyze(self, **_kwargs):
            asked.append("asked")
            raise RuntimeError("the provider is down")

    monkeypatch.setattr(agent_module, "get_provider_for_scope", lambda _scope: Failing())
    agent, slo = _agent(), await _slo()

    await _cycles(agent, clock, slo, _steady(0.40, 10))
    assert len(asked) == 1

    await _cycles(agent, clock, slo, [0.20])
    assert len(asked) == 2


async def test_with_no_key_the_first_cycle_with_one_asks(model, clock, memory_telemetry_store, monkeypatch):
    agent, slo = _agent(), await _slo()
    monkeypatch.setattr(settings, "llm_api_key", "")
    await _cycles(agent, clock, slo, _steady(0.40, 3))
    assert model.calls == 0

    monkeypatch.setattr(settings, "llm_api_key", "fake-not-a-key")
    await _cycles(agent, clock, slo, [0.40])
    assert model.calls == 1


# --- The background scope itself -------------------------------------------------------------------


def test_the_background_scope_refuses_a_record_only_cycle(model):
    from agenttel_server.platform.llm.base import reset_agent_records_only, set_agent_records_only

    token = set_agent_records_only(True)
    try:
        with pytest.raises(LLMDisabledError):
            get_provider_for_scope("background")
        assert get_provider_for_scope("interactive") is llm_base._provider  # a person's question isn't the agent's
    finally:
        reset_agent_records_only(token)
    assert get_provider_for_scope("background") is llm_base._provider


def test_the_background_scope_refuses_an_agent_past_its_budget(model):
    from agenttel_server.platform.llm.base import LLMBudgetSpentError

    usage_tracker.set_current_agent(AGENT_ID)
    try:
        assert get_provider_for_scope("background") is llm_base._provider
        usage_tracker.record_llm_call(AGENT_ID, settings.llm_budget_per_agent_hourly, 0)
        with pytest.raises(LLMBudgetSpentError):
            get_provider_for_scope("background")
        assert get_provider_for_scope("interactive") is llm_base._provider
    finally:
        usage_tracker.set_current_agent("unknown")
    # A call that is no agent's, a dry run a person starts, has no agent's budget, whatever calls no
    # agent made (a person's questions) used.
    usage_tracker.record_llm_call("unknown", settings.llm_budget_per_agent_daily, 0)
    assert get_provider_for_scope("background") is llm_base._provider


def test_a_budget_of_zero_is_no_limit(model, monkeypatch):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 0)
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    usage_tracker.record_llm_call(AGENT_ID, 10_000_000, 0)
    usage_tracker.set_current_agent(AGENT_ID)
    try:
        assert get_provider_for_scope("background") is llm_base._provider
    finally:
        usage_tracker.set_current_agent("unknown")


def test_the_days_budget_refuses_on_its_own(model, tracker_clock):
    """A day's tokens, spent over hours that each stayed within the hour's budget."""
    usage_tracker.set_current_agent(AGENT_ID)
    try:
        for _ in range(settings.llm_budget_per_agent_daily // settings.llm_budget_per_agent_hourly):
            assert get_provider_for_scope("background") is llm_base._provider
            usage_tracker.record_llm_call(AGENT_ID, settings.llm_budget_per_agent_hourly, 0)
            tracker_clock.at += timedelta(hours=1)

        from agenttel_server.platform.llm.base import LLMBudgetSpentError

        with pytest.raises(LLMBudgetSpentError):  # a new hour, with none of its tokens used
            get_provider_for_scope("background")
    finally:
        usage_tracker.set_current_agent("unknown")


def test_a_spent_budget_is_logged_again_the_next_hour(model, tracker_clock, caplog):
    from agenttel_server.platform.llm.base import LLMBudgetSpentError

    usage_tracker.set_current_agent(AGENT_ID)
    try:
        with caplog.at_level(logging.WARNING, logger=usage_tracker.logger.name):
            for _ in range(2):
                usage_tracker.record_llm_call(AGENT_ID, settings.llm_budget_per_agent_hourly, 0)
                for _ in range(3):
                    with pytest.raises(LLMBudgetSpentError):
                        get_provider_for_scope("background")
                tracker_clock.at += timedelta(hours=1)
    finally:
        usage_tracker.set_current_agent("unknown")

    assert len([r for r in caplog.records if "exceeded hourly token budget" in r.getMessage()]) == 2


async def test_a_record_only_reactive_cycle_leaves_its_caller_free_to_ask(model, clock, memory_telemetry_store):
    """An event runs a record-only agent's reactive cycle inside another agent's cycle: once it's over, that
    agent's own calls aren't refused."""
    agent, slo = _agent("record-only"), await _slo()
    await _cycles(agent, clock, slo, [0.40])
    usage_tracker.set_current_agent("slo-agent")
    try:
        await agent.run_reactive_cycle()

        assert get_provider_for_scope("background") is llm_base._provider
    finally:
        usage_tracker.set_current_agent("unknown")


async def test_each_tenant_is_asked_about_its_own_services(model, clock, memory_telemetry_store):
    """Two tenants with the same service at the same budget: each is asked once, about its own."""
    agent = _agent()
    await _cycles(agent, clock, await _slo(), _steady(0.40, 3))
    assert model.calls == 1

    tenant = get_tenant_id()
    set_tenant_id(f"test_{uuid.uuid4().hex[:8]}")
    try:
        await _cycles(agent, clock, await _slo(), _steady(0.40, 3))
    finally:
        set_tenant_id(tenant)

    assert model.calls == 2


async def test_a_budget_recovering_a_point_asks(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()

    await _cycles(agent, clock, slo, [0.40, 0.405, 0.41])

    assert model.calls == 2


async def test_an_all_green_cycle_keeps_no_answer(model, clock, memory_telemetry_store):
    agent, slo = _agent(), await _slo()
    reasoned = _reasoned(agent)

    await _cycles(agent, clock, slo, [0.40, 0.90])

    assert model.calls == 1
    assert MODEL_SAID in reasoned[0]
    assert MODEL_SAID not in reasoned[1]


@pytest.mark.parametrize("stop", ["switched off", "record-only", "token budget spent"])
async def test_what_stops_a_call_stops_the_last_answer(stop, model, clock, memory_telemetry_store, monkeypatch):
    """The cycle after an ask, with the same decisions, gives the rules' answer once the agent may not ask:
    as it would with no answer kept."""
    agent, slo = _agent(), await _slo()
    reasoned = _reasoned(agent)
    await _cycles(agent, clock, slo, [0.40])
    assert MODEL_SAID in reasoned[-1]

    if stop == "switched off":
        monkeypatch.setattr(settings, "llm_background_agents_enabled", False)
    elif stop == "record-only":
        agent.config = AgentConfig(policy="record-only")
    else:
        _spend_the_days_budget()
    await _cycles(agent, clock, slo, [0.4003])

    assert model.calls == 1
    assert MODEL_SAID not in reasoned[-1]


async def test_a_budget_on_a_zone_line_asks_once_an_hour_for_each_zone(model, clock, memory_telemetry_store):
    """Measured again each cycle, a budget on the line between yellow and orange lands on either side in turn:
    each zone's answer is kept, and each cycle's opens with the zone and budget it has."""
    agent, slo = _agent(), await _slo()
    reasoned = _reasoned(agent)
    on_the_line = [0.2502 if i % 2 else 0.2498 for i in range(AN_HOUR_OF_CYCLES)]

    await _cycles(agent, clock, slo, on_the_line)

    assert model.calls == 2
    for left, text in zip(on_the_line[-2:], reasoned[-2:]):
        zone = "yellow" if left > 0.25 else "orange"
        assert json.dumps(f"{reasoning_opening(SERVICE, left, zone, frozen=False, lifts=False)} {MODEL_SAID}") in text

    await _cycles(agent, clock, slo, [0.2498])  # an hour after orange was asked about
    assert model.calls == 3


async def test_a_service_on_the_green_line_asks_once_an_hour_for_each_set(model, clock, memory_telemetry_store):
    """Beside a yellow service, one on the green line is shown the LLM in one cycle and not in the next."""
    agent, slo = _agent(), await _slo()
    other = SloDefinition(id=str(uuid.uuid4()), name="search availability", service_name="search", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(other)

    for i in range(AN_HOUR_OF_CYCLES):
        await storage.save_slo_budget(SloBudget(
            slo_id=other.id, budget_remaining=0.5002 if i % 2 else 0.4998, burn_rate=0.5, bad=50.0, total=100_000.0,
            allowed_bad=100.0, computed_at=clock.at,
        ))
        await _cycles(agent, clock, slo, [0.40])

    assert model.calls == 2


async def test_a_freeze_starting_anywhere_drops_every_answer_kept(model, clock, memory_telemetry_store):
    """A freeze is in what the LLM is told, even on a green service it isn't asked about: every answer kept
    from before it is asked for again."""
    agent, slo = _agent(), await _slo()
    other = SloDefinition(id=str(uuid.uuid4()), name="search availability", service_name="search", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(other)
    await storage.save_slo_budget(SloBudget(
        slo_id=other.id, budget_remaining=0.90, burn_rate=0.5, bad=10.0, total=100_000.0, allowed_bad=100.0, computed_at=clock.at,
    ))
    await _cycles(agent, clock, slo, [0.2502, 0.2498])  # yellow, then orange: an answer kept for each
    assert model.calls == 2

    await storage.start_deploy_freeze("search", reason="r", started_by="u-ops")
    await _cycles(agent, clock, slo, [0.2502, 0.2498])

    assert model.calls == 4


async def test_a_pause_after_failed_calls_isnt_an_ask(model, clock, memory_telemetry_store):
    """While calls are paused nothing reaches the model, so nothing is kept: the first cycle after the pause asks."""
    from agenttel_server.platform.llm.killswitch import get_killswitch

    agent, slo = _agent(), await _slo()
    get_killswitch().trip("other", "the provider is down")
    await _cycles(agent, clock, slo, _steady(0.40, 3))
    assert model.calls == 0

    get_killswitch().reset()
    await _cycles(agent, clock, slo, [0.40])
    assert model.calls == 1
