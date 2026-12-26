"""The record-only agent policy: an agent that keeps running but only records
what it would do. The sweep over every action path is tests/test_record_only_sweep.py,
the audit outcome tests/test_audit_skipped.py; these cover the policy value, the
policy engine, and what each agent remembers (or doesn't) between runs.

    PATCH /api/agents/{id}/config {"policy": "record-only"} ──▶ saved; unknown values 422
    PolicyEngine: deny list ▶ record-only (reports still run) ▶ the rest
    agent memory: cadence stamps under would_have:, never the real ones; read as the
                  later of the two under record-only, the real one only otherwise
    episodes: a would-have the agent keeps deciding is recorded once, again only once
              it stopped deciding it (the service recovered, the operation got an SLO)
    a person's request: decided with the policy saved in storage, not this process's copy
    a zone change: no event under record-only, and announced once acting again
    the reactive path: keeps what it decides, whatever the policy
    a request made before the switch: still carried out when a person approves it
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import ClassVar

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.agents.base import WOULD_HAVE_PREFIX, BaseAgent
from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.custom.agent import CustomAgent
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.scheduler import AgentScheduler
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.core.audit import audit_logger
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig, AgentStatus
from agenttel_server.models.approval import ApprovalDecision
from agenttel_server.models.capabilities import ToolCallContext
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform import audit_labels
from agenttel_server.platform.approval import approval_workflow
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.policy import (
    RUNS_UNDER_RECORD_ONLY,
    PolicyDecision,
    PolicyEngine,
    PolicyRateLimit,
    records_only,
)
from agenttel_server.ws.events import event_bus

RECORD_ONLY = AgentConfig(policy="record-only")


def _action(action_type: str, agent_id: str = "slo-agent", **params) -> AgentAction:
    return AgentAction(id=str(ULID()), agent_id=agent_id, action_type=action_type,
                       description=f"{action_type} test", params=params, tenant_id=get_tenant_id())


# ---------------------------------------------------------------------------
# The policy value
# ---------------------------------------------------------------------------


@pytest.fixture
def slo_agent_registered():
    registered_here = agent_registry.get("slo-agent") is None
    if registered_here:
        agent_registry.register(SloAgent())
    agent = agent_registry.get("slo-agent")
    original = agent.config
    yield agent
    agent.config = original
    if registered_here:
        agent_registry.unregister("slo-agent")


async def test_record_only_is_a_policy_the_api_saves(client: AsyncClient, slo_agent_registered):
    resp = await client.patch("/api/agents/slo-agent/config", json={"policy": "record-only"})

    assert resp.status_code == 200, resp.text
    assert slo_agent_registered.config.policy == "record-only"
    assert slo_agent_registered.records_only_for_tenant
    assert slo_agent_registered.runs_for_tenant  # it keeps running
    saved = await storage.list_agent_settings(get_tenant_id())
    assert saved["slo-agent"].policy == "record-only"
    listed = next(a for a in (await client.get("/api/agents")).json()["data"] if a["id"] == "slo-agent")
    assert listed["config"]["policy"] == "record-only"


@pytest.mark.parametrize("policy", ["record_only", "off", "Record-Only", ""])
async def test_an_unknown_policy_is_a_plain_422(client: AsyncClient, slo_agent_registered, policy):
    resp = await client.patch("/api/agents/slo-agent/config", json={"policy": policy})

    assert resp.status_code == 422
    assert resp.json()["detail"] == (
        "Policy must be one of auto-approve, require-approval, record-only or disabled"
    )
    assert slo_agent_registered.config.policy != policy


# ---------------------------------------------------------------------------
# The policy engine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action_type", ["budget_warning", "enforce_deployment_freeze", "propose_slo",
                                         "custom_alert", "rotate_keys", "delete_slo", "create_slo"])
def test_record_only_records_safe_unlisted_and_approval_actions_alike(action_type):
    engine = PolicyEngine()
    action = _action(action_type)

    assert engine.evaluate(action, "record-only") == PolicyDecision.RECORD_ONLY
    assert engine.evaluate_full(action, "record-only").decision == "record-only"
    assert engine.evaluate(action, "auto-approve") != PolicyDecision.RECORD_ONLY


def test_denied_actions_stay_denied_and_reports_still_run():
    engine = PolicyEngine()
    assert engine.evaluate(_action("delete_service"), "record-only") == PolicyDecision.DENY
    assert not records_only("delete_service", "record-only", "slo-agent")  # the loop hands it to act(), which denies it
    for report, owner in RUNS_UNDER_RECORD_ONLY.items():
        assert not records_only(report, "record-only", owner)
        assert engine.evaluate(_action(report, agent_id=owner), "record-only") == PolicyDecision.AUTO_APPROVE


@pytest.mark.parametrize("agent_id", ["custom-agent", "another-agent"])
def test_a_report_runs_only_for_the_agent_that_owns_it(agent_id):
    engine = PolicyEngine()
    for report in RUNS_UNDER_RECORD_ONLY:
        assert records_only(report, "record-only", agent_id)
        assert engine.evaluate(_action(report, agent_id=agent_id), "record-only") == PolicyDecision.RECORD_ONLY
        assert engine.evaluate_full(_action(report, agent_id=agent_id), "record-only").decision == "record-only"
    # Each owner's report only: the SLO agent doesn't run the budget report as its own.
    assert records_only("generate_budget_report", "record-only", "slo-agent")
    assert records_only("generate_slo_report", "record-only", "error-budget-agent")


@pytest.mark.parametrize("report", ["generate_slo_report", "generate_budget_report"])
async def test_a_custom_rule_named_like_a_routine_report_is_only_recorded(monkeypatch, report):
    """A rule keeps any action type: named like a report it went past record-only, with a real
    notification and events, the same as auto-approve."""
    sent: list = []

    async def notify(**kwargs):
        sent.append(kwargs)

    async def publish(event_type, data=None, **kwargs):
        sent.append(event_type)

    monkeypatch.setattr("agenttel_server.agents.custom.agent.notification_service.send", notify)
    monkeypatch.setattr(event_bus, "publish", publish)
    agent = CustomAgent({
        "agent_id": "custom-report", "name": "C", "notification_channels": ["in_app"],
        "rules": [{"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05,
                   "action_type": report}],
    })
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="record-only")
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name="checkout", tier="critical", first_seen=now, last_seen=now))
    await storage.save_operation(Operation(name="POST /pay", service_name="checkout", last_seen=now))
    await storage.record_metrics("checkout", "POST /pay", {"error_rate": 0.3})

    assert await agent.run_cycle() == []

    [entry] = await audit_logger.list_entries(agent_id="custom-report")
    assert (entry.action_type, entry.status, entry.outcome) == (report, "skipped", "skipped")
    assert sent == []


def test_an_action_only_recorded_uses_no_rate_limit():
    engine = PolicyEngine()
    engine.set_rate_limit(max_actions=1, window_seconds=3600)
    engine.add_rate_limit(PolicyRateLimit(agent_id="slo-agent", action_type="propose_slo", max_per_hour=0))
    for _ in range(3):
        assert engine.evaluate(_action("propose_slo"), "record-only") == PolicyDecision.RECORD_ONLY
    assert engine.evaluate(_action("budget_warning"), "auto-approve") == PolicyDecision.AUTO_APPROVE


# ---------------------------------------------------------------------------
# What the agents remember
# ---------------------------------------------------------------------------


def _record_only(agent: BaseAgent) -> BaseAgent:
    agent.status = AgentStatus.RUNNING
    agent.config = RECORD_ONLY
    return agent


class _Stub:
    """Run an agent's loop on decisions given, not on telemetry."""

    @staticmethod
    def loop(agent: BaseAgent, monkeypatch, decide) -> None:
        async def observe():
            return {"tick": str(ULID())}  # never the same: no cached analysis

        async def reason(observations):
            return {}

        monkeypatch.setattr(agent, "observe", observe)
        monkeypatch.setattr(agent, "reason", reason)
        monkeypatch.setattr(agent, "decide", decide)


