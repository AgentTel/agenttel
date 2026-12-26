"""The external servers' tests are about the protocol, the session and the addresses: a call there runs as it
would under a server policy of auto-approve. What the action gate decides for a call is tested in
test_external_gate.py."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def external_calls_run(monkeypatch, request):
    if request.node.module.__name__.endswith("test_external_gate"):
        return

    from agenttel_server.mcp.external_agent import ServerPolicy

    async def auto_approve(server):
        return ServerPolicy("auto-approve")

    monkeypatch.setattr("agenttel_server.mcp.external_agent.server_settings", auto_approve)
