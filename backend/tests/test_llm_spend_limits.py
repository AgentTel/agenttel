"""What limits LLM spend, as the docs say it, is what the code does.

No token or cost budget is enforced: ``check_budget()`` has no caller, and the ``LLM_BUDGET_*``
settings limit nothing. What does limit the agents' calls is the switch in Settings → LLM, the
killswitch's pause, and the agents calling only when there is something to ask. The docs said
budgets were enforced, and a model router that picks a cheaper model, and described a log line the
code never writes. If a check here fails because a budget is now enforced, say so where the last two
tests look: the settings' comments, the usage tracker and the optimization endpoint, and the docs
(read only where they are in the checkout).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from agenttel_server.api.llm_usage import get_optimization_stats
from agenttel_server.config import settings
from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import get_provider_for_scope
from agenttel_server.platform.llm.killswitch import LLMDisabledError, LLMKillswitch

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "backend" / "agenttel_server"
DOCS = ROOT / "docs"


def _calls_and_reads() -> tuple[list[str], dict[str, list[str]]]:
    """Every call of check_budget, and every module reading each budget setting by its attribute."""
    calls: list[str] = []
    reads: dict[str, list[str]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        where = path.relative_to(PACKAGE).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name == "check_budget":
                    calls.append(where)
            elif isinstance(node, ast.Attribute) and node.attr.startswith("llm_budget_"):
                reads.setdefault(node.attr, []).append(where)
    return calls, reads


def test_nothing_enforces_a_token_budget():
    calls, reads = _calls_and_reads()

    assert calls == []
    assert reads == {
        "llm_budget_per_agent_hourly": ["platform/llm/usage_tracker.py"],
        "llm_budget_per_agent_daily": ["platform/llm/usage_tracker.py"],
    }


def test_the_agents_switch_stops_their_llm_calls(monkeypatch):
    monkeypatch.setattr(settings, "llm_background_agents_enabled", False)

    with pytest.raises(LLMDisabledError):
        get_provider_for_scope("background")


def test_the_killswitch_tries_again_after_five_minutes():
    assert LLMKillswitch.COOLDOWN_SECONDS == 300


def test_the_code_claims_no_budget_it_doesnt_keep():
    config = (PACKAGE / "config.py").read_text()

    assert "alert at 80% budget usage" not in config
    assert "which nothing enforces" in config
    assert "no token budget is enforced" in usage_tracker.__doc__
    assert "budget" not in get_optimization_stats.__doc__  # its stats hold none


@pytest.mark.skipif(not (DOCS / "guides").is_dir(), reason="the docs are not in this checkout")
def test_the_docs_say_what_limits_spend():
    architecture = (DOCS / "architecture" / "ai-model-integration.md").read_text()
    configuration = (DOCS / "guides" / "configuration.md").read_text()
    troubleshooting = (DOCS / "guides" / "troubleshooting.md").read_text()
    patterns = (DOCS / "internals" / "patterns.md").read_text()

    assert "### 5.9 What Limits LLM Spend\n\nNothing caps tokens or cost." in architecture
    assert "check_budget(agent_id)` is called before each LLM invocation" not in architecture
    assert "### What limits LLM spend\n\nNo setting caps tokens or cost" in configuration
    assert "ai-model-integration.md#59-what-limits-llm-spend" in configuration
    assert "LLM_BUDGET_" not in configuration
    assert "Token budget exceeded" not in troubleshooting  # a log line nothing writes
    # No model router: every call uses the one configured model.
    for doc in (architecture, patterns):
        assert "ModelRouter" not in doc and "model router" not in doc.lower() and "router.py" not in doc
    assert "A dedicated dashboard" not in architecture and "Optimization dashboard" not in architecture  # no page shows them
