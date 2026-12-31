"""A model's availability target on an error-rate baseline is held to the agent's own bound for it.

The heuristics propose the highest target on the agent's steps that leaves at least half the error
budget at the operation's normal error rate, never over its tier's ceiling (99.99% critical, 99.9%
standard, 99% background: ``benchmarks.half_budget_target``), and a target resting on a sample already
holds a model to the same ceiling (``sample.stands_on_the_steps``). On a baseline nothing held the model
but 99.99%: 99.95% stood on a standard-tier operation, and 99.99% on one that normally achieves 99.98%,
so a person could accept a target the operation's own normal spends the budget of. Nor did anything
hold it from below: a 50% target, or 95% on a critical-tier operation, stood, and would never burn.

    model's availability target, baseline error rate known (the SDK's, or the SLI's after a day)
        ├─ under the floor: the tier's lowest typical target, or where it's lower, the target that
        │    allows 3 times the normal error rate (two thirds of the budget left) ──▶ the heuristics'
        │    proposal, in their words, instead (``agent._model_floor``)
        ├─ at most min(tier ceiling, the target leaving half the budget) ──▶ the model's, as it wrote it
        └─ over it ──▶ lowered to it (``sample.baseline_bound``)
              ├─ its reasoning kept, less any sentence about the target it no longer proposes:
              │    stating it or its budget, a budget, downtime or headroom figure, or nines
              ├─ headroom from the normal; its industry comparison, about the old target, goes
              └─ every sentence is about it ──▶ the heuristics' proposal, in their words, instead
    no baseline: the sample's rules (test_slo_proposal_sample_bound.py), and the floor from the sample's
    95% upper bound; latency: unchanged
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo import sample
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.benchmarks import heuristic_availability_target
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloType
from agenttel_server.platform.llm.base import LLMResponse
from tests.sli_traffic import OPERATION, SERVICE, write_traffic

MODEL_SAID = "From the model."


class _Model:
    """Proposes these; any other question fails, so decide() submits them all."""

    def __init__(self, *proposals: dict) -> None:
        self.proposals = list(proposals)

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        if question != SLO_BUDGET_ANALYSIS_PROMPT:
            raise RuntimeError("decide() then submits them all")
        return LLMResponse(content=json.dumps({"proposals": self.proposals}), model="fake", usage={})


def _models(target: float, reasoning: str = MODEL_SAID, slo_type: str = "availability", **fields) -> dict:
    return {
        "service": SERVICE, "operation": OPERATION, "type": slo_type, "target": target,
        "baseline": 0.9998 if slo_type == "availability" else 100.0, "headroom_pct": 0.05,
        "reasoning": reasoning, "confidence": 0.8, **fields,
    }


def _operation(tier: str = "standard", baseline_error_rate: float | None = 0.0002, **extra) -> dict:
    """One operation as observe() reports it, with the SDK's baseline error rate."""
    return {
        "service": SERVICE, "operation": OPERATION, "tier": tier, "error_rate": 0.0002,
        "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0, "throughput_rpm": 600.0,
        "computed_span_count": 600.0,
        **({} if baseline_error_rate is None else {"baseline_error_rate": baseline_error_rate}), **extra,
    }


async def _proposals(monkeypatch, *models: dict, **operation) -> list[dict]:
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: _Model(*models))
    analysis = await SloAgent().reason({"services": [_operation(**operation)], "budgets": []})
    return analysis["proposals"]


def _availability(proposals: list[dict]) -> dict:
    [proposal] = [p for p in proposals if p["type"] == "availability"]
    return proposal


# --- the bound ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tier", "error_rate", "bound"), [
    ("standard", 0.0002, 0.999),  # the tier's ceiling
    ("critical", 0.0002, 0.9996),  # 1 - 2 x 0.02%, under the critical ceiling of 99.99%
    ("critical", 0.00023, 0.9995),  # 99.954%, rounded down: never less than half the budget left
    ("critical", 0.0, 0.9999),  # no errors: the ceiling, never 100%
    ("background", 0.0002, 0.99),
    ("standard", 0.003, 0.994),
    ("standard", 0.004, 0.992),
    ("standard", 0.008, 0.98),  # 98.4%, rounded down to a 0.5-point step
    ("standard", 0.06, 0.9),  # never under the 90% an SLO accepts
])
def test_the_bound_is_the_tier_ceiling_or_the_target_leaving_half_the_budget(tier, error_rate, bound):
    assert sample.baseline_bound(_operation(tier=tier, baseline_error_rate=error_rate)) == bound