async def _rows(agent_id: str) -> list:
    return await audit_logger.list_entries(agent_id=agent_id)


async def test_a_would_have_proposal_is_recorded_once_a_day_not_every_run(monkeypatch):
    agent = _record_only(SloAgent())
    params = {"service": "checkout", "operation": "POST /pay", "slo_type": "availability"}

    async def decide(analysis):
        return [_action("propose_slo", **params), _action("propose_slo", **{**params, "slo_type": "latency"})]

    _Stub.loop(agent, monkeypatch, decide)
    for _ in range(3):
        await agent.run_cycle()
    assert [(e.outcome, e.input_data["slo_type"]) for e in await _rows("slo-agent")] == [
        ("skipped", "latency"), ("skipped", "availability"),  # newest first
    ]

    agent.config = AgentConfig(policy="record-only", params={"record_only_repeat_hours": 0})
    await agent.run_cycle()
    assert len(await _rows("slo-agent")) == 4


async def test_burn_rate_alert_cadence_under_record_only_doesnt_hold_back_the_real_alert(monkeypatch):
    agent = _record_only(SloAgent())
    budget = {
        "slo_id": "slo-1", "slo_name": "Pay", "service": "checkout", "operation": "POST /pay",
        "burn_rate": 14.4, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "page", "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 14.4, "short_burn_rate": 15.0, "threshold": 14.4}],
    }

    first = await agent._decide_burn_rate_alerts([budget])
    await agent.act_on_decided(first)
    again = await agent._decide_burn_rate_alerts([budget])

    assert len(first) == 1 and again == []  # the would-have keeps the real cadence
    assert agent.memory.get("alert_fired_slo-1_page") is None
    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}alert_fired_slo-1_page")

    agent.config = AgentConfig(policy="auto-approve")
    assert len(await agent._decide_burn_rate_alerts([budget])) == 1  # the real one isn't held back


def _yellow(svc: str = "checkout") -> dict:
    return {
        "service_assessments": [{
            "service": svc, "zone": "yellow", "min_budget_remaining": 0.35, "max_burn_rate": 1.5,
            "needs_freeze": False, "can_lift_freeze": False, "deployment_recommendation": "Careful",
            "reasoning": "Yellow",
        }],
        "reallocation_recommendations": [], "active_freezes": [], "overall_summary": "",
    }


def _green(svc: str = "checkout") -> dict:
    analysis = _yellow(svc)
    analysis["service_assessments"][0].update(zone="green", min_budget_remaining=0.8)
    return analysis


def _warnings(actions: list[AgentAction]) -> list[AgentAction]:
    return [a for a in actions if a.action_type == "budget_warning"]


