"""The LLM status in Settings: on, rules only, or paused with a reason.

    provider error ──▶ classify_llm_error ──▶ (reason code, plain sentence)
                                                   │
                       killswitch.trip(code, sentence) ──▶ llm_killswitch row
                                                   │
    GET /api/settings/llm ── status() (no probe) ──┴──▶ {status: {mode, reason, message, ...}}

The provider's own error text is logged, never returned.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import httpx
import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.llm_status import FAILURE_MESSAGES, LlmFailureReason
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import LLMResponse, log_llm_fallback, redact_llm_key
from agenttel_server.platform.llm.batch import BatchAnalyzer
from agenttel_server.platform.llm.killswitch import LLMKillswitch, get_killswitch
from agenttel_server.platform.llm.resilience import (
    ResilienceConfig,
    ResilientLLMProvider,
    classify_llm_error,
)

# What a provider might put in its error: it must never reach an API response.
RAW_PROVIDER_TEXT = "invalid x-api-key sk-ant-raw-leak-7f3e request_id=req_011CRAWTEXT"


class _ProviderError(Exception):
    """An SDK error carrying an HTTP status, the way anthropic/openai errors do."""

    def __init__(self, message: str = RAW_PROVIDER_TEXT, status_code: int | None = None, code: object = None):
        super().__init__(message)
        self.status_code = status_code
        if code is not None:
            self.code = code


def _fast_config() -> ResilienceConfig:
    return ResilienceConfig(
        max_retries=1, base_delay=0.001, max_delay=0.01, timeout_seconds=5.0,
        circuit_breaker_threshold=3, circuit_breaker_reset_seconds=0.05,
    )


def _failing_provider(exc: Exception) -> AsyncMock:
    provider = AsyncMock()
    provider.complete = AsyncMock(side_effect=exc)
    provider.analyze = AsyncMock(side_effect=exc)
    return provider


@pytest.fixture(autouse=True)
def as_platform_admin(monkeypatch, isolated_test_tenant):
    """With auth off the client is an admin of this test's tenant: make that the install's own."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)


@pytest.fixture
def llm_key(monkeypatch):
    """An LLM key is configured (a placeholder: nothing here calls a real provider)."""
    monkeypatch.setattr(settings, "llm_api_key", "test-placeholder-key")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "")
    monkeypatch.setattr(llm_base, "_provider", None)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)


async def _trip_with_raw_error(status_code: int = 401) -> None:
    resilient = ResilientLLMProvider(
        _failing_provider(_ProviderError(status_code=status_code)), config=_fast_config(),
        generation=llm_base.get_provider_generation(),
    )
    with pytest.raises(RuntimeError) as raised:
        await resilient.complete("sys", "hello")
    assert RAW_PROVIDER_TEXT not in str(raised.value)
    await asyncio.sleep(0)  # let the persist task start


def _when(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


# ---------------------------------------------------------------------------
# classify_llm_error
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("exc", "reason"), [
    (_ProviderError("Unauthorized", status_code=401), "invalid_key"),
    (_ProviderError("Forbidden", status_code=403), "invalid_key"),
    (_ProviderError("Bad key", code=401), "invalid_key"),  # Google GenAI puts the status in .code
    (_ProviderError("API key not valid. Please pass a valid API key.", code=400), "invalid_key"),
    (_ProviderError("Payment required", status_code=402), "quota"),
    (_ProviderError("You exceeded your current quota, check your plan and billing details",
                    status_code=429, code="insufficient_quota"), "quota"),
    (_ProviderError("Your credit balance is too low to access the API", status_code=400), "quota"),
    (_ProviderError("Too many requests", status_code=429), "rate_limited"),
    (httpx.ConnectError("[Errno 61] Connection refused"), "unreachable"),
    (ConnectionRefusedError(), "unreachable"),
    (asyncio.TimeoutError(), "timeout"),
    (httpx.ReadTimeout("read timed out"), "timeout"),
    (_ProviderError("Internal server error", status_code=500), "other"),
    (ValueError("unexpected response shape"), "other"),
    (None, "other"),
])
def test_classify_llm_error(exc, reason):
    code, message = classify_llm_error(exc)
    assert code == reason
    assert message == FAILURE_MESSAGES[LlmFailureReason(reason)]