def test_no_bound_without_a_baseline_error_rate():
    """A target resting on a sample has the sample's rules (sample.stands_on_the_steps, cap_to_sample)."""
    assert sample.baseline_bound(_operation(baseline_error_rate=None)) is None


# --- a new card ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tier", "models", "made"), [
    ("standard", 0.9995, 0.999),  # over the standard tier's ceiling
    ("standard", 0.999, 0.999),
    ("standard", 0.998, 0.998),  # within it: the model's own
    ("critical", 0.9999, 0.9996),  # over the 99.96% that leaves half the budget at the normal 0.02%
    ("critical", 0.9998, 0.9996),  # the normal itself would leave none of it
    ("critical", 0.9995, 0.9995),
])
async def test_a_models_target_on_an_sdk_baseline_is_held_to_the_bound(monkeypatch, tier, models, made):
    proposal = _availability(await _proposals(monkeypatch, _models(models), tier=tier))

    assert proposal["target"] == made
    assert proposal["reasoning"].startswith(MODEL_SAID)
    # Beside it, the agent's own on the same data, which the re-check holds it to until the data move.
    assert proposal["agent_target"] == heuristic_availability_target(0.0002, 0.0002, 0.0, tier)[0]
    assert proposal["baseline"] == pytest.approx(0.9998)
    if made != models:
        assert proposal["headroom_pct"] == round((0.9998 - made) / 0.9998 * 100, 1)


async def test_a_sentence_naming_the_old_target_goes_and_the_rest_stays(monkeypatch):
    reasoning = (
        "The SDK's baseline puts normal availability at 99.98%. A 99.95% target leaves room for deploys. "
        "Variance is low across the week."
    )
    proposal = _availability(await _proposals(
        monkeypatch, _models(0.9995, reasoning, industry_comparison="Target 99.95% is above industry typical."),
    ))

    assert proposal["target"] == 0.999
    assert proposal["reasoning"].startswith(
        "The SDK's baseline puts normal availability at 99.98%. Variance is low across the week.",
    )
    assert "99.95" not in proposal["reasoning"]
    assert "industry_comparison" not in proposal  # it was about 99.95%


@pytest.mark.parametrize("reasoning", ["Target 99.95% for this operation.", "A target of 0.9995 suits it."])
async def test_with_every_sentence_about_the_old_target_the_heuristics_card_takes_its_place(monkeypatch, reasoning):
    proposal = _availability(await _proposals(monkeypatch, _models(0.9995, reasoning)))

    assert proposal["target"] == 0.999
    assert proposal["reasoning"].startswith("Availability SLO based on normal error rate 0.02%")
    assert "99.95" not in proposal["reasoning"] and "0.9995" not in proposal["reasoning"]


@pytest.mark.parametrize("about_the_old_target", [
    "Propose a target of 99.95 for this route.",  # the target as a bare percentage
    "That is a 0.05% error budget.",  # its error budget
    "That allows 0.05% of requests to fail.",
    "Error budget: 21.6 minutes/month.",  # a downtime, as the prompt's example gives one
    "That is about 22 minutes a month.",
    "That allows about 4.4 hours of downtime a year.",
    "Allowed downtime is 21m 36s a month.",
    "It leaves 6% headroom.",  # a headroom
    "At the normal rate it leaves 60% of the budget.",  # what's left of its budget
    "Three and a half nines suit a checkout.",  # nines
])
def test_a_lowered_target_keeps_no_sentence_about_the_old_one(about_the_old_target):
    """What a sentence says of the old target's budget, downtime, headroom or nines is untrue of the
    target the card proposes: it goes too, not only a sentence stating the old target."""
    reasoning = f"Normal availability is 99.98%. {about_the_old_target} Variance is low across the week."

    held = sample.held_to_the_baseline(_models(0.9995, reasoning), _operation())

    assert held is not None and held["target"] == 0.999
    assert held["reasoning"] == "Normal availability is 99.98%. Variance is low across the week."