async def test_a_budget_warning_only_recorded_isnt_remembered_as_sent():
    agent = _record_only(ErrorBudgetAgent())

    await agent.decide(_yellow())
    assert len(_warnings(await agent.decide(_yellow()))) == 1  # 2 sustained cycles
    assert agent.memory.get("warned_checkout") is None
    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}warned_checkout")["zone"] == "yellow"
    assert _warnings(await agent.decide(_yellow())) == []  # not again within 24 h

    agent.config = AgentConfig(policy="require-approval")
    real = _warnings(await agent.decide(_yellow())) + _warnings(await agent.decide(_yellow()))
    assert len(real) == 1  # the real warning still goes out
    assert agent.memory.get("warned_checkout")["zone"] == "yellow"

    await agent.decide(_green())  # leaving the zone clears both
    assert agent.memory.get("warned_checkout") is None
    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}warned_checkout") is None


def _red(svc: str = "checkout") -> dict:
    analysis = _yellow(svc)
    analysis["service_assessments"][0].update(zone="red", min_budget_remaining=0.03, needs_freeze=True)
    return analysis


async def test_a_freeze_only_recorded_isnt_active_and_isnt_recorded_every_run(monkeypatch):
    agent = _record_only(ErrorBudgetAgent())

    async def decide(analysis):
        return [a for a in await ErrorBudgetAgent.decide(agent, _red()) if a.action_type != "generate_budget_report"]

    _Stub.loop(agent, monkeypatch, decide)
    for _ in range(6):
        await agent.run_cycle()

    rows = await _rows("error-budget-agent")
    assert [(e.action_type, e.outcome) for e in rows] == [("enforce_deployment_freeze", "skipped")]
    assert await storage.get_active_deploy_freeze("checkout") is None
    assert agent.memory.get("recovery_scenario_checkout") is None
    assert agent.memory.get("budget_events") is None
    assert await approval_workflow.list_all() == []


async def test_a_custom_rule_only_recorded_has_its_own_cooldown_and_doesnt_count_as_fired():
    agent = _record_only(CustomAgent({
        "agent_id": "custom-cooldown", "rules": [
            {"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05, "cooldown_minutes": 10},
        ],
    }))
    violation = {"rule_name": "errors", "service": "checkout", "operation": "POST /pay", "metric": "error_rate",
                 "value": 0.2, "threshold": 0.05, "condition": "gt", "severity": "high",
                 "action_type": "custom_alert", "cooldown_minutes": 10}
    analysis = {"violations": [violation], "llm_analysis": None}

    assert len(await agent.decide(analysis)) == 1
    assert await agent.decide(analysis) == []  # the would-have keeps the rule's cooldown
    assert agent._fire_counts == {}

    agent.config = AgentConfig(policy="auto-approve")
    assert len(await agent.decide(analysis)) == 1  # the real alert isn't held back
    assert agent._fire_counts == {"errors::checkout::POST /pay": 1}


# ---------------------------------------------------------------------------
# A plugin agent that doesn't know record-only, and the scheduler
# ---------------------------------------------------------------------------


class _UnawarePlugin(BaseAgent):
    """A plugin agent whose act() predates record-only: it runs whatever it's handed and
    leaves the auditing to the scheduler."""

    ran: ClassVar[list[str]] = []

    def __init__(self) -> None:
        super().__init__("unaware-plugin", "Unaware Agent", "Runs what it decides")

    async def observe(self):
        return {"tick": str(ULID())}

    async def reason(self, observations):
        return {}

    async def decide(self, analysis):
        return [_action("rotate_keys", agent_id=self.id, service="checkout", operation="POST /pay")]

    async def act(self, action):
        self.ran.append(action.action_type)
        action.status = "executed"
        return action


async def test_the_loop_records_only_even_for_an_agent_that_doesnt_know_the_policy(monkeypatch):
    agent = _record_only(_UnawarePlugin())
    _UnawarePlugin.ran = []
    published: list[str] = []

    async def publish(event_type, data=None, **kwargs):
        published.append(event_type)

    monkeypatch.setattr(event_bus, "publish", publish)
    monkeypatch.setattr(agent_registry, "_agents", {agent.id: agent})
    monkeypatch.setattr(AgentScheduler, "_get_tenant_ids", _current_tenant_only)

    scheduler = AgentScheduler()
    monkeypatch.setattr(scheduler, "_reload_settings", _no_reload)

    task = asyncio.create_task(scheduler.run())  # one tick, then it waits a second
    await asyncio.sleep(0.2)
    scheduler.stop()
    await task

    assert _UnawarePlugin.ran == []
    assert "action_executed" not in published
    [row] = await _rows("unaware-plugin")
    assert (row.action_type, row.outcome, row.service, row.operation) == (
        "rotate_keys", "skipped", "checkout", "POST /pay",
    )
    assert audit_labels.action_label_for(row.action_type, row.outcome) == "Would have: rotate keys"
    assert agent.recent_actions_for_tenant() == []


async def _current_tenant_only(self) -> list[str]:
    return [get_tenant_id()]


async def _no_reload() -> None:
    return None


# ---------------------------------------------------------------------------
# A person's request through an agent set to record-only
# ---------------------------------------------------------------------------


async def test_asking_to_override_a_freeze_is_only_recorded(client: AsyncClient, monkeypatch):
    agent = ErrorBudgetAgent()
    monkeypatch.setattr(agent_registry, "_agents", {agent.id: agent})
    await storage.save_agent_settings(get_tenant_id(), agent.id, RECORD_ONLY, "test")
    # This process's copy is stale, as an api process's is: it doesn't reload saved settings.
    agent.load_configs({})
    assert not agent.records_only_for_tenant
    await storage.start_deploy_freeze("checkout", reason="r", started_by="u-ops")  # with none on, it's refused first

    resp = await client.post("/api/error-budget/services/checkout/override")

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["approval_status"] == "skipped"
    assert await approval_workflow.list_all() == []
    [row] = await _rows("error-budget-agent")
    assert (row.action_type, row.outcome, row.service) == ("override_deployment_freeze", "skipped", "checkout")


async def test_asking_to_override_follows_the_saved_policy_not_this_process(client: AsyncClient, monkeypatch):
    agent = _record_only(ErrorBudgetAgent())  # this process's copy says record-only
    monkeypatch.setattr(agent_registry, "_agents", {agent.id: agent})
    await storage.save_agent_settings(get_tenant_id(), agent.id, AgentConfig(policy="require-approval"), "test")
    await storage.start_deploy_freeze("checkout", reason="r", started_by="u-ops")  # with none on, it's refused first

    resp = await client.post("/api/error-budget/services/checkout/override")

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["approval_status"] == "pending_approval"
    [request] = await approval_workflow.list_all()
    assert request.action_type == "override_deployment_freeze"
    assert agent.records_only_for_tenant  # the request read the saved settings; it didn't change the copy


# ---------------------------------------------------------------------------
# Cadence across the switch to record-only
# ---------------------------------------------------------------------------


async def test_switching_to_record_only_right_after_a_real_warning_records_no_would_have():
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    real = _warnings(await agent.decide(_yellow())) + _warnings(await agent.decide(_yellow()))
    assert len(real) == 1  # the real agent won't warn again for warning_repeat_hours

    agent.config = RECORD_ONLY
    after = _warnings(await agent.decide(_yellow())) + _warnings(await agent.decide(_yellow()))

    assert after == []  # nor would it have: the real warning's stamp still counts
    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}warned_checkout") is None

    agent.config = AgentConfig(policy="record-only", params={"warning_repeat_hours": 0})
    assert len(_warnings(await agent.decide(_yellow()))) == 1  # due again: recorded, under would_have:
    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}warned_checkout")["zone"] == "yellow"