class _SdkError(Exception):
    """An SDK error with the attributes its SDK sets (status_code, code, type, status, details)."""

    def __init__(self, message: str, **attributes: object):
        super().__init__(message)
        for name, value in attributes.items():
            setattr(self, name, value)


# What openai and google-genai raise on a 429, trimmed. Both rate limits mention
# billing or quota in their text, and both are worth waiting out.
OPENAI_RATE_LIMIT = _SdkError(
    "Error code: 429 - {'error': {'message': 'Rate limit reached for gpt-4o in organization org-fake on tokens "
    "per min (TPM): Limit 30000, Used 29500, Requested 1200. Please try again in 1.4s. Visit "
    "https://platform.openai.com/account/rate-limits to learn more. You can increase your rate limit by adding "
    "a payment method to your account at https://platform.openai.com/account/billing.', 'type': 'tokens', "
    "'param': None, 'code': 'rate_limit_exceeded'}}",
    status_code=429, code="rate_limit_exceeded", type="tokens",
)
GEMINI_RATE_LIMIT = _SdkError(
    "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota, please check "
    "your plan and billing details.', 'status': 'RESOURCE_EXHAUSTED', 'details': [{'@type': "
    "'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '27s'}]}}",
    code=429, status="RESOURCE_EXHAUSTED",
    details=[{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "27s"}],
)
OPENAI_OUT_OF_QUOTA = _SdkError(
    "Error code: 429 - {'error': {'message': 'You exceeded your current quota, please check your plan and "
    "billing details.', 'type': 'insufficient_quota', 'param': None, 'code': 'insufficient_quota'}}",
    status_code=429, code="insufficient_quota", type="insufficient_quota",
)


@pytest.mark.parametrize(("exc", "reason"), [
    (OPENAI_RATE_LIMIT, "rate_limited"),
    (GEMINI_RATE_LIMIT, "rate_limited"),
    (RuntimeError(str(OPENAI_RATE_LIMIT)), "rate_limited"),  # the status read from the text
    (OPENAI_OUT_OF_QUOTA, "quota"),
    (_SdkError("You exceeded your current quota", status_code=429, type="insufficient_quota"), "quota"),
    (RuntimeError(str(OPENAI_OUT_OF_QUOTA)), "quota"),
    (_ProviderError("Payment required", status_code=402), "quota"),
    (_ProviderError("Monthly quota exceeded"), "quota"),  # no status: the text is all there is
    (_ProviderError("Quota exceeded for this project", status_code=500), "other"),
], ids=[
    "openai-429-rate-limit-mentions-billing", "gemini-429-resource-exhausted", "429-in-the-text",
    "openai-insufficient-quota", "insufficient-quota-type", "insufficient-quota-in-the-text", "402",
    "quota-text-without-status", "quota-text-on-a-500",
])
def test_a_429_is_a_rate_limit_unless_the_provider_says_quota(exc, reason):
    assert classify_llm_error(exc)[0] == reason


def test_classify_reads_the_status_through_a_wrapped_error():
    try:
        try:
            raise _ProviderError("Rate limited", status_code=429)
        except _ProviderError as inner:
            raise RuntimeError("provider call failed") from inner
    except RuntimeError as outer:
        assert classify_llm_error(outer)[0] == "rate_limited"


def test_classify_reads_a_status_from_the_text_of_an_old_reason():
    old = "All LLM providers exhausted: AuthenticationError: Error code: 401 - {'type': 'authentication_error'}"
    assert classify_llm_error(RuntimeError(old))[0] == "invalid_key"


async def test_classify_reads_the_reason_calls_were_paused_for():
    """While the killswitch pauses calls, what a call raises carries the pause's reason: its sentence alone
    can't say it ("The provider rejected the API key" has no status in it)."""
    get_killswitch().trip("invalid_key", FAILURE_MESSAGES[LlmFailureReason.INVALID_KEY])
    answering = AsyncMock()
    answering.complete = AsyncMock(return_value=LLMResponse(content="ok", model="m", usage={}))

    with pytest.raises(Exception) as raised:
        await ResilientLLMProvider(answering, config=_fast_config()).complete("sys", "hello")

    assert classify_llm_error(raised.value) == ("invalid_key", "The provider rejected the API key")
    answering.complete.assert_not_called()


def test_every_message_is_one_plain_sentence():
    assert set(FAILURE_MESSAGES) == set(LlmFailureReason)
    for message in FAILURE_MESSAGES.values():
        assert message and "\n" not in message and not message.endswith(".")