async def test_a_lowered_target_in_the_prompts_own_shape_keeps_only_what_is_still_true(monkeypatch):
    """The analysis prompt's example reasoning, for 99.95% on an operation at 99.98%: the target, its
    headroom and its budget's minutes go, and what the operation does stays."""
    reasoning = (
        "Checkout with 0.02% error rate. Baseline availability is 99.98%. Setting target at 99.95% gives "
        "0.03% headroom. Error budget: 21.6 minutes/month."
    )
    proposal = _availability(await _proposals(monkeypatch, _models(0.9995, reasoning)))

    assert proposal["target"] == 0.999
    assert proposal["reasoning"].startswith("Checkout with 0.02% error rate. Baseline availability is 99.98%.")
    assert "21.6" not in proposal["reasoning"] and "headroom" not in proposal["reasoning"]


async def test_latency_and_what_isnt_a_target_are_left_as_they_were(monkeypatch):
    proposals = await _proposals(monkeypatch, _models(1.5), _models(150.0, slo_type="latency"))

    assert _availability(proposals)["target"] == 1.5  # over 1 isn't a target: for Accept to refuse
    [latency] = [p for p in proposals if p["type"] == "latency"]
    assert latency["target"] == 150.0 and latency["reasoning"].startswith(MODEL_SAID)
    # Both the model's: the agent's own beside each, for the re-check.
    assert (_availability(proposals)["agent_target"], latency["agent_target"]) == (0.999, 110.0)


# --- the server's own baseline -------------------------------------------------------------------------


@pytest.mark.parametrize(("tier", "models", "made"), [("standard", 0.9995, 0.999), ("critical", 0.9999, 0.9996)])
async def test_the_servers_own_baseline_holds_the_model_as_the_sdks_does(
    heuristic_slo_agent, memory_telemetry_store, monkeypatch, tier, models, made,
):
    """No SDK: 30 clock hours of 10,000 requests with 2 failures give the operation the SLI's own normal
    of 0.02% (``_with_sli_normals``), and the bound is the same as with the SDK's."""
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: _Model(_models(models)))
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier=tier, first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.0002, "latency_p99_ms": 100.0, "throughput_rpm": 600.0, "computed_span_count": 600.0,
    })
    for hours in range(30):
        await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=10_000, errors=2, at=now - timedelta(hours=hours, minutes=1))

    await heuristic_slo_agent.run_cycle()

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.observed_baseline == pytest.approx(0.9998)
    assert card.proposed_target == made
    assert card.reasoning.startswith(MODEL_SAID)


# --- half the budget at the normal rate, and a floor ------------------------------------------------------


async def test_a_models_99_95_on_an_operation_at_0_3_percent_comes_down_to_the_target_leaving_half(monkeypatch):
    """0.3% failing as normal: 99.4% leaves half its 0.6% budget, so the model's 99.95% comes down to it,
    with the model's reasoning less its sentence about 99.95%. Before, it came down to the normal 99.7%,
    which that rate spends the whole budget of."""
    reasoning = (
        "The SDK's baseline puts normal availability at 99.70%. A 99.95% target leaves room for deploys. "
        "Variance is low across the week."
    )
    proposal = _availability(await _proposals(monkeypatch, _models(0.9995, reasoning), baseline_error_rate=0.003))

    assert proposal["target"] == 0.994
    assert proposal["reasoning"].startswith(
        "The SDK's baseline puts normal availability at 99.70%. Variance is low across the week.",
    )
    assert "99.95" not in proposal["reasoning"]
    assert proposal["agent_target"] == 0.994
    assert proposal["baseline"] == pytest.approx(0.997)
    assert proposal["headroom_pct"] == 0.3


async def test_at_0_3_percent_with_every_sentence_about_the_old_target_the_agents_card_takes_its_place(monkeypatch):
    proposal = _availability(await _proposals(
        monkeypatch, _models(0.9995, "Target 99.95% for this operation."), baseline_error_rate=0.003,
    ))

    assert proposal["target"] == 0.994
    assert proposal["reasoning"].startswith("Availability SLO based on normal error rate 0.30%")
    assert "agent_target" not in proposal  # the agent's own card