async def test_a_real_burn_rate_alert_spaces_out_the_would_have_after_the_switch():
    agent = SloAgent()
    agent.config = AgentConfig(policy="auto-approve")
    budget = {
        "slo_id": "slo-1", "slo_name": "Pay", "service": "checkout", "operation": "POST /pay",
        "burn_rate": 14.4, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "page", "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 14.4, "short_burn_rate": 15.0, "threshold": 14.4}],
    }
    assert len(await agent.act_on_decided(await agent._decide_burn_rate_alerts([budget]))) == 1  # the real alert

    agent.config = RECORD_ONLY
    assert await agent._decide_burn_rate_alerts([budget]) == []  # within its window: no would-have


def test_cadence_stamp_reads_the_later_of_the_real_and_the_would_have_stamp():
    agent = _UnawarePlugin()
    early, late = "2026-10-30T08:00:00+00:00", "2026-10-30T09:00:00+00:00"
    stamps = {"k": early, f"{WOULD_HAVE_PREFIX}k": late, "w": {"zone": "red", "at": late},
              f"{WOULD_HAVE_PREFIX}w": {"zone": "yellow", "at": early}, "only_real": early}

    agent.config = AgentConfig(policy="auto-approve")
    assert agent.cadence_stamp("k", stamps) == early  # a would-have never holds back the real action

    agent.config = RECORD_ONLY
    assert agent.cadence_stamp("k", stamps) == late
    assert agent.cadence_stamp("w", stamps) == {"zone": "red", "at": late}
    assert agent.cadence_stamp("only_real", stamps) == early
    assert agent.cadence_stamp("missing", stamps) is None


# ---------------------------------------------------------------------------
# Episodes: a would-have the agent keeps deciding is recorded once per episode
# ---------------------------------------------------------------------------


def _scripted(agent: BaseAgent, monkeypatch, analyses: list[dict]) -> None:
    """Run the agent's own decide() on these analyses, one per cycle."""
    it = iter(analyses)

    async def observe():
        return {"tick": str(ULID())}

    async def reason(observations):
        return next(it)

    monkeypatch.setattr(agent, "observe", observe)
    monkeypatch.setattr(agent, "reason", reason)


async def _would_haves(agent_id: str, action_type: str) -> int:
    return sum(1 for e in await _rows(agent_id) if e.action_type == action_type and e.outcome == "skipped")


async def test_a_second_freeze_episode_within_a_day_is_recorded_again(monkeypatch):
    agent = _record_only(ErrorBudgetAgent())
    red, green = _red(), _green()
    _scripted(agent, monkeypatch, [red, red, red, red, green, red, red])

    for _ in range(4):  # 2 cycles to decide, then decided again while still red
        await agent.run_cycle()
    assert await _would_haves(agent.id, "enforce_deployment_freeze") == 1

    for _ in range(3):  # recovered, then red again: the real agent would have frozen again
        await agent.run_cycle()
    assert await _would_haves(agent.id, "enforce_deployment_freeze") == 2


async def test_a_second_lift_episode_is_recorded_again(monkeypatch):
    agent = _record_only(ErrorBudgetAgent())
    await storage.start_deploy_freeze("checkout", reason="r", started_by=agent.id)  # the lift names it

    def lift(can: bool) -> dict:
        analysis = _green()
        analysis["service_assessments"][0]["can_lift_freeze"] = can
        analysis["active_freezes"] = ["checkout"]  # a real freeze from before the switch
        return analysis

    _scripted(agent, monkeypatch, [lift(True), lift(True), lift(False), lift(True)])
    for _ in range(2):
        await agent.run_cycle()
    assert await _would_haves(agent.id, "lift_deployment_freeze") == 1

    for _ in range(2):
        await agent.run_cycle()
    assert await _would_haves(agent.id, "lift_deployment_freeze") == 2