def test_every_reason_has_the_label_settings_shows():
    """Settings → LLM names a pause's reason by its label (status.reason_label), and the chat says the same
    label after a failed call. Both read it from here."""
    from agenttel_server.models.llm_status import FAILURE_LABELS

    assert FAILURE_LABELS == {
        LlmFailureReason.INVALID_KEY: "Invalid key",
        LlmFailureReason.QUOTA: "Out of quota",
        LlmFailureReason.RATE_LIMITED: "Rate limited",
        LlmFailureReason.UNREACHABLE: "Couldn’t reach the provider",
        LlmFailureReason.TIMEOUT: "Timed out",
        LlmFailureReason.OTHER: "Another error",
    }


# ---------------------------------------------------------------------------
# The killswitch keeps a code and a sentence, never the raw text
# ---------------------------------------------------------------------------


async def test_a_trip_stores_the_reason_code_and_the_plain_message(llm_key):
    await _trip_with_raw_error(status_code=429)

    ks = get_killswitch()
    state = ks.status()
    assert state["disabled"] is True
    assert state["reason_code"] == "rate_limited"
    assert state["reason"] == "Too many requests: the provider is rate limiting"
    assert _when(state["next_try_at"]) - _when(state["last_try_at"]) == timedelta(seconds=ks.COOLDOWN_SECONDS)
    assert RAW_PROVIDER_TEXT not in str(state)


def test_a_failed_probe_keeps_when_the_outage_started():
    ks = LLMKillswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    started = ks.first_failed_at
    ks._disabled_at = datetime.now(timezone.utc) - timedelta(seconds=ks.COOLDOWN_SECONDS + 1)

    assert ks.is_disabled is False  # the cooldown hands out one probe
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])  # the probe failed too

    assert ks.first_failed_at == started
    assert ks.last_try_at > started


def test_a_successful_call_ends_the_outage():
    ks = LLMKillswitch()
    ks.trip("timeout", FAILURE_MESSAGES[LlmFailureReason.TIMEOUT])
    ks._disabled_at = datetime.now(timezone.utc) - timedelta(seconds=ks.COOLDOWN_SECONDS + 1)
    assert ks.is_disabled is False

    ks.note_success()  # no running loop here, so nothing is persisted
    ks.trip("timeout", FAILURE_MESSAGES[LlmFailureReason.TIMEOUT])

    assert ks.first_failed_at == ks.last_try_at  # a new outage


async def test_the_reason_code_and_outage_start_survive_a_restart():
    ks = LLMKillswitch()
    ks.trip("invalid_key", FAILURE_MESSAGES[LlmFailureReason.INVALID_KEY])
    await ks._persist_to_db()
    try:
        restored = LLMKillswitch()
        await restored.load_from_db(storage.db)
        assert restored.status()["disabled"] is True
        assert restored.reason_code == "invalid_key"
        assert restored.reason == "The provider rejected the API key"
        assert restored.first_failed_at == ks.first_failed_at
        assert restored.last_try_at == ks.last_try_at
    finally:
        await LLMKillswitch()._persist_to_db()  # writes the cleared state back


async def test_a_successful_probe_clears_the_stored_killswitch(llm_key):
    ks = get_killswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    await ks._persist_to_db()
    try:
        ks._disabled_at = datetime.now(timezone.utc) - timedelta(seconds=ks.COOLDOWN_SECONDS + 1)
        provider = AsyncMock()
        provider.complete = AsyncMock(return_value=LLMResponse(content="ok", model="m", usage={}))

        await ResilientLLMProvider(provider, config=_fast_config()).complete("sys", "hello")  # the probe
        cleared = [
            task for task in asyncio.all_tasks()
            if getattr(task.get_coro(), "__name__", "") == "_persist_and_broadcast_enabled"
        ]
        assert cleared, "the probe's success should write the cleared state"
        await asyncio.gather(*cleared)

        restored = LLMKillswitch()
        await restored.load_from_db(storage.db)
        assert restored.status()["disabled"] is False
        assert restored.reason_code is None
        assert restored.first_failed_at is None
    finally:
        await LLMKillswitch()._persist_to_db()  # writes the cleared state back


