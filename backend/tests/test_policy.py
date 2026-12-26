"""PolicyEngine tests — safe/approval/denied/overrides/defaults."""

from __future__ import annotations

from pathlib import Path

import pytest
from ulid import ULID

from agenttel_server.core.policy import (
    APPROVAL_REQUIRED,
    DENIED_ACTIONS,
    SAFE_ACTIONS,
    PolicyDecision,
    PolicyEngine,
)
from agenttel_server.models.agent import AgentAction
from agenttel_server.platform import policy as policy_module
from agenttel_server.platform.context import get_tenant_id


def _make_action(action_type: str) -> AgentAction:
    return AgentAction(
        id=str(ULID()),
        agent_id="test-agent",
        action_type=action_type,
        description=f"Test {action_type}",
        tenant_id=get_tenant_id(),
    )


# ---------------------------------------------------------------------------
# SAFE_ACTIONS → auto-approve
# ---------------------------------------------------------------------------


def test_safe_actions_are_auto_approved():
    engine = PolicyEngine()
    for action_type in SAFE_ACTIONS:
        action = _make_action(action_type)
        decision = engine.evaluate(action, "require-approval")
        assert decision == PolicyDecision.AUTO_APPROVE, (
            f"{action_type} should be auto-approved"
        )


def test_propose_slo_auto_approved():
    engine = PolicyEngine()
    action = _make_action("propose_slo")
    assert engine.evaluate(action, "require-approval") == PolicyDecision.AUTO_APPROVE


def test_burn_rate_alert_auto_approved():
    engine = PolicyEngine()
    action = _make_action("burn_rate_alert")
    assert engine.evaluate(action, "require-approval") == PolicyDecision.AUTO_APPROVE


# ---------------------------------------------------------------------------
# APPROVAL_REQUIRED → require-approval
# ---------------------------------------------------------------------------


def test_approval_required_actions():
    engine = PolicyEngine()
    for action_type in APPROVAL_REQUIRED:
        action = _make_action(action_type)
        decision = engine.evaluate(action, "auto-approve")
        assert decision == PolicyDecision.REQUIRE_APPROVAL, (
            f"{action_type} should require approval"
        )


def test_modify_config_requires_approval():
    engine = PolicyEngine()
    action = _make_action("modify_config")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.REQUIRE_APPROVAL


def test_delete_slo_requires_approval():
    engine = PolicyEngine()
    action = _make_action("delete_slo")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.REQUIRE_APPROVAL


# ---------------------------------------------------------------------------
# DENIED_ACTIONS → deny
# ---------------------------------------------------------------------------


def test_denied_actions_are_denied():
    engine = PolicyEngine()
    for action_type in DENIED_ACTIONS:
        action = _make_action(action_type)
        decision = engine.evaluate(action, "auto-approve")
        assert decision == PolicyDecision.DENY, (
            f"{action_type} should be denied"
        )


def test_delete_service_denied():
    engine = PolicyEngine()
    action = _make_action("delete_service")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.DENY


def test_drop_data_denied():
    engine = PolicyEngine()
    action = _make_action("drop_data")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.DENY


# ---------------------------------------------------------------------------
# Overrides
# ---------------------------------------------------------------------------


def test_override_auto_approve():
    engine = PolicyEngine()
    engine.set_override("modify_config", PolicyDecision.AUTO_APPROVE)
    action = _make_action("modify_config")
    assert engine.evaluate(action, "require-approval") == PolicyDecision.AUTO_APPROVE


def test_override_require_approval():
    engine = PolicyEngine()
    engine.set_override("open_ticket", PolicyDecision.REQUIRE_APPROVAL)
    action = _make_action("open_ticket")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.REQUIRE_APPROVAL


def test_override_does_not_override_denied():
    """Denied actions are checked BEFORE overrides in the hierarchy."""
    engine = PolicyEngine()
    # Even if we set an override, denied actions are checked first
    engine.set_override("delete_service", PolicyDecision.AUTO_APPROVE)
    action = _make_action("delete_service")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.DENY


# ---------------------------------------------------------------------------
# Agent default fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("agent_policy", ["auto-approve", "require-approval"])
def test_a_type_on_no_list_is_denied_whatever_the_agents_policy(agent_policy, caplog):
    """Deny by default: a tenant's auto-approve never runs a type nobody decided about, and the log says so."""
    engine = PolicyEngine()
    evaluation = engine.evaluate_full(_make_action("some_unknown_action"), agent_policy)
    assert evaluation.decision == PolicyDecision.DENY.value
    assert evaluation.reason == policy_module.UNREGISTERED_REASON
    assert "some_unknown_action" in caplog.text


def test_a_type_on_no_list_is_only_recorded_under_record_only():
    """Record-only runs nothing and asks nobody, whatever the type: its "would have" is written as for any other."""
    engine = PolicyEngine()
    assert engine.evaluate(_make_action("some_unknown_action"), "record-only") == PolicyDecision.RECORD_ONLY