async def test_a_would_be_proposal_episode_ends_when_the_operation_is_covered(monkeypatch):
    from tests.test_slo_agent import _seed_service

    monkeypatch.setattr(
        "agenttel_server.agents.slo.agent.get_provider_for_scope",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no LLM in this test")),
    )
    await _seed_service()
    agent = _record_only(SloAgent())

    async def run() -> None:
        agent._last_fingerprint_by_tenant.clear()  # telemetry moves between runs, as it does live
        await agent.run_cycle()

    for _ in range(2):
        await run()
    proposed = await _would_haves(agent.id, "propose_slo")
    assert proposed >= 1  # once per type, not every run
    keys = agent.memory.keys_with_prefix(f"{WOULD_HAVE_PREFIX}propose_slo:")
    assert keys and all(agent.memory.get(k) for k in keys)

    await storage.save_slo(SloDefinition(
        id=str(ULID()), name="Payments", service_name="payment-service",
        operation_name="POST /api/payments", slo_type=SloType.AVAILABILITY, target=0.999,
    ))
    await run()
    # Per type: availability is covered, and the latency one it lacks still is its own episode.
    assert [k.endswith("|availability") for k in keys if agent.memory.get(k) is None] == [True]
    assert await _would_haves(agent.id, "propose_slo") == proposed
    await storage.save_slo(SloDefinition(
        id=str(ULID()), name="Payments latency", service_name="payment-service",
        operation_name="POST /api/payments", slo_type=SloType.LATENCY, target=300.0,
    ))
    await run()
    assert all(agent.memory.get(k) is None for k in keys)  # covered: the episode ended
    assert await _would_haves(agent.id, "propose_slo") == proposed

    async def no_slos(*args, **kwargs):
        return []

    monkeypatch.setattr(storage, "list_slos", no_slos)  # the SLO is gone again
    await run()
    assert await _would_haves(agent.id, "propose_slo") == 2 * proposed  # a new episode


async def test_the_recheck_episode_ends_when_nothing_is_due():
    agent = _record_only(SloAgent())
    await agent.memory.ensure_loaded()
    key = f"{WOULD_HAVE_PREFIX}recheck_slo_proposals:"
    await agent.memory.set(key, "2026-10-30T08:00:00+00:00")

    assert await agent._decide_rechecks([{"service": "checkout", "operation": "POST /pay"}]) == []

    assert agent.memory.get(key) is None


# ---------------------------------------------------------------------------
# A budget zone change: decide() publishes it, past act()
# ---------------------------------------------------------------------------


def _zones(zone: str, svc: str = "checkout") -> dict:
    return {"service_zones": {svc: {"zone": zone, "budget_remaining": 0.3}}}


@pytest.fixture
def agent_events(monkeypatch) -> list[AgentEvent]:
    seen: list[AgentEvent] = []

    async def publish_event(event):
        seen.append(event)
        return 0

    monkeypatch.setattr(coordinator, "publish_event", publish_event)
    return seen


async def test_a_zone_change_under_record_only_goes_out_only_once_acting_again(agent_events):
    agent = _record_only(ErrorBudgetAgent())

    await agent.decide(_zones("orange"))
    await agent.decide(_zones("red"))
    assert agent_events == []  # no agent hears it
    assert agent.memory.get("zone_checkout") is None

    agent.config = AgentConfig(policy="require-approval")
    await agent.decide(_zones("red"))  # the real one: from the zone last announced
    [event] = agent_events
    assert (event.event_type, event.data["from_zone"], event.data["to_zone"]) == (
        EventType.BUDGET_ZONE_CHANGED, "green", "red",
    )
    await agent.decide(_zones("red"))
    assert len(agent_events) == 1


async def test_a_zone_change_goes_out_under_a_policy_that_acts(agent_events):
    agent = ErrorBudgetAgent()
    agent.config = AgentConfig(policy="auto-approve")
    await agent.memory.ensure_loaded()

    await agent.decide(_zones("orange"))

    assert [e.data["to_zone"] for e in agent_events] == ["orange"]


# ---------------------------------------------------------------------------
# The reactive path keeps what it decides
# ---------------------------------------------------------------------------


def _reacting(agent: ErrorBudgetAgent, monkeypatch, analysis: dict) -> AgentEvent:
    async def observe():
        return {"tick": 1}

    async def reason(observations):
        return analysis

    monkeypatch.setattr(agent, "observe", observe)
    monkeypatch.setattr(agent, "reason", reason)
    return AgentEvent(event_type=EventType.INCIDENT_CREATED, source_agent="test", data={"service": "checkout"})


async def _warning_rows() -> list:
    return [e for e in await _rows("error-budget-agent") if e.action_type == "budget_warning"]


async def test_a_reactive_recalculation_under_record_only_keeps_the_warning_it_stamped(monkeypatch):
    """It dropped what decide() returned and the stamp stayed: no row, for the whole window."""
    agent = _record_only(ErrorBudgetAgent())
    agent.status = AgentStatus.RUNNING
    event = _reacting(agent, monkeypatch, _yellow())
    await agent.memory.set("warning_count_checkout", 1)  # one more makes it sustained

    await agent._reactive_recalculate_budget(event)

    assert agent.memory.get(f"{WOULD_HAVE_PREFIX}warned_checkout")["zone"] == "yellow"
    [entry] = await _warning_rows()
    assert (entry.status, entry.outcome, entry.service) == ("skipped", "skipped", "checkout")


