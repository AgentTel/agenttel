"""How much data an operation needs before the SLO agent proposes an SLO for it.

    baseline? ──yes──▶ propose as usual (a server median-of-hourly baseline needs
       │                24 hours of data; an SDK baseline counts as history too)
       no
       │
    spans in the window ≥ MIN_PROPOSAL_SPANS? ──no──▶ no proposal yet
       │
      yes
       ▼
    propose, provisional: confidence ≤ PROVISIONAL_MAX_CONFIDENCE and the
    reasoning says the target rests on under a day of data

"The window" is the streaming aggregator's: the server counts spans over its last
AGGREGATE_WINDOW_BUCKETS minutes (``computed_span_count``). Until its first count
arrives (under a minute after the first spans) the sample is 0: throughput
estimated from a few seconds of arrivals would let a proposal through on almost
no data. Only with streaming error rates off, so that no count ever comes, does
throughput × the same window stand in for it.
"""

from __future__ import annotations

from collections.abc import Mapping

from agenttel_server.config import settings
from agenttel_server.platform.telemetry.sketch_aggregator import AGGREGATE_WINDOW_BUCKETS

MIN_PROPOSAL_SPANS = 50
PROVISIONAL_MAX_CONFIDENCE = 0.6
PROVISIONAL_NOTE = (
    "Provisional: under 24 hours of data, so this target rests on a short sample. "
    "Revisit it after a day of traffic."
)


def span_sample(entry: Mapping[str, object]) -> float:
    """Spans behind the operation's current numbers."""
    count = entry.get("computed_span_count")
    if count is not None:
        return float(count)  # type: ignore[arg-type]
    if settings.slo_streaming_error_rate_enabled:
        return 0.0  # the server's first count is on its way
    return float(entry.get("throughput_rpm", 0) or 0) * AGGREGATE_WINDOW_BUCKETS  # type: ignore[arg-type]


def has_history(entry: Mapping[str, object]) -> bool:
    """True when a baseline exists (server-computed or from the AgentTel SDK)."""
    return entry.get("baseline_error_rate") is not None or entry.get("baseline_latency_p99_ms") is not None


def ready_for_proposal(entry: Mapping[str, object]) -> bool:
    return has_history(entry) or span_sample(entry) >= MIN_PROPOSAL_SPANS


def cap_provisional(
    proposals: list[dict[str, object]], provisional: set[tuple[str, str]],
) -> list[dict[str, object]]:
    """Cap confidence and add the provisional note for operations without history.

    Applied to every proposal, whether the LLM or the heuristics wrote it, so the
    rule holds even when a model ignores the prompt.
    """
    capped: list[dict[str, object]] = []
    for proposal in proposals:
        if (proposal.get("service"), proposal.get("operation")) not in provisional:
            capped.append(proposal)
            continue
        confidence = float(proposal.get("confidence", PROVISIONAL_MAX_CONFIDENCE))  # type: ignore[arg-type]
        reasoning = str(proposal.get("reasoning", "")).strip()
        if "provisional" not in reasoning.lower():
            reasoning = f"{reasoning} {PROVISIONAL_NOTE}".strip()
        capped.append({
            **proposal,
            "confidence": min(confidence, PROVISIONAL_MAX_CONFIDENCE),
            "reasoning": reasoning,
        })
    return capped