@pytest.mark.parametrize(("agent_policy", "decision"), [
    ("auto-approve", PolicyDecision.AUTO_APPROVE), ("require-approval", PolicyDecision.REQUIRE_APPROVAL),
])
def test_a_type_that_follows_the_agents_policy_runs_or_asks_as_it_says(agent_policy, decision):
    engine = PolicyEngine()
    for action_type in policy_module.FOLLOWS_AGENT_POLICY:
        assert engine.evaluate(_make_action(action_type), agent_policy) == decision, action_type


def test_every_core_list_is_apart():
    """No type is on two lists: each is decided one way."""
    lists = [
        SAFE_ACTIONS, policy_module.APPROVAL_REQUIRED, policy_module.FOLLOWS_AGENT_POLICY, policy_module.DENIED_ACTIONS,
    ]
    for i, one in enumerate(lists):
        for other in lists[i + 1:]:
            assert not one & other


# ---------------------------------------------------------------------------
# Decision hierarchy verification
# ---------------------------------------------------------------------------


def test_deny_beats_override():
    """Deny list is checked before overrides."""
    engine = PolicyEngine()
    engine.set_override("drop_data", PolicyDecision.AUTO_APPROVE)
    action = _make_action("drop_data")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.DENY


def test_override_beats_safe_list():
    """Override is checked before the safe-actions list."""
    engine = PolicyEngine()
    engine.set_override("observe", PolicyDecision.REQUIRE_APPROVAL)
    action = _make_action("observe")
    assert engine.evaluate(action, "auto-approve") == PolicyDecision.REQUIRE_APPROVAL


def test_safe_list_beats_approval_required():
    """A type can't be in both safe and approval-required, but safe is checked first."""
    engine = PolicyEngine()
    # Verify the lists don't overlap
    assert SAFE_ACTIONS.isdisjoint(APPROVAL_REQUIRED)
    assert SAFE_ACTIONS.isdisjoint(DENIED_ACTIONS)
    assert APPROVAL_REQUIRED.isdisjoint(DENIED_ACTIONS)


# ---------------------------------------------------------------------------
# A plugin's own action types
# ---------------------------------------------------------------------------


@pytest.fixture
def plugin_lists(monkeypatch):
    monkeypatch.setattr(policy_module, "_plugin_safe", set())
    monkeypatch.setattr(policy_module, "_plugin_approval_required", set())
    monkeypatch.setattr(policy_module, "_plugin_follows_policy", set())


def test_a_plugin_declares_its_own_action_types(plugin_lists):
    engine = PolicyEngine()
    for action_type in ("open_ticket", "page_someone", "note_it"):
        assert engine.evaluate(_make_action(action_type), "auto-approve") == PolicyDecision.DENY

    policy_module.register_action_policy(
        safe=["page_someone"], approval_required=["open_ticket"], follows_policy=["note_it"],
    )

    assert engine.evaluate(_make_action("open_ticket"), "auto-approve") == PolicyDecision.REQUIRE_APPROVAL
    assert engine.evaluate(_make_action("page_someone"), "require-approval") == PolicyDecision.AUTO_APPROVE
    assert engine.evaluate(_make_action("note_it"), "auto-approve") == PolicyDecision.AUTO_APPROVE
    assert engine.evaluate(_make_action("note_it"), "require-approval") == PolicyDecision.REQUIRE_APPROVAL


@pytest.mark.parametrize("kwargs", [
    {"safe": ["create_slo"]},  # the core says a person decides
    {"safe": ["drop_data"]},  # the core says never
    {"approval_required": ["drop_data"]},
    {"approval_required": ["propose_slo"]},  # the core says it's safe
    {"safe": ["open_ticket"], "approval_required": ["open_ticket"]},
    {"follows_policy": ["create_slo"]},  # the core says a person decides
    {"safe": ["enforce_deployment_freeze"]},  # the core says the agent's policy decides
    {"follows_policy": ["drop_data"]},
    {"follows_policy": ["open_ticket"], "approval_required": ["open_ticket"]},
])
def test_a_plugin_cant_change_what_the_core_decides(plugin_lists, kwargs):
    with pytest.raises(ValueError, match="another way"):
        policy_module.register_action_policy(**kwargs)
    assert not policy_module._plugin_safe and not policy_module._plugin_approval_required
    assert not policy_module._plugin_follows_policy


def test_the_shared_lists_name_only_what_the_built_in_agents_raise():
    """What an installed plugin raises stays in its own register(ctx)."""
    package = Path(policy_module.__file__).parents[1]
    # The built-in agents', and the MCP endpoint's call to an external server's tool
    source = "\n".join(
        path.read_text() for folder in ("agents", "mcp") for path in package.joinpath(folder).rglob("*.py")
    )
    read_verbs = {"observe", "query", "analyze"}
    assert not {a for a in SAFE_ACTIONS - read_verbs if f'"{a}"' not in source}
    # Guard rails no built-in agent raises: they keep their approval for any agent that does
    guard_rails = {"modify_config", "delete_slo"}
    assert not {a for a in APPROVAL_REQUIRED - guard_rails if f'"{a}"' not in source}
    assert not {a for a in policy_module.FOLLOWS_AGENT_POLICY if f'"{a}"' not in source}
