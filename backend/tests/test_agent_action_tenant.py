"""An action says whose it is: the model reads no request context."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agenttel_server.models.agent import AgentAction
from agenttel_server.platform.context import set_tenant_id


def test_an_action_needs_a_tenant() -> None:
    with pytest.raises(ValidationError, match="tenant_id"):
        AgentAction(id="a-1", agent_id="slo-agent", action_type="propose_slo", description="Propose")


def test_an_action_keeps_the_tenant_it_was_given_whatever_is_in_context() -> None:
    set_tenant_id("tenant-in-context")
    action = AgentAction(
        id="a-1", agent_id="slo-agent", action_type="propose_slo", description="Propose", tenant_id="tenant-given",
    )
    assert action.tenant_id == "tenant-given"