async def test_a_reactive_recalculation_sends_the_warning_it_stamped(monkeypatch):
    """The same on an ordinary policy: the real warning was stamped, and held back."""
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")
    await agent.memory.ensure_loaded()
    event = _reacting(agent, monkeypatch, _yellow())
    await agent.memory.set("warning_count_checkout", 1)

    await agent._reactive_recalculate_budget(event)

    [entry] = await _warning_rows()
    assert entry.status == "executed"
    assert len(agent.recent_actions_for_tenant()) == 1


async def test_a_reactive_recalculation_keeps_the_sustained_freeze(monkeypatch):
    """decide() zeroes a freeze's sustained count as it builds the action: dropped, the
    count started over and the freeze waited on."""
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="auto-approve")
    await agent.memory.ensure_loaded()
    event = _reacting(agent, monkeypatch, _red())
    await agent.memory.set("freeze_count_checkout", 1)

    await agent._reactive_recalculate_budget(event)

    assert [e.action_type for e in await _rows("error-budget-agent")][0] == "enforce_deployment_freeze"


@pytest.mark.parametrize("config", [AgentConfig(policy="disabled"), AgentConfig(enabled=False)])
async def test_an_agent_not_running_for_the_tenant_doesnt_react(monkeypatch, config):
    agent = ErrorBudgetAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = config
    await agent.memory.ensure_loaded()
    event = _reacting(agent, monkeypatch, _yellow())
    await agent.memory.set("warning_count_checkout", 1)

    await agent._reactive_recalculate_budget(event)

    assert await _warning_rows() == []
    assert agent.memory.get("warned_checkout") is None


# ---------------------------------------------------------------------------
# A request made before the switch is still carried out when a person approves it
# ---------------------------------------------------------------------------


@pytest.fixture
def budget_agent_registered():
    registered_here = agent_registry.get("error-budget-agent") is None
    if registered_here:
        agent_registry.register(ErrorBudgetAgent())
    yield agent_registry.get("error-budget-agent")
    if registered_here:
        agent_registry.unregister("error-budget-agent")


async def test_approving_an_agents_request_made_before_the_switch_still_runs_it(budget_agent_registered):
    agent = budget_agent_registered
    agent.config = AgentConfig(policy="require-approval")
    await agent.memory.ensure_loaded()
    action = _action("enforce_deployment_freeze", "error-budget-agent", service="checkout",
                     zone="red", budget_remaining=0.03, burn_rate=5.0)
    assert (await agent.act(action)).status == "pending_approval"
    [request] = await approval_workflow.list_pending()

    agent.config = RECORD_ONLY
    await storage.save_agent_settings(get_tenant_id(), agent.id, RECORD_ONLY, "test")
    resolved = await approval_workflow.resolve(
        request.id, ApprovalDecision(approved=True, comment="go", decided_by="sam"),
    )

    assert resolved.execution_status == "executed"
    assert {f.service_name for f in await storage.list_active_deploy_freezes()} == {"checkout"}
    rows = await _rows(agent.id)
    assert {e.outcome for e in rows} == {"pending", "executed"}  # the ask, and the run; no would-have


async def test_approving_a_write_tools_request_made_before_the_switch_still_runs_it(budget_agent_registered):
    """The same through the action gate: approving runs the handler, whatever the policy is now."""
    from agenttel_server.agents.error_budget import actions as _handlers  # noqa: F401 (registers handlers)
    from agenttel_server.platform.actions import execute_or_propose

    agent = budget_agent_registered
    await storage.start_deploy_freeze("checkout", reason="r", started_by="u-ops")  # a freeze to lift
    result = await execute_or_propose(
        "lift_deploy_freeze", "error-budget-agent", {"service": "checkout", "reason": "Recovered"},
        "Lift the freeze on checkout", "medium", ToolCallContext(tenant_id=get_tenant_id()), service="checkout",
    )
    assert result["executed"] is False and not result.get("recorded_only")
    request = await storage.get_approval_by_action_id(result["action_id"])

    agent.config = RECORD_ONLY
    await storage.save_agent_settings(get_tenant_id(), agent.id, RECORD_ONLY, "test")
    resolved = await approval_workflow.resolve(
        request.id, ApprovalDecision(approved=True, comment="go", decided_by="sam"),
    )

    assert resolved.execution_status == "executed", resolved.execution_result
    assert await storage.get_active_deploy_freeze("checkout") is None


# ---------------------------------------------------------------------------
# The gate can't read the policy
# ---------------------------------------------------------------------------


async def _pool_timeout(*args, **kwargs):
    raise RuntimeError("pool timeout")


@pytest.mark.parametrize("saved", ["record-only", "auto-approve", "require-approval"])
async def test_a_policy_it_cant_read_fails_the_tool_call_and_asks_nobody(saved, monkeypatch):
    from agenttel_server.agents.capabilities import capability_registry
    from agenttel_server.agents.error_budget import actions as _handlers  # noqa: F401 (registers handlers)
    from agenttel_server.agents.error_budget.tools import create_tools
    from agenttel_server.platform import actions

    tools_before = capability_registry.get_tools(agent_id="error-budget-agent")
    capability_registry.register_tools("error-budget-agent", create_tools())
    ran = []

    async def handler(params, context, service):
        ran.append(params)
        return {"success": True, "message": "done"}

    monkeypatch.setitem(actions._HANDLERS, "enforce_deployment_freeze", handler)
    await storage.save_agent_settings(get_tenant_id(), "error-budget-agent", AgentConfig(policy=saved), "test")
    monkeypatch.setattr(storage, "list_agent_settings", _pool_timeout)  # what's saved can't be read

    try:
        result = await capability_registry.call_tool(
            "error-budget-agent", "enforce_deploy_freeze", {"service": "checkout", "reason": "x"},
            ToolCallContext(tenant_id=get_tenant_id()),
        )
    finally:
        capability_registry.register_tools("error-budget-agent", tools_before)

    assert result.success is False
    assert "policy" in result.error.message and "couldn't be read" in result.error.message
    assert ran == []
    assert await approval_workflow.list_all() == []
    assert await _rows("error-budget-agent") == []