async def _store_old_reason(old: str) -> None:
    await storage.db.execute(
        "UPDATE llm_killswitch SET disabled = true, reason = $1, disabled_at = $2, "
        "reason_code = NULL, first_failed_at = NULL WHERE id = 1",
        (old, datetime.now(timezone.utc)),
    )
    await storage.db.commit()


async def _stored_reason() -> tuple:
    async with storage.db.execute("SELECT reason, reason_code, first_failed_at FROM llm_killswitch WHERE id = 1") as cur:
        return tuple(await cur.fetchone())


async def test_an_old_reason_is_written_back_so_the_echoed_key_doesnt_stay_in_postgres():
    await _store_old_reason(f"All LLM providers exhausted: Error code: 401 - Incorrect API key provided: {RAW_PROVIDER_TEXT}")
    try:
        restored = LLMKillswitch()
        await restored.load_from_db(storage.db)
        reason, reason_code, first_failed_at = await _stored_reason()
        assert reason == "The provider rejected the API key"
        assert reason_code == "invalid_key"
        assert first_failed_at == restored.first_failed_at
        assert RAW_PROVIDER_TEXT not in reason
    finally:
        await LLMKillswitch()._persist_to_db()


async def test_a_failed_write_back_logs_and_doesnt_stop_startup(monkeypatch, caplog):
    await _store_old_reason(f"Error code: 401 - {RAW_PROVIDER_TEXT}")
    try:
        restored = LLMKillswitch()
        monkeypatch.setattr(restored, "_persist_to_db", AsyncMock(side_effect=RuntimeError(RAW_PROVIDER_TEXT)))
        with caplog.at_level(logging.INFO, logger="agenttel_server"):
            await restored.load_from_db(storage.db)
        assert restored.status()["disabled"] is True
        assert restored.reason == "The provider rejected the API key"
        assert restored.reason_code == "invalid_key"
        assert "Could not rewrite the stored LLM killswitch reason: RuntimeError" in caplog.text
        assert RAW_PROVIDER_TEXT not in caplog.text
    finally:
        await LLMKillswitch()._persist_to_db()


async def test_a_row_with_a_reason_code_isnt_written_back(monkeypatch):
    ks = LLMKillswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    await ks._persist_to_db()
    try:
        restored = LLMKillswitch()
        write = AsyncMock()
        monkeypatch.setattr(restored, "_persist_to_db", write)
        await restored.load_from_db(storage.db)
        assert restored.reason_code == "quota"
        write.assert_not_awaited()
    finally:
        await LLMKillswitch()._persist_to_db()


async def test_a_reason_saved_before_reason_codes_is_shown_as_a_plain_sentence():
    old = f"All LLM providers exhausted: AuthenticationError: Error code: 401 - {RAW_PROVIDER_TEXT}"
    await storage.db.execute(
        "UPDATE llm_killswitch SET disabled = true, reason = $1, disabled_at = $2, "
        "reason_code = NULL, first_failed_at = NULL WHERE id = 1",
        (old, datetime.now(timezone.utc)),
    )
    await storage.db.commit()
    try:
        restored = LLMKillswitch()
        await restored.load_from_db(storage.db)
        assert restored.reason_code == "invalid_key"
        assert restored.reason == "The provider rejected the API key"
        assert restored.first_failed_at == restored.last_try_at
    finally:
        await LLMKillswitch()._persist_to_db()


# ---------------------------------------------------------------------------
# GET /api/settings/llm → status
# ---------------------------------------------------------------------------


async def test_status_is_rules_without_a_key(client, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "")
    from agenttel_server.platform.llm.anthropic import DEFAULT_MODEL

    status = (await client.get("/api/settings/llm")).json()["data"]["status"]

    assert status["mode"] == "rules"
    assert status["reason"] is None and status["message"] is None and status["reason_label"] is None
    assert status["first_failed_at"] is None and status["last_try_at"] is None and status["next_try_at"] is None
    assert (status["provider"], status["model"]) == ("anthropic", DEFAULT_MODEL)


