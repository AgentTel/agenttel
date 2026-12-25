"""What limits LLM spend, as the docs say it, is what the code does.

Each agent's background calls count against its token budget, ``LLM_BUDGET_PER_AGENT_HOURLY`` and
``_DAILY``: ``get_provider_for_scope("background")`` calls ``check_budget()``, and nothing else does.
Chat has the same budgets for each tenant, checked by ``chat_budget_left()`` in api/chat.py alone.
Nothing caps cost. What else limits the agents' calls is the switch in Settings → LLM, record-only,
the killswitch's pause, and the agents calling only when there is something to ask. The docs once
said budgets were enforced when nothing checked them, and a model router that picks a cheaper model,
and described a log line the code never writes. If a check here fails because what limits spend
changed, say so where the last two tests look: the settings' comments, the usage tracker and the
optimization endpoint, and the docs (read only where they are in the checkout).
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
    """Every call of check_budget or chat_budget_left, and every module reading each budget setting by its attribute."""
    calls: list[str] = []
    reads: dict[str, list[str]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        where = path.relative_to(PACKAGE).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if name in ("check_budget", "chat_budget_left"):
                    calls.append(f"{where}:{name}")
            elif isinstance(node, ast.Attribute) and node.attr.startswith("llm_budget_"):
                reads.setdefault(node.attr, []).append(where)
    return calls, reads


def test_only_background_calls_check_a_token_budget():
    calls, reads = _calls_and_reads()

    assert calls == [
        "api/chat.py:chat_budget_left",  # before a chat answer from the model
        "platform/llm/base.py:check_budget",  # get_provider_for_scope("background")
    ]
    # Read by the agents' check and chat's, both in the usage tracker
    assert {setting: set(modules) for setting, modules in reads.items()} == {
        "llm_budget_per_agent_hourly": {"platform/llm/usage_tracker.py"},
        "llm_budget_per_agent_daily": {"platform/llm/usage_tracker.py"},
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
    assert "which nothing enforces" not in config
    assert "checked before\n    # each call (usage_tracker.check_budget())" in config
    assert "Nothing reads the alert threshold." in config
    assert "before\nevery background call (get_provider_for_scope)" in usage_tracker.__doc__
    assert "budget" not in get_optimization_stats.__doc__  # its stats hold none
    # The defaults the docs, the changelog and .env.example give.
    fields = type(settings).model_fields
    assert (fields["llm_budget_per_agent_hourly"].default, fields["llm_budget_per_agent_daily"].default) == (50_000, 500_000)
    assert "# LLM_BUDGET_PER_AGENT_HOURLY=50000\n# LLM_BUDGET_PER_AGENT_DAILY=500000\n" in (ROOT / "backend" / ".env.example").read_text()


@pytest.mark.skipif(not (DOCS / "guides").is_dir(), reason="the docs are not in this checkout")
def test_the_docs_say_what_limits_spend():
    architecture = (DOCS / "architecture" / "ai-model-integration.md").read_text()
    configuration = (DOCS / "guides" / "configuration.md").read_text()
    troubleshooting = (DOCS / "guides" / "troubleshooting.md").read_text()
    patterns = (DOCS / "internals" / "patterns.md").read_text()

    assert "### 5.9 What Limits LLM Spend\n\nEach agent's background calls count against a token budget" in architecture
    assert "Nothing caps cost, `LLM_BUDGET_ALERT_THRESHOLD` is read by nothing" in architecture
    assert "check_budget(agent_id)` is called before each LLM invocation" not in architecture
    assert "### What limits LLM spend\n\n| Variable |" in configuration
    assert "| `LLM_BUDGET_PER_AGENT_HOURLY` | int | `50000` |" in configuration
    assert "| `LLM_BUDGET_PER_AGENT_DAILY` | int | `500000` |" in configuration
    assert "No setting caps cost." in configuration
    assert "ai-model-integration.md#59-what-limits-llm-spend" in configuration
    assert "LLM_BUDGET_ALERT_THRESHOLD" not in configuration  # it limits nothing
    assert "Token budget exceeded" not in troubleshooting  # a log line nothing writes
    # No model router: every call uses the one configured model.
    for doc in (architecture, patterns):
        assert "ModelRouter" not in doc and "model router" not in doc.lower() and "router.py" not in doc
    assert "A dedicated dashboard" not in architecture and "Optimization dashboard" not in architecture  # no page shows them
