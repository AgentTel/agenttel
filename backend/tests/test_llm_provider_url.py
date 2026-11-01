"""A base URL with a query reaches the server intact, and the URL stays out of the log.

    the SDK joins its path onto the base URL as text ──▶ a query goes through default_query instead
    a query key given twice, or a fragment ────────────▶ refused on save, in a plain sentence
    the SDK's HTTP client logs each URL at INFO ───────▶ quiet at the app's log level, for a key in the path or query

The provider's server here is real, on loopback.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.anthropic import AnthropicProvider
from agenttel_server.platform.llm.base_url import clean_base_url
from agenttel_server.platform.llm.openai import OpenAIProvider
from agenttel_server.platform.logging import setup_logging

_OPENAI_ANSWER = {
    "id": "c", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_ANTHROPIC_ANSWER = {
    "id": "m", "type": "message", "role": "assistant", "model": "m", "stop_reason": "end_turn", "stop_sequence": None,
    "content": [{"type": "text", "text": "OK"}], "usage": {"input_tokens": 1, "output_tokens": 1},
}


@dataclass
class _Server:
    origin: str
    arrived: list[str] = field(default_factory=list)  # the request line's target, as it came


@pytest.fixture
def provider_server():
    arrived: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 - http.server's naming
            self.rfile.read(int(self.headers["Content-Length"]))
            arrived.append(self.path)
            answer = _ANTHROPIC_ANSWER if "/messages" in self.path else _OPENAI_ANSWER
            payload = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield _Server(f"http://127.0.0.1:{server.server_address[1]}", arrived)
    server.shutdown()
    server.server_close()


@pytest.fixture
def key_and_model(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "a-test-key")
    monkeypatch.setattr(settings, "llm_model", "m")
    monkeypatch.setattr(settings, "llm_reasoning_effort", "")


PROVIDERS = [(OpenAIProvider, "/chat/completions"), (AnthropicProvider, "/v1/messages")]


def _set_url(monkeypatch, provider: type, url: str) -> None:
    setting = "llm_anthropic_base_url" if provider is AnthropicProvider else "llm_base_url"
    monkeypatch.setattr(settings, setting, url)


def _arrives_at(provider: type, path: str, sdk_path: str) -> str:
    """The Anthropic SDK adds /v1 itself: one written in the URL isn't sent twice."""
    return f"{path.removesuffix('/v1') if provider is AnthropicProvider else path}{sdk_path}"


@pytest.mark.parametrize(("provider", "sdk_path"), PROVIDERS, ids=["openai", "anthropic"])
@pytest.mark.parametrize(("path", "query"), [
    ("/v1/gateway", "key=CANARY"),
    ("/openai/deployments/gpt4", "api-version=2024-02-01"),
    ("/v1", "key=a%2Fb%3D%26c"),
    ("/v1", "a=1&b=two"),
])
async def test_the_path_and_query_arrive_intact(provider_server, key_and_model, monkeypatch, provider, sdk_path, path, query):
    _set_url(monkeypatch, provider, f"{provider_server.origin}{path}?{query}")

    answer = await provider().complete("s", "u")

    assert answer.content == "OK"
    target, _, arrived_query = provider_server.arrived[0].partition("?")
    assert target == _arrives_at(provider, path, sdk_path)
    assert query in arrived_query  # the Anthropic SDK can add its own beta=true beside it


@pytest.mark.parametrize(("provider", "sdk_path"), PROVIDERS, ids=["openai", "anthropic"])
async def test_a_base_url_with_no_query_is_as_it_was(provider_server, key_and_model, monkeypatch, provider, sdk_path):
    _set_url(monkeypatch, provider, f"{provider_server.origin}/v1")

    await provider().complete("s", "u")

    assert provider_server.arrived[0].partition("?")[0] == _arrives_at(provider, "/v1", sdk_path)
    assert "CANARY" not in provider_server.arrived[0]


