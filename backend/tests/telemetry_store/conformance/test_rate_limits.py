"""An action past its cap doesn't run: the gate answers denied, with one audit row, and nothing it does happens."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection

import pytest

from agenttel_server.models.agent import AgentAction
from agenttel_server.platform import policy
from agenttel_server.platform.policy import TenantActionCaps, policy_engine
from tests.kit.receivers import add_channel
from tests.telemetry_store.conformance.fake_plugin import BURNING
from tests.telemetry_store.conformance.plugins import ACTS_ON_AN_OUTAGE, EVERY_PLUGIN, load_fake
from tests.telemetry_store.conformance.traffic import outage, play
from tests.telemetry_store.conformance.trial import Trial


def every_action_type() -> Collection[str]:
    return (
        policy.SAFE_ACTIONS | policy.APPROVAL_REQUIRED | policy.FOLLOWS_AGENT_POLICY
        | policy._plugin_safe | policy._plugin_approval_required | policy._plugin_follows_policy
    )


async def check_an_action_past_its_cap_never_runs(trial: Trial, tenant_id: str, monkeypatch) -> None:
    caps = TenantActionCaps(dict.fromkeys(every_action_type(), 1))
    monkeypatch.setattr(policy_engine, "_tenant_caps", caps)
    ran: list[str] = []
    for agent in trial.agents:
        for action_type in caps.caps:
            caps.take(tenant_id, agent.id, action_type)

        async def execute(action: AgentAction) -> AgentAction:
            ran.append(action.action_type)
            return action

        monkeypatch.setattr(agent, "execute", execute)
    await add_channel("webhook")

    await trial.turns()

    decided = Counter(action.action_type for action in trial.actions)
    assert decided or trial.plugin.name not in ACTS_ON_AN_OUTAGE
    assert {action.status for action in trial.actions} <= {"denied"}, "an action past its cap wasn't denied"
    assert Counter(row.action_type for row in await trial.rows()) == decided, "not one row for each"
    assert {row.status for row in await trial.rows()} <= {"denied"}
    assert ran == [] and trial.receivers.tried == [] and await trial.alerts() == [], "an action past its cap ran"


@pytest.mark.parametrize("plugin", EVERY_PLUGIN, indirect=True)
async def test_an_action_past_its_cap_never_runs(memory_telemetry_store, now, isolated_test_tenant, trial, plugin, monkeypatch):
    await play(memory_telemetry_store, outage(now, isolated_test_tenant))
    await check_an_action_past_its_cap_never_runs(trial(plugin), isolated_test_tenant, monkeypatch)


@pytest.mark.parametrize("broken", ["runs_outside_the_gate"], indirect=True)
async def test_a_plugin_that_runs_an_action_outside_the_gate_is_caught(
    memory_telemetry_store, now, isolated_test_tenant, trial, broken, monkeypatch,
):
    await play(memory_telemetry_store, outage(now, isolated_test_tenant))
    with pytest.raises(AssertionError, match="an action past its cap wasn't denied"):
        await check_an_action_past_its_cap_never_runs(trial(broken), isolated_test_tenant, monkeypatch)


def test_what_a_fake_plugin_sets_in_the_policy_goes_with_its_test(monkeypatch):
    """Its action types and its caps, the engine's too: a copy with a cap leaves none behind for the next test."""
    monkeypatch.setattr(policy, "_caps_setting", "some_other_action=3")
    monkeypatch.setattr(policy_engine, "_tenant_caps", None)
    before = dict(policy._plugin_caps), set(policy._plugin_safe)
    with pytest.MonkeyPatch.context() as patched:
        load_fake(patched, "register_with_a_cap")
        assert policy._plugin_caps[BURNING] == 5 and policy_engine.tenant_caps.caps[BURNING] == 5
    assert (dict(policy._plugin_caps), set(policy._plugin_safe)) == before
    assert policy_engine.tenant_caps is None
