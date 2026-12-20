"""Which services a custom agent watches: its ``target_services`` are names or glob patterns."""

from __future__ import annotations

import pytest

from agenttel_server.agents.custom.agent import _matches_pattern


@pytest.mark.parametrize(("service", "patterns", "watched"), [
    ("payment-api", ["payment-*"], True),
    ("checkout", ["payment-*"], False),
    ("web [eu]", ["web [eu]"], True),  # its own name, which as a pattern matches "web e" instead
    ("web [us]", ["web [eu]"], False),
])
def test_a_service_is_watched_by_its_name_or_a_pattern(service: str, patterns: list[str], watched: bool):
    assert _matches_pattern(service, patterns) is watched
