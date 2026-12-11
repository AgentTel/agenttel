"""SLO proposals need a minimum sample; without a baseline they are provisional.

Rules in agents/slo/sample.py: under MIN_PROPOSAL_SPANS spans and no baseline →
no proposal; under 24 hours of data and no baseline → confidence ≤ 0.6 and the
``provisional`` flag (not a note in the reasoning); a baseline (server or SDK) →
unchanged. With no baseline an availability card also waits for a sample that
decides it (test_slo_proposal_sample_bound.py).
"""

from __future__ import annotations

import json

import pytest

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.sample import (
    MIN_PROPOSAL_SPANS,
    PROVISIONAL_MAX_CONFIDENCE,
    cap_provisional,
    span_sample,
)
from agenttel_server.platform.llm.base import LLMResponse

HEURISTIC_CONFIDENCE = 0.7  # what _heuristic_proposals assigns


def _op(name: str, **metrics: float) -> dict:
    """One operation as observe() reports it."""
    return {
        "service": "checkout", "operation": name, "tier": "standard",
        "error_rate": 0.002, "latency_p99_ms": 180.0, "throughput_rpm": 30.0,
        **metrics,
    }


@pytest.fixture
def heuristics_only(monkeypatch):
    def no_llm(scope):
        raise RuntimeError("no LLM in this test")

    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", no_llm)


async def _proposals(*entries: dict) -> list[dict]:
    reasoned = await SloAgent().reason({"services": list(entries), "budgets": []})
    return reasoned["proposals"]


# --- heuristic path -------------------------------------------------------------


async def test_ten_spans_and_no_baseline_gives_no_proposal(heuristics_only):
    assert await _proposals(_op("GET /new", computed_span_count=10.0)) == []


async def test_sixty_spans_and_no_baseline_is_provisional(heuristics_only):
    """Its latency card is provisional. Its availability waits: 60 spans can't say whether it's at the
    standard tier's 99.5% (test_slo_proposal_sample_bound.py)."""
    proposals = await _proposals(_op("GET /young", computed_span_count=60.0))
    assert {p["type"] for p in proposals} == {"latency"}
    for p in proposals:
        assert p["confidence"] <= PROVISIONAL_MAX_CONFIDENCE
        assert p["provisional"] is True
        assert "provisional" not in p["reasoning"].lower()  # a field now, not prose


async def test_a_server_baseline_leaves_proposals_unchanged_even_on_low_volume(heuristics_only):
    proposals = await _proposals(_op(
        "GET /steady", computed_span_count=10.0,
        baseline_error_rate=0.002, baseline_latency_p99_ms=170.0,
    ))
    assert {p["type"] for p in proposals} == {"availability", "latency"}
    for p in proposals:
        assert p["confidence"] == HEURISTIC_CONFIDENCE
        assert p["provisional"] is False
        assert "provisional" not in p["reasoning"].lower()


async def test_an_sdk_baseline_counts_as_history(heuristics_only):
    """SDK apps report baselines and throughput, never a server span count."""
    proposals = await _proposals(_op(
        "GET /sdk", throughput_rpm=2.0, baseline_error_rate=0.001, baseline_latency_p99_ms=150.0,
    ))
    assert proposals
    assert all(p["confidence"] == HEURISTIC_CONFIDENCE for p in proposals)


async def test_no_proposal_before_the_servers_first_count(heuristics_only):
    """Seconds after the first spans: high throughput, but no count yet."""
    assert await _proposals(_op("GET /just-started", throughput_rpm=600.0)) == []


async def test_with_streaming_off_throughput_estimates_the_sample(heuristics_only, monkeypatch):
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "slo_streaming_error_rate_enabled", False)
    assert await _proposals(_op("GET /quiet", throughput_rpm=5.0)) == []  # ~25 spans
    busy = await _proposals(_op("GET /busy", throughput_rpm=20.0))  # ~100 spans
    assert busy and all(p["confidence"] <= PROVISIONAL_MAX_CONFIDENCE for p in busy)


# --- LLM path -------------------------------------------------------------------


class _FakeLLM:
    """Returns a fixed proposal JSON and keeps the data it was sent."""

    def __init__(self, proposals: list[dict]) -> None:
        self._content = json.dumps({"proposals": proposals})
        self.sent: dict | None = None

    async def analyze(self, system_prompt, data, question, max_tokens=2048):
        self.sent = data
        return LLMResponse(content=self._content, model="fake", usage={})


async def test_llm_sees_the_flag_and_cannot_exceed_the_cap(monkeypatch):
    llm = _FakeLLM([{
        "service": "checkout", "operation": "GET /young", "type": "availability",
        "target": 0.995, "baseline": 0.998, "headroom_pct": 0.3,
        "reasoning": "Stable so far. This target is provisional; revisit it after a day of traffic.",
        "confidence": 0.9,
    }])
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda scope: llm)

    # 12 failures in 6,000 spans: enough to decide its availability, still under a day of data.
    (proposal,) = await _proposals(_op("GET /young", computed_span_count=6000.0))

    assert llm.sent["operations"][0]["provisional"] is True
    assert proposal["confidence"] == PROVISIONAL_MAX_CONFIDENCE
    assert proposal["provisional"] is True
    assert proposal["reasoning"] == "Stable so far."  # the model's note is dropped: the flag says it


# --- helpers --------------------------------------------------------------------


def test_span_sample_prefers_the_server_count(monkeypatch):
    from agenttel_server.config import settings

    assert span_sample({"computed_span_count": 12.0, "throughput_rpm": 1000.0}) == 12.0
    assert span_sample({"throughput_rpm": 10.0}) == 0  # count not in yet
    monkeypatch.setattr(settings, "slo_streaming_error_rate_enabled", False)
    assert span_sample({"throughput_rpm": 10.0}) == MIN_PROPOSAL_SPANS


def test_cap_provisional_keeps_a_lower_confidence_and_drops_the_note():
    proposals = [
        {"service": "s", "operation": "a", "confidence": 0.4,
         "reasoning": "Error rate 0.12% over 99.5% of hours. Provisional until tomorrow."},
        {"service": "s", "operation": "b", "confidence": 0.9, "reasoning": "Plenty of history."},
    ]
    capped = cap_provisional(proposals, {("s", "a")})
    assert capped[0] == {**proposals[0], "reasoning": "Error rate 0.12% over 99.5% of hours."}
    assert capped[1] == proposals[1]  # not provisional