def test_an_older_value_with_a_fragment_or_a_stray_question_mark_still_works():
    from agenttel_server.platform.llm.base_url import client_url

    assert client_url("http://llm.example.com/v1?a=1#part") == ("http://llm.example.com/v1", {"a": "1"})
    assert client_url("http://llm.example.com/v1?") == ("http://llm.example.com/v1", None)
    assert client_url("http://llm.example.com/v1/") == ("http://llm.example.com/v1/", None)
    assert client_url("") == (None, None)


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
@pytest.mark.parametrize(("provider", "sdk_path"), PROVIDERS, ids=["openai", "anthropic"])
async def test_a_real_provider_call_doesnt_log_the_path_or_query(provider_server, key_and_model, monkeypatch, provider, sdk_path, level):
    """Through the app's own log setup: the SDK's client is httpx2 now, and it logs every URL at INFO."""
    _set_url(monkeypatch, provider, f"{provider_server.origin}/v1/CANARYPATH?key=CANARYQUERY")
    root = logging.getLogger()
    loggers = ["httpx", "httpcore", "httpx2", "httpcore2", "openai", "anthropic", "uvicorn.access"]
    kept = (root.level, root.handlers[:], {name: logging.getLogger(name).level for name in loggers})
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record.name + " " + record.getMessage())

    try:
        setup_logging(level)
        root.addHandler(Capture())
        await provider().complete("s", "u")
    finally:
        root.setLevel(kept[0])
        root.handlers[:] = kept[1]
        for name, value in kept[2].items():
            logging.getLogger(name).setLevel(value)

    assert provider_server.arrived  # the call was made
    printed = "\n".join(lines)
    assert "CANARYPATH" not in printed
    assert "CANARYQUERY" not in printed


@pytest.mark.parametrize("name", ["httpx", "httpcore", "httpx2", "httpcore2"])
def test_the_http_clients_are_quiet(name):
    root = logging.getLogger()
    kept = (root.level, root.handlers[:], logging.getLogger(name).level)
    try:
        setup_logging("INFO")
        assert logging.getLogger(name).level == logging.WARNING
    finally:
        root.setLevel(kept[0])
        root.handlers[:] = kept[1]
        logging.getLogger(name).setLevel(kept[2])


# --- what can be saved ------------------------------------------------------------


def test_a_query_is_kept_and_a_fragment_or_repeated_key_is_refused():
    assert clean_base_url("https://x.openai.azure.com/openai/deployments/gpt4?api-version=2024-02-01") == (
        "https://x.openai.azure.com/openai/deployments/gpt4?api-version=2024-02-01"
    )
    with pytest.raises(ValueError, match="fragment") as refused:
        clean_base_url("https://llm.example.com/v1#SECRETMARK")
    assert "SECRETMARK" not in str(refused.value)
    with pytest.raises(ValueError, match="more than once") as refused:
        clean_base_url("https://llm.example.com/v1?key=SECRETMARK&key=2")
    assert "SECRETMARK" not in str(refused.value)


@pytest.fixture
def platform_admin(monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    for name in ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url", "llm_fallback_provider"):
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(llm_base, "_provider", llm_base._provider)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)
    monkeypatch.setattr("agenttel_server.platform.llm.settings_store.LLMSettingsStore.save_to_db", _nothing, raising=False)


async def _nothing(*args: object, **kwargs: object) -> None:
    return None


async def test_a_fragment_is_a_422_that_doesnt_repeat_it(client, platform_admin):
    answer = await client.put("/api/settings/llm", json={"base_url": "http://llm.example.com/v1#SECRETMARK"})
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_base_url"
    assert "SECRETMARK" not in answer.text


async def test_a_gateway_query_saved_through_the_form_reaches_the_server(client, platform_admin, provider_server, key_and_model, monkeypatch):
    answer = await client.put("/api/settings/llm", json={"base_url": f"{provider_server.origin}/v1?key=CANARY", "provider": "openai", "api_key": "a-test-key"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["data"].get("reenable_error") is None
    assert provider_server.arrived == ["/v1/chat/completions?key=CANARY"]
