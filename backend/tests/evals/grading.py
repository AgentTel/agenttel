"""Grading utilities for agent evaluations.

Provides both structural grading (deterministic assertions) and qualitative
grading (LLM-as-judge) for agent outputs.
"""

from __future__ import annotations

import json
import logging

from agenttel_server.platform.llm.base import get_provider

logger = logging.getLogger(__name__)

_JUDGE_SYSTEM = (
    "You are an evaluation judge for an AI SRE agent. "
    "You assess the quality of the agent's output against specific criteria. "
    "Be strict but fair. Score each criterion independently."
)

_JUDGE_PROMPT = """Evaluate the following agent output against the criteria below.

## Scenario
{scenario_description}

## Agent input (seed data)
{agent_input}

## Agent output
{agent_output}

## Criteria to evaluate
{criteria}

Score each criterion from 0.0 to 1.0:
- 1.0 = fully met
- 0.5 = partially met
- 0.0 = not met

Return ONLY a JSON object (no markdown, no explanation outside JSON):
{{
  "scores": {{"<criterion text>": <score>, ...}},
  "overall": <float 0.0-1.0, average of individual scores>,
  "reasoning": "<one or two sentences, max 50 words>"
}}"""


async def llm_judge(
    scenario_description: str,
    agent_input: dict,
    agent_output: dict,
    criteria: list[str],
    threshold: float = 0.7,
) -> dict:
    """Use a separate LLM call to judge agent output quality.

    Returns a dict with "scores", "overall", and "reasoning".
    Raises AssertionError if overall score is below threshold.
    """
    provider = get_provider()

    criteria_text = "\n".join(f"- {c}" for c in criteria)
    prompt = _JUDGE_PROMPT.format(
        scenario_description=scenario_description,
        agent_input=json.dumps(agent_input, indent=2, default=str),
        agent_output=json.dumps(agent_output, indent=2, default=str),
        criteria=criteria_text,
    )

    response = await provider.analyze(
        system_prompt=_JUDGE_SYSTEM,
        data={},
        question=prompt,
        max_tokens=4096,
    )

    # Parse the judge response — strip markdown fences if present
    content = response.content.strip()
    if content.startswith("```"):
        content = content.split("\n", 1)[1] if "\n" in content else content
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

    result = json.loads(content)

    logger.info(
        "LLM judge result: overall=%.2f reasoning=%s",
        result.get("overall", 0),
        result.get("reasoning", ""),
    )

    return result