async def test_status_is_on_with_a_working_key(client, llm_key, monkeypatch):
    last_call = datetime(2026, 10, 27, 9, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(usage_tracker, "_last_success_at", last_call)

    data = (await client.get("/api/settings/llm")).json()["data"]

    assert data["status"]["mode"] == "on"
    assert data["status"]["reason"] is None and data["status"]["next_try_at"] is None
    assert data["status"]["reason_label"] is None
    assert _when(data["status"]["last_call_at"]) == last_call
    assert data["llm_disabled"] is False and data["llm_disabled_reason"] == ""


async def test_status_is_paused_with_the_reason_after_the_killswitch_trips(client, llm_key):
    await _trip_with_raw_error(status_code=401)

    data = (await client.get("/api/settings/llm")).json()["data"]
    status = data["status"]

    assert status["mode"] == "paused"
    assert status["reason"] == "invalid_key"
    assert status["message"] == "The provider rejected the API key"
    assert status["reason_label"] == "Invalid key"  # its label in Settings → LLM, and in the chat
    assert _when(status["next_try_at"]) == _when(status["last_try_at"]) + timedelta(
        seconds=get_killswitch().COOLDOWN_SECONDS,
    )
    assert _when(status["first_failed_at"]) == _when(status["last_try_at"])
    # The fields kept for older clients carry the plain sentence too.
    assert data["llm_disabled"] is True
    assert data["llm_disabled_reason"] == "The provider rejected the API key"


async def test_a_successful_call_sets_last_call_at(llm_key, monkeypatch):
    monkeypatch.setattr(usage_tracker, "_last_success_at", None)
    provider = AsyncMock()
    provider.complete = AsyncMock(return_value=LLMResponse(content="ok", model="m", usage={}))
    resilient = ResilientLLMProvider(provider, config=_fast_config())

    await resilient.complete("sys", "hello")

    assert usage_tracker.last_llm_success_at() is not None


async def test_reading_the_status_does_not_use_up_the_cooldown_probe(client, llm_key):
    ks = get_killswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    ks._disabled_at = datetime.now(timezone.utc) - timedelta(seconds=ks.COOLDOWN_SECONDS + 5)

    for path in ("/api/settings/llm", "/health", "/api/health/detail"):
        await client.get(path)
    status = (await client.get("/api/settings/llm")).json()["data"]["status"]

    assert status["mode"] == "paused"  # due for a try, but nothing tried yet
    assert ks.status()["disabled"] is True
    assert ks.is_disabled is False  # the probe is still there for the next real call


async def test_no_raw_provider_text_in_settings_or_health(client, llm_key):
    await _trip_with_raw_error(status_code=401)

    for path in ("/api/settings/llm", "/health", "/api/health/detail"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert RAW_PROVIDER_TEXT not in resp.text, path
        assert "sk-ant-raw-leak" not in resp.text, path


# ---------------------------------------------------------------------------
# Test Connection and saving a key answer with plain words
# ---------------------------------------------------------------------------


def _provider_factory(exc: Exception | None):
    def create(_name: str):
        provider = AsyncMock()
        if exc is None:
            provider.complete = AsyncMock(return_value=LLMResponse(content="OK", model="m", usage={}))
        else:
            provider.complete = AsyncMock(side_effect=exc)
        return provider
    return create


async def test_test_connection_failure_is_a_plain_message(client, llm_key, monkeypatch):
    monkeypatch.setattr(llm_base, "_create_provider", _provider_factory(_ProviderError(status_code=429)))

    resp = await client.post("/api/settings/llm/test")
    data = resp.json()["data"]

    assert data["success"] is False
    assert data["reason"] == "rate_limited"
    assert data["message"] == "Too many requests: the provider is rate limiting"
    assert data["error"] == data["message"]
    assert RAW_PROVIDER_TEXT not in resp.text


async def test_a_passing_test_connection_clears_the_pause(client, llm_key, monkeypatch):
    monkeypatch.setattr(llm_base, "_create_provider", _provider_factory(None))
    monkeypatch.setattr(usage_tracker, "_last_success_at", None)
    get_killswitch().trip("invalid_key", FAILURE_MESSAGES[LlmFailureReason.INVALID_KEY])

    assert (await client.post("/api/settings/llm/test")).json()["data"]["success"] is True
    status = (await client.get("/api/settings/llm")).json()["data"]["status"]

    assert status["mode"] == "on"
    assert status["last_call_at"] is not None


_LLM_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url",
               "llm_fallback_provider", "llm_background_agents_enabled")
_ROW_COLUMNS = "provider, model, api_key_encrypted, fallback_provider, background_agents_enabled, base_url"


@pytest.fixture
async def llm_settings_restored(monkeypatch):
    """Put the in-memory LLM settings and the llm_settings row back after the test."""
    for name in _LLM_FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(llm_base, "_provider", llm_base._provider)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)
    async with storage.db.execute(f"SELECT {_ROW_COLUMNS} FROM llm_settings WHERE id = 1") as cur:
        row = await cur.fetchone()
    yield
    await storage.db.execute(
        "UPDATE llm_settings SET provider = $1, model = $2, api_key_encrypted = $3, "
        "fallback_provider = $4, background_agents_enabled = $5, base_url = $6 WHERE id = 1",
        tuple(row),
    )
    await storage.db.commit()


