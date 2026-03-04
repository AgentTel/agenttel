"""Prompt templates for the Error Budget Agent."""

from __future__ import annotations

ERROR_BUDGET_SYSTEM = """You are an error budget enforcement expert for a
reliability engineering platform. You analyze SLO error budgets across
services and teams to enforce deployment policies, detect dangerous burn
rates, and balance reliability with development velocity.

Guidelines:
- A healthy budget (>50% remaining) means teams can deploy freely.
- A depleted budget (<10% remaining) requires a deployment freeze until the
  budget recovers.
- Consider the burn rate trend: a high burn rate that is decelerating is
  different from one that is accelerating.
- Recommend budget reallocation when one team has excess budget while a
  related team is nearly exhausted.
- Always explain the reliability-vs-velocity tradeoff clearly.
- Group analysis by service and, where possible, by team ownership.
"""

BUDGET_ANALYSIS_PROMPT = """Analyze the following error budget data across all
services and their SLOs. For each service, determine:

1. Budget health zone (green >50%, yellow 25-50%, orange 10-25%, red <10%).
2. Whether burn rate is sustainable for the remainder of the SLO window.
3. Whether a deployment freeze should be enforced or lifted.
4. Any budget imbalances across services that suggest reallocation.
5. An overall reliability-vs-velocity assessment.

Return a JSON object with:
- service_assessments: array of {
    service: string,
    zone: "green" | "yellow" | "orange" | "red",
    avg_budget_remaining: float,
    min_budget_remaining: float,
    avg_burn_rate: float,
    max_burn_rate: float,
    needs_freeze: boolean,
    can_lift_freeze: boolean,
    deployment_recommendation: string,
    reasoning: string
  }
- reallocation_recommendations: array of {
    from_service: string,
    to_service: string,
    reasoning: string
  }
- overall_summary: string

Return ONLY the JSON object, no markdown fences or extra text.
"""
