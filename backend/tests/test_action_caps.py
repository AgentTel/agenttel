"""Caps per tenant on what an agent does or asks (AGENT_ACTION_CAPS, platform/policy.py).

At most so many actions of a type per (tenant, agent) in a sliding hour; past it, RATE_LIMITED, which
every path treats as denied. A refused action doesn't count; one that runs or asks does.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from ulid import ULID

from agenttel_server.config import Settings
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform import policy as policy_module
from agenttel_server.platform.policy import (
    PolicyDecision,
    PolicyEngine,
    TenantActionCaps,
    parse_action_caps,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _action(action_type: str, tenant_id: str = "t1", agent_id: str = "error-budget-agent") -> AgentAction:
    return AgentAction(
        id=str(ULID()), agent_id=agent_id, action_type=action_type, description="x", params={}, tenant_id=tenant_id,
    )


def _engine(caps: dict[str, int], clock: FakeClock | None = None) -> PolicyEngine:
    engine = PolicyEngine()
    engine.set_tenant_caps(TenantActionCaps(caps, clock=clock or FakeClock()))
    return engine


def test_parse():
    assert parse_action_caps("enforce_deployment_freeze=10, burn_rate_alert=60 ,") == {
        "enforce_deployment_freeze": 10, "burn_rate_alert": 60,
    }
    assert parse_action_caps("") == {}
    assert parse_action_caps("a=0,b=x,c=-1,=4,d=2") == {"d": 2}


def test_the_defaults_cap_freezes_and_warnings_but_not_pages():
    """The shipped defaults (backend/.env.example says the same). No page is capped: a shared outage raises a
    burn alert per service, and again for each channel still owed one (test_alerts_reach_every_channel.py)."""
    caps = parse_action_caps(Settings().agent_action_caps)
    assert caps == {"enforce_deployment_freeze": 10, "slo_risk_warning": 60, "budget_warning": 60}
    assert not {"burn_rate_alert", "custom_alert", "alert_oncall"} & set(caps)


def test_the_example_settings_say_the_defaults():
    from pathlib import Path

    example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    assert f"AGENT_ACTION_CAPS={Settings().agent_action_caps}\n" in example


def test_the_engine_starts_with_the_settings_caps():
    assert policy_module.policy_engine.tenant_caps is not None
    assert policy_module.policy_engine.tenant_caps.caps["enforce_deployment_freeze"] == 10


def test_past_the_cap_its_rate_limited_until_the_hour_slides_on():
    clock = FakeClock()
    engine = _engine({"enforce_deployment_freeze": 2}, clock)
    decisions = [engine.evaluate(_action("enforce_deployment_freeze"), "auto-approve") for _ in range(3)]
    assert decisions == [PolicyDecision.AUTO_APPROVE, PolicyDecision.AUTO_APPROVE, PolicyDecision.RATE_LIMITED]
    clock.now += 3599
    assert engine.evaluate(_action("enforce_deployment_freeze"), "auto-approve") == PolicyDecision.RATE_LIMITED
    clock.now += 1
    assert engine.evaluate(_action("enforce_deployment_freeze"), "auto-approve") == PolicyDecision.AUTO_APPROVE


def test_each_tenant_and_agent_has_its_own_count():
    engine = _engine({"custom_alert": 1})
    assert engine.evaluate(_action("custom_alert", "t1", "a"), "auto-approve") == PolicyDecision.AUTO_APPROVE
    assert engine.evaluate(_action("custom_alert", "t1", "a"), "auto-approve") == PolicyDecision.RATE_LIMITED
    assert engine.evaluate(_action("custom_alert", "t2", "a"), "auto-approve") == PolicyDecision.AUTO_APPROVE
    assert engine.evaluate(_action("custom_alert", "t1", "b"), "auto-approve") == PolicyDecision.AUTO_APPROVE


def test_an_ask_counts_and_a_refusal_doesnt():
    engine = _engine({"enforce_deployment_freeze": 1, "drop_data": 1})
    assert engine.evaluate(_action("enforce_deployment_freeze"), "require-approval") == PolicyDecision.REQUIRE_APPROVAL
    assert engine.evaluate(_action("enforce_deployment_freeze"), "require-approval") == PolicyDecision.RATE_LIMITED
    for _ in range(3):
        assert engine.evaluate(_action("drop_data"), "auto-approve") == PolicyDecision.DENY


def test_record_only_isnt_counted():
    engine = _engine({"enforce_deployment_freeze": 1})
    for _ in range(3):
        assert engine.evaluate(_action("enforce_deployment_freeze"), "record-only") == PolicyDecision.RECORD_ONLY
    assert engine.evaluate(_action("enforce_deployment_freeze"), "auto-approve") == PolicyDecision.AUTO_APPROVE


def test_a_type_with_no_cap_is_never_rate_limited_by_them():
    engine = _engine({"custom_alert": 1})
    assert all(
        engine.evaluate(_action("budget_warning"), "auto-approve") == PolicyDecision.AUTO_APPROVE for _ in range(100)
    )


def test_one_that_only_finishes_an_earlier_action_isnt_counted_again():
    """An alert sent again for a channel that missed it: a channel that stays down uses up no cap, and a full cap
    doesn't keep the alert from it."""
    engine = _engine({"budget_warning": 1})
    again = _action("budget_warning")
    again.finishes["checkout"] = datetime.now(timezone.utc)

    assert [engine.evaluate(again, "auto-approve") for _ in range(3)] == [PolicyDecision.AUTO_APPROVE] * 3
    assert engine.evaluate(_action("budget_warning"), "auto-approve") == PolicyDecision.AUTO_APPROVE
    assert engine.evaluate(_action("budget_warning"), "auto-approve") == PolicyDecision.RATE_LIMITED
    assert engine.evaluate(again, "auto-approve") == PolicyDecision.AUTO_APPROVE