async def test_saving_a_key_that_fails_reports_a_plain_message(client, llm_settings_restored, monkeypatch):
    monkeypatch.setattr(llm_base, "_create_provider", _provider_factory(_ProviderError(status_code=401)))

    resp = await client.put("/api/settings/llm", json={"api_key": "fake-placeholder-key-2"})
    data = resp.json()["data"]

    assert data["reenable_error"] == "The provider rejected the API key"
    assert data["status"]["mode"] == "on"  # the save test doesn't trip the killswitch
    assert RAW_PROVIDER_TEXT not in resp.text


# ---------------------------------------------------------------------------
# A provider's error body can hold the key: it is in no answer and no log
# ---------------------------------------------------------------------------

_KEY = "sk-the-install-key-0123456789"
_ECHOED_BODY = f"Error code: 401 - {{'error': {{'message': 'Incorrect API key provided: {_KEY}'}}}}"
_OTHER_KEY = "gsk_a-key-with-no-sk-prefix-987654"


def _assert_no_key_in_logs(caplog) -> None:
    assert _KEY not in caplog.text
    assert _OTHER_KEY not in caplog.text


@pytest.fixture
def install_key(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", _KEY)


async def test_test_connection_keeps_a_key_in_the_provider_body_out_of_answer_and_log(
    client, install_key, monkeypatch, caplog,
):
    monkeypatch.setattr(llm_base, "_create_provider", _provider_factory(_ProviderError(_ECHOED_BODY, status_code=401)))
    with caplog.at_level(logging.INFO, logger="agenttel_server"):
        resp = await client.post("/api/settings/llm/test")
    assert resp.json()["data"]["message"] == "The provider rejected the API key"
    assert _KEY not in resp.text
    _assert_no_key_in_logs(caplog)
    assert "LLM connection test failed" in caplog.text  # the line is still there


async def test_saving_a_key_keeps_it_out_of_reenable_error_and_the_log(client, llm_settings_restored, monkeypatch, caplog):
    monkeypatch.setattr(llm_base, "_create_provider", _provider_factory(_ProviderError(_ECHOED_BODY, status_code=401)))
    with caplog.at_level(logging.INFO, logger="agenttel_server"):
        resp = await client.put("/api/settings/llm", json={"api_key": _KEY})
    assert resp.json()["data"]["reenable_error"] == "The provider rejected the API key"
    assert _KEY not in resp.text
    _assert_no_key_in_logs(caplog)
    assert "LLM config test failed" in caplog.text


async def test_the_killswitch_and_every_retry_line_keep_the_key_out(client, install_key, caplog):
    provider = ResilientLLMProvider(
        primary=_failing_provider(_ProviderError(_ECHOED_BODY)),
        fallback=_failing_provider(_ProviderError(f"fallback said {_KEY}")),
        config=_fast_config(),
        generation=llm_base.get_provider_generation(),
    )
    with caplog.at_level(logging.INFO, logger="agenttel_server"), pytest.raises(RuntimeError) as raised:
        await provider.complete("s", "u")
    await asyncio.sleep(0)  # let the persist task start
    _assert_no_key_in_logs(caplog)
    assert _KEY not in str(raised.value)
    assert "Fallback LLM provider also failed" in caplog.text
    assert "killswitch ACTIVATED" in caplog.text

    status = (await client.get("/api/settings/llm")).json()["data"]
    assert _KEY not in str(status["llm_disabled_reason"])
    assert _KEY not in str(status["status"]["message"])


async def test_no_trace_of_the_raised_error_holds_the_key_or_the_providers_text(install_key):
    """Agents log what the provider raises with exc_info in many places: the chain isn't printed at all."""
    cause = _ProviderError(_ECHOED_BODY)
    cause.__cause__ = ValueError(f"under it, {_KEY}")
    provider = ResilientLLMProvider(_failing_provider(cause), config=_fast_config())
    with pytest.raises(RuntimeError) as raised:
        await provider.complete("s", "u")
    trace = "".join(traceback.format_exception(raised.value))
    assert raised.value.__context__ is cause  # what classify_llm_error reads
    assert "Incorrect API key provided" not in trace
    assert _KEY not in trace


def test_an_agent_falling_back_logs_what_caused_it_without_its_text(install_key, caplog):
    """What an agent logs for the error the resilient provider raises: the type and status, with no trace."""
    log = logging.getLogger("tests.llm_fallback")
    try:
        try:
            raise _ProviderError(_ECHOED_BODY)
        except _ProviderError as provider_error:
            raise RuntimeError("All LLM providers exhausted: The provider rejected the API key") from provider_error
    except RuntimeError as exc:
        with caplog.at_level(logging.INFO, logger=log.name):
            log_llm_fallback(log, "LLM analysis failed", exc)

    _assert_no_key_in_logs(caplog)
    assert "LLM analysis failed: _ProviderError" in caplog.text
    assert "Incorrect API key provided" not in caplog.text
    assert caplog.records[0].exc_info is None


def test_a_configured_key_of_any_shape_is_redacted(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", _OTHER_KEY)
    text = redact_llm_key(f"the key {_OTHER_KEY} and an sk-ant-abc123def456 and sk-short")
    assert _OTHER_KEY not in text
    assert "sk-ant-abc123def456" not in text
    assert text.count("…") >= 2


def test_a_short_placeholder_key_doesnt_blank_the_log(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "ollama")
    assert redact_llm_key("couldn't reach ollama on port 11434") == "couldn't reach ollama on port 11434"


async def test_a_batch_request_keeps_the_key_out_of_its_result_and_the_log(install_key, monkeypatch, caplog):
    analyzer = BatchAnalyzer()
    monkeypatch.setattr(llm_base, "get_provider", lambda: _failing_provider(_ProviderError(_ECHOED_BODY)))
    request_id = await analyzer.submit("agent", "s", {}, "q")
    with caplog.at_level(logging.INFO, logger="agenttel_server"):
        await analyzer.process_pending()
    _assert_no_key_in_logs(caplog)
    request = await analyzer.get_result(request_id)
    assert request.status == "failed"
    assert _KEY not in str(request.result)


# ---------------------------------------------------------------------------
# A provider can echo the key masked: the first 8 characters and the last 4
# ---------------------------------------------------------------------------

_MASKED_KEYS = ["sk-INSTALLKEY-abcdefghijklmnop-LAST", "AIzaINSTALLKEYabcdefghijklmnopLAST"]


def _masked(key: str) -> str:
    return f"{key[:8]}*****{key[-4:]}"


@pytest.fixture
def masking_provider():
    """A local stand-in for the provider: every call answers what OpenAI does for a bad key, with the key masked."""
    class Answer(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("content-length") or 0))
            key = (self.headers.get("authorization") or "").replace("Bearer ", "")
            body = json.dumps({"error": {"message": f"Incorrect API key provided: {_masked(key)}."}}).encode()
            self.send_response(401)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def key_and_provider(request, masking_provider, llm_settings_restored, monkeypatch):
    key = request.param
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "m")
    monkeypatch.setattr(settings, "llm_api_key", key)
    monkeypatch.setattr(settings, "llm_base_url", masking_provider)
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    get_killswitch().reset()
    llm_base.reset_provider()
    yield key
    get_killswitch().reset()
    llm_base.reset_provider()


