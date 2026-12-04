"""Each agent's prompts live in its own package, ``agents/<name>/prompts.py``, and nowhere else.

A copy elsewhere drifts from what the model is sent: there was an older copy of the SLO decision
prompt in a shared module that nothing imported.
"""

from __future__ import annotations

import re
from pathlib import Path

from agenttel_server.agents.slo import prompts as slo_prompts

PACKAGE = Path(__file__).resolve().parents[1] / "agenttel_server"


def test_the_only_prompt_modules_are_the_agents_own():
    found = sorted(path.relative_to(PACKAGE).as_posix() for path in PACKAGE.rglob("prompts.py"))

    assert [f for f in found if not re.fullmatch(r"agents/[a-z_]+/prompts\.py", f)] == []
    assert "agents/slo/prompts.py" in found


def test_the_slo_agent_reads_its_prompts_from_its_own_package():
    from agenttel_server.agents.slo import agent

    assert agent.SLO_DECISION_PROMPT is slo_prompts.SLO_DECISION_PROMPT
    assert agent.SLO_BUDGET_ANALYSIS_PROMPT is slo_prompts.SLO_BUDGET_ANALYSIS_PROMPT