@pytest.fixture
def plugin_caps(monkeypatch):
    """A clean slate of plugin lists and caps, and the engine's caps put back after."""
    for name in ("_plugin_safe", "_plugin_approval_required", "_plugin_follows_policy"):
        monkeypatch.setattr(policy_module, name, set())
    monkeypatch.setattr(policy_module, "_plugin_caps", {})
    monkeypatch.setattr(policy_module, "_caps_setting", policy_module._caps_setting)
    monkeypatch.setattr(policy_module.policy_engine, "_tenant_caps", policy_module.policy_engine.tenant_caps)


def test_a_plugin_registers_caps_with_its_lists(plugin_caps):
    policy_module.configure_tenant_caps("enforce_deployment_freeze=10")
    policy_module.register_action_policy(safe=["mute_it"], follows_policy=["page_it"], caps={"mute_it": 3, "page_it": 0})
    assert policy_module.policy_engine.tenant_caps.caps == {"enforce_deployment_freeze": 10, "mute_it": 3}


def test_the_setting_replaces_or_drops_a_plugins_cap(plugin_caps):
    policy_module.register_action_policy(safe=["mute_it", "hush_it"], caps={"mute_it": 3, "hush_it": 4})
    policy_module.configure_tenant_caps("mute_it=7,hush_it=0")
    assert policy_module.policy_engine.tenant_caps.caps == {"mute_it": 7}


def test_a_plugins_caps_outlast_the_setting_being_read_again(plugin_caps):
    policy_module.register_action_policy(safe=["mute_it"], caps={"mute_it": 3})
    policy_module.configure_tenant_caps("enforce_deployment_freeze=10")
    assert policy_module.policy_engine.tenant_caps.caps == {"enforce_deployment_freeze": 10, "mute_it": 3}


def test_an_empty_setting_sets_no_caps_at_all(plugin_caps):
    policy_module.register_action_policy(safe=["mute_it"], caps={"mute_it": 3})
    policy_module.configure_tenant_caps("")
    assert policy_module.policy_engine.tenant_caps is None


def test_registering_caps_keeps_the_counts_taken(plugin_caps):
    policy_module.configure_tenant_caps("enforce_deployment_freeze=1")
    caps = policy_module.policy_engine.tenant_caps
    caps.take("t1", "slo-agent", "enforce_deployment_freeze")
    policy_module.register_action_policy(safe=["mute_it"], caps={"mute_it": 3})
    assert policy_module.policy_engine.tenant_caps is caps
    assert caps.full("t1", "slo-agent", "enforce_deployment_freeze")


def test_a_plugin_cant_cap_a_type_it_doesnt_list(plugin_caps):
    with pytest.raises(ValueError, match="doesn't list: enforce_deployment_freeze"):
        policy_module.register_action_policy(safe=["mute_it"], caps={"enforce_deployment_freeze": 1})
    assert not policy_module._plugin_safe and not policy_module._plugin_caps


def test_the_core_names_only_its_own_types_in_its_caps():
    """The core's default caps name only types the core decides itself: a plugin registers its own."""
    core = policy_module.SAFE_ACTIONS | policy_module.APPROVAL_REQUIRED | policy_module.FOLLOWS_AGENT_POLICY
    assert set(parse_action_caps(Settings().agent_action_caps)) <= core