def _assert_no_masked_key(caplog, key: str) -> None:
    logged = caplog.text + " ".join(record.getMessage() for record in caplog.records)
    assert "*****" not in logged
    assert key[:8] not in logged
    assert key[-4:] not in logged


@pytest.mark.parametrize("key_and_provider", _MASKED_KEYS, indirect=True)
async def test_a_call_that_fails_logs_no_masked_key(key_and_provider, caplog):
    with caplog.at_level(logging.INFO):
        with pytest.raises(Exception) as raised:
            await llm_base.get_provider().complete("s", "u")
        log_llm_fallback(logging.getLogger("agenttel_server.test"), "fell back", raised.value)
    await asyncio.sleep(0)
    _assert_no_masked_key(caplog, key_and_provider)
    assert "LLM killswitch ACTIVATED (invalid_key)" in caplog.text
    assert "AuthenticationError (401)" in caplog.text


@pytest.mark.parametrize("key_and_provider", _MASKED_KEYS, indirect=True)
async def test_test_connection_logs_no_masked_key(client, key_and_provider, caplog):
    with caplog.at_level(logging.INFO):
        answer = await client.post("/api/settings/llm/test")
    assert answer.json()["data"]["reason"] == "invalid_key"
    assert "*****" not in answer.text
    _assert_no_masked_key(caplog, key_and_provider)
    assert "LLM connection test failed: AuthenticationError (401)" in caplog.text


