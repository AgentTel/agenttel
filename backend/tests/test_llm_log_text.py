"""A provider's text stays out of the log: an agent falling back, a batch, and any trace of the raised error."""

from __future__ import annotations

import logging
import time
import traceback
from unittest.mock import AsyncMock

import pytest

from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.base import log_llm_fallback, redact_llm_key
from agenttel_server.platform.llm.batch import BatchAnalyzer
from agenttel_server.platform.llm.killswitch import LLMDisabledError
from agenttel_server.platform.llm.resilience import (
    ResilienceConfig,
    ResilientLLMProvider,
    classify_llm_error,
)

PROVIDER_TEXT = "PROVIDERTEXTMARK Incorrect API key provided: custom...6789 request_id=req_1"


class _ProviderError(Exception):
    status_code = 401


def _fast() -> ResilienceConfig:
    return ResilienceConfig(max_retries=1, base_delay=0.001, max_delay=0.01, timeout_seconds=5.0)


def _printed(caplog) -> str:
    """Everything a handler would write, traces included."""
    parts = [caplog.text]
    for record in caplog.records:
        if record.exc_info:
            parts.append("".join(traceback.format_exception(*record.exc_info)))
    return "\n".join(parts)


async def _raised() -> Exception:
    provider = AsyncMock()
    provider.complete = AsyncMock(side_effect=_ProviderError(PROVIDER_TEXT))
    with pytest.raises(RuntimeError) as raised:
        await ResilientLLMProvider(provider, config=_fast(), generation=llm_base.get_provider_generation()).complete("s", "u")
    return raised.value


async def test_an_agent_falling_back_logs_the_cause_type_and_status_only(caplog):
    exc = await _raised()
    with caplog.at_level(logging.DEBUG, logger="tests.fallback"):
        log_llm_fallback(logging.getLogger("tests.fallback"), "LLM analysis failed", exc)
    assert "PROVIDERTEXTMARK" not in _printed(caplog)
    assert "LLM analysis failed: _ProviderError (401)" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_a_raw_provider_error_logs_only_its_type_too(caplog):
    with caplog.at_level(logging.DEBUG, logger="tests.fallback"):
        log_llm_fallback(logging.getLogger("tests.fallback"), "LLM analysis failed", _ProviderError(PROVIDER_TEXT))
    assert "PROVIDERTEXTMARK" not in _printed(caplog)
    assert "_ProviderError (401)" in caplog.text


async def test_a_trace_of_the_raised_error_holds_no_provider_text():
    """Other code logs what it catches with exc_info: the chain isn't printed at all."""
    exc = await _raised()
    assert "PROVIDERTEXTMARK" not in "".join(traceback.format_exception(exc))


async def test_the_reason_can_still_be_read_from_the_raised_error():
    assert classify_llm_error(await _raised())[0] == "invalid_key"


def test_an_llm_thats_off_still_logs_at_debug(caplog):
    with caplog.at_level(logging.DEBUG, logger="tests.fallback"):
        log_llm_fallback(logging.getLogger("tests.fallback"), "fell back", LLMDisabledError("The provider rejected the API key"))
    assert caplog.records[0].levelno == logging.DEBUG


async def test_a_batch_logs_and_keeps_no_provider_text(monkeypatch, caplog):
    provider = AsyncMock()
    provider.analyze = AsyncMock(side_effect=_ProviderError(PROVIDER_TEXT))
    monkeypatch.setattr(llm_base, "get_provider", lambda: provider)
    batch = BatchAnalyzer()
    request_id = await batch.submit(agent_id="a", system_prompt="s", data={}, question="q")
    with caplog.at_level(logging.DEBUG):
        await batch.process_pending()
    request = await batch.get_result(request_id)
    assert request.status == "failed"
    assert "PROVIDERTEXTMARK" not in _printed(caplog)
    assert "PROVIDERTEXTMARK" not in (request.result or "")
    assert "_ProviderError (401)" in caplog.text


@pytest.mark.parametrize("text", [
    "Incorrect API key provided: custom...6789.",
    "key custom...6789 is bad",
    "key cust......6789 is bad",
    "key custom…6789 is bad",
    "key 'abcdefgh...wxyz'",
    "key=abcdefgh...wxyz,",
])
def test_a_key_shown_with_dots_doesnt_survive(text):
    redacted = redact_llm_key(text)
    assert "6789" not in redacted and "wxyz" not in redacted
    assert "abcdefgh" not in redacted and "custom" not in redacted and "cust." not in redacted


def test_plain_words_stay():
    assert redact_llm_key("couldn't reach ollama on port 11434") == "couldn't reach ollama on port 11434"


@pytest.mark.parametrize("body", ["." * 2_000_000, "a." * 1_000_000, "…" * 1_000_000, "a" * 2_000_000, "a..." * 500_000], ids=lambda body: body[:4])
def test_the_pattern_cant_run_away_on_a_long_body(body):
    started = time.perf_counter()
    redact_llm_key(body)
    assert time.perf_counter() - started < 5