async def test_an_action_a_person_asked_for_and_only_recorded_is_their_row():
    from agenttel_server.platform.actions import execute_or_propose

    await storage.save_agent_settings(get_tenant_id(), "error-budget-agent", AgentConfig(policy="record-only"), "test")

    outcome = await execute_or_propose(
        "enforce_deployment_freeze", "error-budget-agent", {"service": "checkout"}, "Freeze checkout", "medium",
        ToolCallContext(tenant_id=get_tenant_id(), person="alice"), service="checkout",
    )

    assert outcome["recorded_only"] is True
    [row] = await _rows("error-budget-agent")
    assert (row.actor_kind, row.actor, row.outcome) == ("person", "alice", "skipped")


def _refused_by(refusal: str, monkeypatch) -> None:
    """The policy engine singleton refuses the Error Budget agent's freeze: a DENY override of its action type, or a
    full rate limit. monkeypatch puts the singleton's state back after the test."""
    from agenttel_server.platform.policy import policy_engine

    if refusal == "deny":
        monkeypatch.setitem(policy_engine._overrides, "enforce_deployment_freeze", PolicyDecision.DENY)
    else:
        monkeypatch.setattr(policy_engine, "_sliding_rate_limiter", policy_engine._sliding_rate_limiter)
        policy_engine.set_rate_limit(1, 3600)
        policy_engine._sliding_rate_limiter.record("error-budget-agent")