@pytest.mark.parametrize("key_and_provider", _MASKED_KEYS, indirect=True)
async def test_a_save_logs_no_masked_key(client, key_and_provider, caplog):
    with caplog.at_level(logging.INFO):
        answer = await client.put("/api/settings/llm", json={"model": "another-model"})
    assert answer.json()["data"]["reenable_error"] == "The provider rejected the API key"
    assert "*****" not in answer.text
    _assert_no_masked_key(caplog, key_and_provider)
    assert "LLM config test failed after update: AuthenticationError (401)" in caplog.text


@pytest.mark.parametrize("key", _MASKED_KEYS)
async def test_the_log_lines_after_retries_name_the_type_and_status_and_no_body(llm_key, monkeypatch, caplog, key):
    monkeypatch.setattr(settings, "llm_api_key", key)
    body = f"Incorrect API key provided: {_masked(key)}. {RAW_PROVIDER_TEXT}"
    provider = _failing_provider(_ProviderError(body, status_code=500))
    fallback = _failing_provider(_ProviderError(body, status_code=503))
    get_killswitch().reset()
    with caplog.at_level(logging.INFO):
        with pytest.raises(RuntimeError):
            current = llm_base.get_provider_generation()
            await ResilientLLMProvider(provider, fallback, config=_fast_config(), generation=current).complete("s", "u")
    _assert_no_masked_key(caplog, key)
    assert RAW_PROVIDER_TEXT not in caplog.text
    assert "LLM call failed after 1 attempts: _ProviderError (500)" in caplog.text
    assert "Fallback LLM provider also failed: _ProviderError (503)" in caplog.text
    assert "LLM killswitch ACTIVATED (other) — agents are running on heuristics only: _ProviderError (503)" in caplog.text
    get_killswitch().reset()


async def test_an_error_with_no_status_logs_only_its_type(llm_key, caplog):
    get_killswitch().reset()
    with caplog.at_level(logging.INFO):
        with pytest.raises(RuntimeError):
            await ResilientLLMProvider(_failing_provider(ValueError("no status here")), config=_fast_config()).complete("s", "u")
    assert "LLM call failed after 1 attempts: ValueError\n" in caplog.text + "\n"
    assert "no status here" not in caplog.text
    get_killswitch().reset()


async def test_a_settings_row_that_wont_save_logs_only_its_type(client, llm_settings_restored, monkeypatch, caplog):
    """asyncpg's error can quote the value it couldn't encode."""
    from agenttel_server.platform.llm import settings_store

    store = settings_store.get_settings_store()
    monkeypatch.setattr(store, "save_to_db", AsyncMock(side_effect=ValueError(f"invalid input: {_KEY}")))
    monkeypatch.setattr(settings, "llm_api_key", "")
    with caplog.at_level(logging.INFO):
        assert (await client.put("/api/settings/llm", json={"background_agents_enabled": False})).status_code == 200
    assert "Failed to persist LLM settings to DB: ValueError" in caplog.text
    assert _KEY not in caplog.text


def test_redact_stays_fast_on_a_long_body():
    """A provider's error body is whatever it sends: no pattern here may go over it again from every position."""
    # This process's CPU time, so a busy machine doesn't count: about half a second, and minutes for a pattern that does.
    started = time.process_time()
    redact_llm_key("x" * 300_000)
    assert time.process_time() - started < 10


def test_redact_takes_out_a_masked_key_of_any_shape():
    for key in _MASKED_KEYS:
        assert "*****" not in redact_llm_key(f"Incorrect API key provided: {_masked(key)}.")
        assert key[-4:] not in redact_llm_key(f"key {_masked(key)}.")
    assert redact_llm_key("sk-proj-****************abcd is bad") == "… is bad"
