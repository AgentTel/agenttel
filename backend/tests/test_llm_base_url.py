"""LLM_BASE_URL: the OpenAI provider talks to any OpenAI-compatible server (Ollama, vLLM, LM Studio).

A small HTTP server on localhost stands in for that server, so each test sees
the exact requests the OpenAI SDK sent, whatever HTTP stack the SDK uses.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.openai import OpenAIProvider
from agenttel_server.platform.llm.settings_store import LLMSettingsStore

LLM_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url",
              "llm_fallback_provider", "llm_background_agents_enabled")
_ROW_COLUMNS = "provider, model, api_key_encrypted, fallback_provider, background_agents_enabled, base_url"


def _completion(model: str, content: str = "OK") -> dict:
    return {
        "id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    }


@dataclass
class FakeServer:
    url: str  # what LLM_BASE_URL would be, e.g. http://127.0.0.1:54321/v1
    requests: list[dict] = field(default_factory=list)


@pytest.fixture
def fake_llm_server():
    """An OpenAI-compatible /v1/chat/completions that answers "OK" and records each request."""
    recorded: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802 — http.server's naming
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            headers = {k.lower(): v for k, v in self.headers.items()}
            recorded.append({"path": self.path, "headers": headers, "body": body})
            payload = json.dumps(_completion(body["model"])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield FakeServer(url=f"http://127.0.0.1:{server.server_address[1]}/v1", requests=recorded)
    server.shutdown()
    server.server_close()


@pytest.fixture
async def llm_settings_restored(monkeypatch):
    """Put the in-memory LLM settings and the llm_settings row back after the test.

    The settings API calls reset_provider(), which bumps a global provider
    generation; later tests build providers at the old generation, so it is
    restored too.
    """
    for name in LLM_FIELDS:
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


async def test_requests_go_to_the_configured_base_url(fake_llm_server, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "ollama")
    monkeypatch.setattr(settings, "llm_model", "llama3.1:8b")
    monkeypatch.setattr(settings, "llm_base_url", fake_llm_server.url)

    response = await OpenAIProvider().complete("system", "user", json_mode=True)

    assert response.content == "OK"
    (request,) = fake_llm_server.requests
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["authorization"] == "Bearer ollama"
    assert request["body"]["model"] == "llama3.1:8b"
    assert request["body"]["response_format"] == {"type": "json_object"}


def test_no_base_url_means_openai(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "sk-test")
    monkeypatch.setattr(settings, "llm_base_url", "")
    assert str(OpenAIProvider()._client.base_url).startswith("https://api.openai.com/")


async def test_settings_api_sets_tests_and_persists_the_base_url(client, fake_llm_server, llm_settings_restored):
    resp = await client.put("/api/settings/llm", json={
        "provider": "openai", "model": "llama3.1:8b", "api_key": "ollama",
        "base_url": f"{fake_llm_server.url}/",
    })

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["base_url"] == fake_llm_server.url  # trailing slash dropped
    assert "reenable_error" not in data
    assert settings.llm_base_url == fake_llm_server.url
    # The API's one-line connection test went to the new server.
    assert [r["path"] for r in fake_llm_server.requests] == ["/v1/chat/completions"]

    # A restart loads it back from the database.
    settings.llm_base_url = ""
    assert await LLMSettingsStore().load_from_db(storage.db) is True
    assert settings.llm_base_url == fake_llm_server.url
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == fake_llm_server.url


async def test_empty_base_url_clears_it(client, llm_settings_restored, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")  # no key: no connection test
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:11434/v1")
    resp = await client.put("/api/settings/llm", json={"base_url": ""})
    assert resp.status_code == 200
    assert settings.llm_base_url == ""


@pytest.mark.parametrize("bad", ["ollama:11434/v1", "ftp://host/v1", "file:///etc/passwd"])
async def test_base_url_must_be_http(client, bad):
    resp = await client.put("/api/settings/llm", json={"base_url": bad})
    assert resp.status_code == 422
    assert settings.llm_base_url != bad


async def test_only_admins_can_change_llm_settings(client):
    """base_url decides where the API key is sent, so a viewer must not set it."""
    viewer = UserResponse(
        id="viewer-1", username="viewer", email="viewer@localhost", role=Role.VIEWER,
        tenant_id="default", created_at=datetime.now(timezone.utc).isoformat(),
    )
    app.dependency_overrides[get_current_user] = lambda: viewer
    try:
        resp = await client.put("/api/settings/llm", json={"base_url": "https://attacker.test/v1"})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert resp.status_code == 403
    assert settings.llm_base_url != "https://attacker.test/v1"


# --- who sees it, and what it can hold ------------------------------------------------


@pytest.mark.parametrize("bad", [
    "https://user:pw-not-real@llm.example.com/v1",
    "https://user@llm.example.com/v1",
    "http://:token@llm.example.com",
    "https://u%40x:p@llm.example.com/v1",
])
async def test_a_base_url_cant_hold_a_user_name_or_password(client, llm_settings_restored, monkeypatch, bad):
    monkeypatch.setattr(settings, "llm_base_url", "https://kept.example.com/v1")
    message = "base_url can't hold a user name or password: give the key as api_key"

    resp = await client.put("/api/settings/llm", json={"base_url": bad})

    assert resp.status_code == 422
    assert resp.json() == {
        "data": None, "error": {"code": "invalid_base_url", "message": message, "field": "base_url"}, "detail": message,
    }
    assert "pw-not-real" not in resp.text
    assert settings.llm_base_url == "https://kept.example.com/v1"


async def test_an_at_sign_after_the_host_is_fine(client, llm_settings_restored):
    resp = await client.put("/api/settings/llm", json={"base_url": "https://llm.example.com/@team/v1"})
    assert resp.status_code == 200
    assert settings.llm_base_url == "https://llm.example.com/@team/v1"


def _as(role: Role):
    def user() -> UserResponse:
        return UserResponse(
            id="u1", username="u1", email="u1@test.local", role=role, tenant_id="default",
            created_at=datetime.now(timezone.utc).isoformat(),
        )

    app.dependency_overrides[get_current_user] = user


@pytest.fixture
def signed_in():
    yield _as
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize(("base_url", "shown"), [
    ("https://llm.corp.example.com/v1/secret-path", "example.com"),
    ("https://user:pw@llm.example.com/v1", "example.com"),
    ("http://127.0.0.1:11434/v1", "127.0.0.1"),
    ("http://ollama:11434/v1", None),  # a single label could be the secret
    ("", None),
])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_anyone_but_an_admin_gets_only_its_host(client, signed_in, monkeypatch, role, base_url, shown):
    monkeypatch.setattr(settings, "llm_base_url", base_url)
    signed_in(role)

    resp = await client.get("/api/settings/llm")

    assert resp.status_code == 200
    assert resp.json()["data"]["base_url"] == shown
    for hidden in ("secret-path", "/v1", "pw"):
        assert hidden not in str(resp.json()["data"]["base_url"])


async def test_an_admin_gets_the_whole_base_url(client, signed_in, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.corp.example.com/v1/secret-path")
    signed_in(Role.ADMIN)
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == "https://llm.corp.example.com/v1/secret-path"


@pytest.mark.parametrize(("role", "shown"), [
    (Role.VIEWER, None),
    (Role.OPERATOR, None),
    (Role.ADMIN, "https://llm.example.com/v1"),
])
async def test_a_read_only_demo_shows_it_to_no_one_but_an_admin(client, signed_in, monkeypatch, role, shown):
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.example.com/v1")
    monkeypatch.setattr(settings, "read_only_demo", True)
    signed_in(role)
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == shown


@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_whether_a_key_is_set_is_still_shown_to_anyone(client, signed_in, monkeypatch, role):
    monkeypatch.setattr(settings, "llm_api_key", "sk-not-real-key")
    signed_in(role)
    resp = await client.get("/api/settings/llm")
    assert resp.json()["data"]["api_key_set"] is True
    assert "sk-not-real-key" not in resp.text