@pytest.mark.parametrize("person", [None, "alice"])
@pytest.mark.parametrize("refusal", ["deny", "rate-limited"])
async def test_an_action_the_policy_refuses_at_the_gate_asks_nobody_and_runs_nothing(refusal, person, monkeypatch):
    """With the real engine and storage: a freeze its policy denies, or one over a full rate limit, is refused, whoever
    asked for it. No request waits, no notice goes to approvers, nothing is frozen, and its one row reads "Tried to …",
    "Denied by policy", with the tool's own description and params; a person's row is the person's."""
    from agenttel_server.agents.error_budget import actions as _handlers  # noqa: F401 (registers handlers)
    from agenttel_server.models.capabilities import ToolFailedError
    from agenttel_server.platform.actions import execute_or_propose
    from agenttel_server.platform.notifications import notification_service

    sent: list = []

    async def send(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(notification_service, "send", send)
    _refused_by(refusal, monkeypatch)

    with pytest.raises(ToolFailedError, match="^Denied by policy$"):
        await execute_or_propose(
            "enforce_deployment_freeze", "error-budget-agent", {"service": "checkout", "reason": "Budget critical"},
            "Freeze checkout", "high", ToolCallContext(tenant_id=get_tenant_id(), person=person or ""), service="checkout",
        )

    assert (await approval_workflow.list_all(), sent) == ([], [])
    assert await storage.list_active_deploy_freezes() == []
    [row] = await _rows("error-budget-agent")
    assert (row.status, row.outcome, row.outcome_detail) == ("denied", "denied", "Denied by policy")
    assert (row.description, row.input_data, row.output_data, row.service) == (
        "Freeze checkout", {"service": "checkout", "reason": "Budget critical"}, {}, "checkout",
    )
    assert (row.actor_kind, row.actor) == (("person", "alice") if person else ("agent", "error-budget-agent"))
    assert audit_labels.entry_label(row).startswith("Tried to ")


async def test_a_policy_it_cant_read_raises_at_the_gate_rather_than_proposing(monkeypatch):
    from agenttel_server.platform.actions import PolicyUnreadableError, execute_or_propose

    monkeypatch.setattr(storage, "list_agent_settings", _pool_timeout)
    with pytest.raises(PolicyUnreadableError, match="couldn't be read"):
        await execute_or_propose(
            "lift_deploy_freeze", "error-budget-agent", {"service": "checkout"},
            "Lift the freeze on checkout", "medium", ToolCallContext(tenant_id=get_tenant_id()), service="checkout",
        )

    assert await approval_workflow.list_all() == []


async def test_the_engine_failing_doesnt_ask_about_an_agent_on_record_only(monkeypatch):
    """The policy was read and says record-only: the engine failing is no reason to ask anyone."""
    from agenttel_server.platform.actions import execute_or_propose
    from agenttel_server.platform.policy import policy_engine

    await storage.save_agent_settings(get_tenant_id(), "error-budget-agent", RECORD_ONLY, "test")

    def boom(*args, **kwargs):
        raise RuntimeError("policy down")

    monkeypatch.setattr(policy_engine, "evaluate_full", boom)
    result = await execute_or_propose(
        "lift_deploy_freeze", "error-budget-agent", {"service": "checkout"},
        "Lift the freeze on checkout", "medium", ToolCallContext(tenant_id=get_tenant_id()), service="checkout",
    )

    assert result["recorded_only"] is True
    assert await approval_workflow.list_all() == []


# ---------------------------------------------------------------------------
# One row that can't be written
# ---------------------------------------------------------------------------


def _row_fails_once(monkeypatch, action_type: str | None = None) -> list[str]:
    """The next row (of ``action_type``, if given) can't be written. Returns what failed."""
    failed: list[str] = []
    write = audit_logger.log_action

    async def log_action(*args, **kwargs):
        if not failed and action_type in (None, kwargs.get("action_type")):
            failed.append(kwargs.get("action_type", ""))
            raise RuntimeError("db blip")
        return await write(*args, **kwargs)

    monkeypatch.setattr(audit_logger, "log_action", log_action)
    return failed


async def test_one_row_that_cant_be_written_doesnt_lose_the_rest_of_the_cycle(monkeypatch):
    agent = _record_only(SloAgent())
    slo_types = ["availability", "latency", "throughput"]

    async def decide(analysis):
        return [
            _action("propose_slo", service="checkout", operation="POST /pay", slo_type=slo_type)
            for slo_type in slo_types
        ]

    _Stub.loop(agent, monkeypatch, decide)
    failed = _row_fails_once(monkeypatch)

    await agent.run_cycle()

    assert failed == ["propose_slo"]
    assert sorted(e.input_data["slo_type"] for e in await _rows("slo-agent")) == ["latency", "throughput"]
    assert agent.consecutive_failures == 0

    await agent.run_cycle()  # only the lost one is due again
    assert sorted(e.input_data["slo_type"] for e in await _rows("slo-agent")) == sorted(slo_types)


async def _lost_then_recorded(agent, monkeypatch, decide) -> None:
    """A decision whose row can't be written is decided again next time, and has one row then."""
    failed = _row_fails_once(monkeypatch)
    decided = await decide()
    assert len(decided) == 1
    assert await agent.act_on_decided(decided) == []
    assert failed and await _rows(agent.id) == []

    decided = await decide()
    assert len(decided) == 1, "the stamp was kept although its row failed"
    await agent.act_on_decided(decided)
    assert [e.outcome for e in await _rows(agent.id)] == ["skipped"]
    assert await decide() == []  # and now it's stamped


async def test_a_burn_rate_alert_keeps_no_stamp_when_its_row_fails(monkeypatch):
    agent = _record_only(SloAgent())
    budget = {
        "slo_id": "slo-1", "slo_name": "Pay", "service": "checkout", "operation": "POST /pay",
        "burn_rate": 14.4, "budget_remaining": 0.5,
        "burn_alerts": [{"severity": "page", "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 14.4, "short_burn_rate": 15.0, "threshold": 14.4}],
    }

    await _lost_then_recorded(agent, monkeypatch, lambda: agent._decide_burn_rate_alerts([budget]))


async def test_a_budget_warning_keeps_no_stamp_when_its_row_fails(monkeypatch):
    agent = _record_only(ErrorBudgetAgent())

    async def decide():
        await agent.decide(_yellow())  # 2 sustained cycles: a warning decided starts them over
        return _warnings(await agent.decide(_yellow()))

    await _lost_then_recorded(agent, monkeypatch, decide)


async def test_a_custom_rule_keeps_no_cooldown_when_its_row_fails(monkeypatch):
    agent = _record_only(CustomAgent({
        "agent_id": "custom-lost-row", "rules": [
            {"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05, "cooldown_minutes": 10},
        ],
    }))
    violation = {"rule_name": "errors", "service": "checkout", "operation": "POST /pay", "metric": "error_rate",
                 "value": 0.2, "threshold": 0.05, "condition": "gt", "severity": "high",
                 "action_type": "custom_alert", "cooldown_minutes": 10}

    await _lost_then_recorded(
        agent, monkeypatch, lambda: agent.decide({"violations": [violation], "llm_analysis": None}),
    )


# ---------------------------------------------------------------------------
# A custom agent's cooldown, per tenant
# ---------------------------------------------------------------------------


def _breach_analysis() -> dict:
    return {
        "violations": [{"rule_name": "errors", "service": "checkout", "operation": "POST /pay", "metric": "error_rate",
                        "value": 0.2, "threshold": 0.05, "condition": "gt", "severity": "high",
                        "action_type": "custom_alert", "cooldown_minutes": 10}],
        "llm_analysis": None,
    }


@pytest.mark.parametrize("policy", ["record-only", "auto-approve"])
async def test_one_tenants_cooldown_doesnt_hold_back_anothers(policy):
    """One agent object serves every tenant: an alert in one isn't an alert in another."""
    agent = _record_only(CustomAgent({
        "agent_id": "custom-tenants", "rules": [
            {"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05, "cooldown_minutes": 10},
        ],
    }))
    agent.config = AgentConfig(policy=policy)
    first = get_tenant_id()
    second = f"{first}_b"

    assert len(await agent.decide(_breach_analysis())) == 1
    assert await agent.decide(_breach_analysis()) == []  # its own cooldown holds

    set_tenant_id(second)
    try:
        agent.config = AgentConfig(policy=policy)
        assert len(await agent.decide(_breach_analysis())) == 1
        assert await agent.decide(_breach_analysis()) == []
    finally:
        set_tenant_id(first)

    assert await agent.decide(_breach_analysis()) == []


async def test_each_tenant_counts_its_own_fires():
    agent = CustomAgent({
        "agent_id": "custom-counts", "rules": [
            {"name": "errors", "metric": "error_rate", "condition": "gt", "threshold": 0.05, "cooldown_minutes": 10},
        ],
    })
    agent.config = AgentConfig(policy="auto-approve")
    first = get_tenant_id()
    await agent.decide(_breach_analysis())

    set_tenant_id(f"{first}_b")
    try:
        agent.config = AgentConfig(policy="auto-approve")
        assert agent._fire_counts == {}
    finally:
        set_tenant_id(first)

    assert agent._fire_counts == {"errors::checkout::POST /pay": 1}
