"""Numbers in the SLO agent's reasoning read as people write them.

The text is shown as it is on Home, the SLO pages and the audit log, so raw
floats ("P99=658.6329136143916ms") and sub-millisecond values rounded to "0ms"
reached users unchanged.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent, _target_for_baseline
from agenttel_server.agents.slo.baselines import analyze_baseline_shifts
from agenttel_server.agents.slo.formatting import format_ms, format_pct, format_slo_target

TOO_PRECISE = re.compile(r"\d+\.\d{4,}")  # more than 3 decimal places
ZERO_MS = re.compile(r"(?<![\d.])0 ?ms")

OPERATIONS = [
    pytest.param({"error_rate": 0.0012345678, "latency_p99_ms": 658.6329136143916}, id="ordinary"),
    pytest.param(
        {
            "error_rate": 0.000123456,
            "baseline_error_rate": 0.0000987654,
            "latency_p99_ms": 0.29817034202517106,
            "baseline_latency_p99_ms": 0.29817034202517106,
        },
        id="sub-millisecond",
    ),
    pytest.param(
        {"error_rate": 0.031234567, "baseline_error_rate": 0.0123456789, "latency_p99_ms": 1234.56789},
        id="degraded",
    ),
]


@pytest.mark.parametrize("tier", ["critical", "standard", "background"])
@pytest.mark.parametrize("metrics", OPERATIONS)
def test_proposal_reasoning_has_no_raw_floats(metrics, tier):
    entry = {"service": "svc", "operation": "GET /x", "tier": tier, **metrics}
    proposals = SloAgent()._heuristic_proposals([entry])
    assert proposals
    for proposal in proposals:
        for text in (proposal["reasoning"], proposal["industry_comparison"]):
            assert not TOO_PRECISE.search(text), text
            assert not ZERO_MS.search(text), text


def test_a_sub_millisecond_target_never_reads_zero_ms():
    entry = {"service": "svc", "operation": "GET /x", "tier": "standard", "latency_p99_ms": 0.33}
    [latency] = [p for p in SloAgent()._heuristic_proposals([entry]) if p["type"] == "latency"]
    assert latency["target"] > 0
    assert not ZERO_MS.search(latency["reasoning"])
    # A suggested tighter target for a sub-millisecond baseline isn't 0 either.
    assert _target_for_baseline("latency", 0.33) > 0


def test_baseline_shift_reasoning_is_in_units():
    now = datetime.now(timezone.utc)

    def reading(hours_ago: float, error_rate: float, p99: float) -> dict:
        ts = (now - timedelta(hours=hours_ago)).isoformat()
        return {"timestamp": ts, "error_rate": error_rate, "latency_p99_ms": p99}

    history = [reading(24 * 10 + h, 0.0123456789, 412.3456789) for h in range(6)]
    history += [reading(24 * 2 + h, 0.00456789, 210.987654) for h in range(6)]
    shifts = analyze_baseline_shifts({("svc", "GET /x"): history}, now=now)
    assert {s["metric"] for s in shifts} == {"error_rate", "latency_p99_ms"}
    for shift in shifts:
        assert not TOO_PRECISE.search(shift["reasoning"]), shift["reasoning"]
    by_metric = {s["metric"]: s["reasoning"] for s in shifts}
    assert "(from 1.23% to 0.46%)" in by_metric["error_rate"]
    assert "(from 412 ms to 211 ms)" in by_metric["latency_p99_ms"]


@pytest.mark.parametrize(("value", "expected"), [
    (658.6329136143916, "659 ms"),
    (12.4, "12 ms"),
    (1.27, "1.3 ms"),
    (0.33, "0.33 ms"),
    (0.001, "<0.01 ms"),
    (0, "0 ms"),
])
def test_format_ms(value, expected):
    assert format_ms(value) == expected


@pytest.mark.parametrize(("value", "expected"), [
    (0.0012345678, "0.12%"),
    (0.999, "99.90%"),
    (0.9995, "99.95%"),
    (0.99999, "99.999%"),
    (0.00001, "<0.01%"),
    (0.0, "0.00%"),
])
def test_format_pct(value, expected):
    assert format_pct(value) == expected


def test_format_slo_target_uses_the_slo_unit():
    assert format_slo_target("availability", 0.999) == "99.90%"
    assert format_slo_target("latency", 250.0) == "250 ms"


# --- every proposal reasoning, whoever wrote it ----------------------------------------------------


class _RawFloatLLM:
    """A model that pastes raw floats into its reasoning."""

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        import json

        from agenttel_server.platform.llm.base import LLMResponse

        return LLMResponse(content=json.dumps({"proposals": [{
            "service": "svc", "operation": "GET /x", "type": "latency",
            "target": 890.0, "baseline": 658.6329136143916, "headroom_pct": 35.12345678,
            "reasoning": (
                "P99=658.6329136143916ms against 0.29817034202517106 ms elsewhere; "
                "error rate 2.1100000001% (ratio 0.0211000001). Target 890 ms."
            ),
            "confidence": 0.8,
        }]}), model="fake", usage={})


async def test_no_proposal_reasoning_has_more_than_three_decimals(monkeypatch):
    """Through reason(), for the LLM's proposals and the heuristics' alike."""
    from agenttel_server.agents.slo import agent as slo_agent_module

    entries = [
        {"service": "svc", "operation": "GET /x", "tier": tier, "computed_span_count": 600.0,
         "throughput_rpm": 60.0, **metrics.values[0]}
        for tier in ("critical", "standard", "background") for metrics in OPERATIONS
    ]
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda scope: _RawFloatLLM())
    llm_written = (await SloAgent().reason({"services": entries[:1], "budgets": []}))["proposals"]

    def no_llm(scope):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)
    heuristic = []
    for entry in entries:
        heuristic += (await SloAgent().reason({"services": [entry], "budgets": []}))["proposals"]

    assert llm_written and heuristic
    for proposal in llm_written + heuristic:
        assert not TOO_PRECISE.search(proposal["reasoning"]), proposal["reasoning"]
        assert not ZERO_MS.search(proposal["reasoning"]), proposal["reasoning"]
    assert "P99=659 ms" in llm_written[0]["reasoning"]
    assert "2.11%" in llm_written[0]["reasoning"]


@pytest.mark.parametrize(("text", "expected"), [
    ("P99=658.6329136143916ms", "P99=659 ms"),
    ("p99 0.29817034202517106 ms", "p99 0.30 ms"),
    ("availability 97.891234%", "availability 97.89%"),
    ("ratio 0.0211000001", "ratio 0.021"),
    ("burn 12.3456789x", "burn 12.35x"),
    ("Target 99.95% and 250 ms, version 1.2.3456.", "Target 99.95% and 250 ms, version 1.2.3456."),
])
def test_tidy_numbers(text, expected):
    from agenttel_server.agents.slo.formatting import tidy_numbers

    assert tidy_numbers(text) == expected
