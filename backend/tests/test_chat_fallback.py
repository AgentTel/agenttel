"""Chat without an LLM key answers from rules (#190)."""

from __future__ import annotations

from agenttel_server.api.chat import _fallback_response


def test_with_no_data_it_points_at_real_ingest_not_the_demo_endpoints():
    """The demo endpoints are off by default, so "POST /api/demo/seed" was a dead end."""
    reply = _fallback_response("how are my services doing?", "", [])

    assert "/api/demo" not in reply
    assert "http://localhost:4318" in reply
    assert "docker compose --profile demo up -d" in reply


def test_with_data_it_answers_from_it():
    reply = _fallback_response("what's the SLO status?", "checkout: 99.95% availability", ["slos"])

    assert "checkout: 99.95% availability" in reply