@pytest.mark.parametrize(("tier", "error_rate", "models", "own"), [
    ("standard", 0.003, 0.5, 0.994),  # under anything an SLO accepts
    ("critical", 0.003, 0.95, 0.994),  # under 99.1%, which allows 3 x 0.3%, under the tier's 99.9%
    ("critical", 0.0002, 0.95, 0.9996),  # under the critical tier's lowest typical target, 99.9%
    ("standard", 0.003, 0.9909, 0.994),  # just under 99.1%
    ("background", 0.0002, 0.949, 0.99),  # under the background tier's 95%
])
async def test_a_models_target_under_the_floor_gives_the_agents_own_proposal(
    monkeypatch, caplog, tier, error_rate, models, own,
):
    """Looser than the tier's range and than any target the agent would suggest for that rate, it would
    seldom spend its budget, and so never hold deploys: the agent's own proposal, its target and its
    words, is made instead, and the log says so as for any model target that can't stand."""
    caplog.set_level(logging.INFO, logger="agenttel_server.agents.slo.agent")
    proposal = _availability(await _proposals(
        monkeypatch, _models(models), tier=tier, baseline_error_rate=error_rate,
    ))

    assert proposal["target"] == own
    assert proposal["reasoning"].startswith(f"Availability SLO based on normal error rate {error_rate:.2%}")
    assert MODEL_SAID not in proposal["reasoning"]
    assert "agent_target" not in proposal
    assert any("can't stand as the agent's rules hold it" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("tier", "error_rate", "models"), [
    ("standard", 0.003, 0.991),  # at the floor: 3 x 0.3% allowed, two thirds of the budget left
    ("standard", 0.003, 0.992),
    ("standard", 0.003, 0.994),  # at the bound
    ("critical", 0.0002, 0.999),  # at the critical tier's lowest typical target
    ("background", 0.0002, 0.95),
])
async def test_a_models_target_between_the_floor_and_the_bound_is_the_models(monkeypatch, tier, error_rate, models):
    proposal = _availability(await _proposals(
        monkeypatch, _models(models), tier=tier, baseline_error_rate=error_rate,
    ))

    assert proposal["target"] == models
    assert proposal["reasoning"].startswith(MODEL_SAID)


def test_on_a_sample_a_models_target_under_the_floor_gives_the_agents_own():
    """No baseline, 10,000 requests with none failed, critical tier: at most 0.0451% fail, at 95%. The
    floor is 99.86%, which allows 3 times that, and the agent's own leaves half the budget at it: 99.9%.
    The model's 95%, on the agent's steps and under what the sample supports, stood."""
    entry = {
        **_operation(tier="critical", baseline_error_rate=None), "sli_requests": 10_000, "sli_errors": 0,
        "sli_error_rate": 0.0, "missing_types": ["availability"],
    }
    [proposal] = SloAgent()._on_the_steps([_models(0.95)], [entry])

    assert proposal["target"] == 0.999
    assert proposal["reasoning"].startswith("Availability SLO based on 0 failed of 10,000 requests")
    assert proposal.get("worded_by", "rules") == "rules"  # the heuristics' words, not the model's


@pytest.mark.parametrize(("models", "made"), [
    (0.993, 0.993),  # under 99.4%, which allows 3 times the measured 0.2%: over the floor all the same
    (0.992, 0.992),
    (0.9919, 0.9919),  # at the floor
    (0.991, 0.9946),  # under it: the agent's own
])
async def test_on_a_sample_the_floor_reads_the_upper_bound_not_the_measured_rate(monkeypatch, models, made):
    """No baseline, 100 failed of 50,000 requests, standard tier: 0.2% measured, at most 0.2674% at 95%.
    The floor is read from the rate the agent's own target rests on, the bound: 99.19%, which allows 3
    times it (99.198%, rounded down onto the steps). The agent's own leaves half the budget at it, 99.46%."""
    proposal = _availability(await _proposals(
        monkeypatch, _models(models), baseline_error_rate=None, error_rate=0.002,
        sli_requests=50_000, sli_errors=100, sli_error_rate=0.002,
    ))

    assert proposal["target"] == made
    if made == models:
        assert proposal["reasoning"].startswith(MODEL_SAID)
        assert proposal["agent_target"] == 0.9946
    else:
        assert proposal["reasoning"].startswith("Availability SLO based on 100 failed of 50,000 requests")
        assert "agent_target" not in proposal
