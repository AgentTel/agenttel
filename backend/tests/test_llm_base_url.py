"""LLM_BASE_URL: the OpenAI provider talks to any OpenAI-compatible server (Ollama, vLLM, LM Studio).

A small HTTP server on localhost stands in for that server, so each test sees
the exact requests the OpenAI SDK sent, whatever HTTP stack the SDK uses.

The LLM settings are one row for the whole install, and base_url decides where
its key is sent: only the platform admin changes or tests them.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.auth.dependencies import PLATFORM_TENANT, get_current_user
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate, UserResponse
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.openai import OpenAIProvider
from agenttel_server.platform.llm.settings_store import LLMSettingsStore

LLM_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url",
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


@pytest.fixture(autouse=True)
def the_provider_this_url_is_for(monkeypatch):
    """LLM_BASE_URL is the openai provider's. tests/test_llm_base_url_provider.py has what the anthropic one does."""
    monkeypatch.setattr(settings, "llm_provider", "openai")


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


@pytest.fixture
def as_platform_admin(monkeypatch, isolated_test_tenant):
    """With auth off the client is an admin of this test's tenant: make that the install's own."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)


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


async def test_settings_api_sets_tests_and_persists_the_base_url(
    client, fake_llm_server, llm_settings_restored, as_platform_admin,
):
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


async def test_empty_base_url_clears_it(client, llm_settings_restored, monkeypatch, as_platform_admin):
    monkeypatch.setattr(settings, "llm_api_key", "")  # no key: no connection test
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:11434/v1")
    resp = await client.put("/api/settings/llm", json={"base_url": ""})
    assert resp.status_code == 200
    assert settings.llm_base_url == ""


@pytest.mark.parametrize("bad", ["ollama:11434/v1", "ftp://host/v1", "file:///etc/passwd"])
async def test_base_url_must_be_http(client, as_platform_admin, bad):
    resp = await client.put("/api/settings/llm", json={"base_url": bad})
    assert resp.status_code == 422
    assert settings.llm_base_url != bad


# --- the install's settings are the platform admin's ----------------------------------------

INSTALL_KEY = "sk-the-install-key-only-the-platform-admin-may-send"
PLATFORM_ADMIN_ONLY = {
    "data": None,
    "error": {"code": "forbidden_role", "message": "Requires role: platform admin"},
    "detail": "Requires role: platform admin",
}
# Everyone signed in who isn't the platform admin: another tenant's admin, and the
# install's own operators and viewers.
NOT_THE_PLATFORM_ADMIN = [
    pytest.param(Role.ADMIN, False, id="another-tenants-admin"),
    pytest.param(Role.OPERATOR, True, id="operator"),
    pytest.param(Role.VIEWER, True, id="viewer"),
]


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _signed_in(role: Role, tenant: str) -> dict[str, str]:
    """A bearer header for a new user with this role in this tenant."""
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(("role", "install_tenant"), NOT_THE_PLATFORM_ADMIN)
async def test_only_the_platform_admin_changes_the_llm_settings(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, isolated_test_tenant,
    role, install_tenant,
):
    """Pointing base_url at your own server ran the connection test with the install's key."""
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", INSTALL_KEY)
    headers = await _signed_in(role, PLATFORM_TENANT if install_tenant else isolated_test_tenant)

    resp = await client.put(
        "/api/settings/llm", headers=headers,
        json={"provider": "openai", "model": "llama3.1:8b", "base_url": fake_llm_server.url},
    )

    assert resp.status_code == 403
    assert resp.json() == PLATFORM_ADMIN_ONLY
    assert fake_llm_server.requests == []  # the key went nowhere
    assert (settings.llm_provider, settings.llm_base_url, settings.llm_api_key) == ("anthropic", "", INSTALL_KEY)


@pytest.mark.parametrize(("role", "install_tenant"), NOT_THE_PLATFORM_ADMIN)
async def test_only_the_platform_admin_tests_the_llm_connection(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, isolated_test_tenant,
    role, install_tenant,
):
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "llama3.1:8b")
    monkeypatch.setattr(settings, "llm_base_url", fake_llm_server.url)
    monkeypatch.setattr(settings, "llm_api_key", INSTALL_KEY)
    headers = await _signed_in(role, PLATFORM_TENANT if install_tenant else isolated_test_tenant)

    resp = await client.post("/api/settings/llm/test", headers=headers)

    assert resp.status_code == 403
    assert resp.json() == PLATFORM_ADMIN_ONLY
    assert fake_llm_server.requests == []


@pytest.mark.parametrize("change", [
    {"provider": "openai"},
    {"model": "another-model"},
    {"api_key": "sk-a-key-of-my-own"},
    {"fallback_provider": "openai"},
    {"background_agents_enabled": False},
    {"base_url": "https://attacker.test/v1"},
    {"base_url": "https://user:password@attacker.test/v1"},  # the role is checked before the body
], ids=lambda change: next(iter(change)) if "@" not in str(change) else "refused-base-url")
async def test_another_tenants_admin_changes_no_field(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, isolated_test_tenant, change,
):
    """Every field is the whole install's, not only the ones that move the key."""
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "a-model")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", INSTALL_KEY)
    monkeypatch.setattr(settings, "llm_fallback_provider", "")
    monkeypatch.setattr(settings, "llm_background_agents_enabled", True)
    before = {name: getattr(settings, name) for name in LLM_FIELDS}

    resp = await client.put(
        "/api/settings/llm", headers=await _signed_in(Role.ADMIN, isolated_test_tenant), json=change,
    )

    assert resp.status_code == 403
    assert resp.json() == PLATFORM_ADMIN_ONLY
    assert {name: getattr(settings, name) for name in LLM_FIELDS} == before
    assert fake_llm_server.requests == []


@pytest.mark.parametrize(("role", "same_tenant", "expected"), [
    (Role.ADMIN, True, True),
    (Role.OPERATOR, True, False),
    (Role.VIEWER, True, False),
    (Role.ADMIN, False, False),
])
async def test_me_says_whether_the_llm_settings_are_yours_to_change(client, auth_on, role, same_tenant, expected):
    tenant = PLATFORM_TENANT if same_tenant else f"t-{uuid.uuid4().hex[:8]}"
    resp = await client.get("/api/auth/me", headers=await _signed_in(role, tenant))
    assert resp.status_code == 200
    assert resp.json()["is_platform_admin"] is expected


async def test_with_auth_off_the_install_is_its_own_platform_admin(client, llm_settings_restored, monkeypatch):
    """A local install without auth has no tenants to protect from each other, and Settings must still save."""
    monkeypatch.setattr(settings, "llm_api_key", "")  # no key: no connection test
    monkeypatch.setattr(settings, "llm_background_agents_enabled", True)

    resp = await client.put(
        "/api/settings/llm", headers={"X-Test-Tenant": ""}, json={"background_agents_enabled": False},
    )

    assert resp.status_code == 200, resp.text
    assert settings.llm_background_agents_enabled is False


async def test_the_platform_admin_changes_and_tests_them_and_another_tenants_admin_reads_no_base_url(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, isolated_test_tenant,
):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", "")
    monkeypatch.setattr(settings, "llm_api_key", INSTALL_KEY)
    platform_admin = await _signed_in(Role.ADMIN, PLATFORM_TENANT)

    changed = await client.put(
        "/api/settings/llm", headers=platform_admin,
        json={"provider": "openai", "model": "llama3.1:8b", "base_url": fake_llm_server.url, "api_key": INSTALL_KEY},
    )
    assert changed.status_code == 200, changed.text
    assert "reenable_error" not in changed.json()["data"]
    tested = await client.post("/api/settings/llm/test", headers=platform_admin)
    assert tested.status_code == 200 and tested.json()["data"]["success"] is True

    # The saved key went to the server the platform admin chose: the change's own test, then Test.
    assert [r["headers"]["authorization"] for r in fake_llm_server.requests] == [f"Bearer {INSTALL_KEY}"] * 2

    # Another tenant's admin still reads the settings, but neither the base URL nor the key.
    tenant_admin = await _signed_in(Role.ADMIN, isolated_test_tenant)
    read = await client.get("/api/settings/llm", headers=tenant_admin)
    assert read.status_code == 200
    assert read.json()["data"]["base_url"] is None
    assert read.json()["data"]["base_url_set"] is True
    assert read.json()["data"]["api_key_set"] is True
    assert INSTALL_KEY not in read.text


# A gateway can take its key in the path or query, and the validator only refuses a login.
GATEWAY_URL = "https://gateway.test/t/s3cret-path/v1?api_key=s3cret-query"


@pytest.mark.parametrize(("role", "same_tenant", "whole"), [
    (Role.ADMIN, True, True),
    (Role.OPERATOR, True, False),
    (Role.VIEWER, True, False),
    (Role.ADMIN, False, False),
    (Role.OPERATOR, False, False),
    (Role.VIEWER, False, False),
])
async def test_only_the_platform_admin_reads_the_base_url(client, auth_on, monkeypatch, role, same_tenant, whole):
    monkeypatch.setattr(settings, "llm_base_url", GATEWAY_URL)
    tenant = PLATFORM_TENANT if same_tenant else f"t-{uuid.uuid4().hex[:8]}"

    read = await client.get("/api/settings/llm", headers=await _signed_in(role, tenant))

    assert read.status_code == 200
    assert read.json()["data"]["base_url"] == (GATEWAY_URL if whole else None)
    assert read.json()["data"]["base_url_set"] is True
    assert whole or ("s3cret" not in read.text and "gateway.test" not in read.text)


async def test_with_no_base_url_no_one_is_told_one_is_set(client, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "")

    admin = (await client.get("/api/settings/llm", headers=await _signed_in(Role.ADMIN, PLATFORM_TENANT))).json()["data"]
    viewer = (await client.get("/api/settings/llm", headers=await _signed_in(Role.VIEWER, PLATFORM_TENANT))).json()["data"]

    assert (admin["base_url"], admin["base_url_set"]) == ("", False)
    assert (viewer["base_url"], viewer["base_url_set"]) == (None, False)


async def test_with_auth_off_the_install_reads_its_own_base_url(client, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", False)
    monkeypatch.setattr(settings, "llm_base_url", GATEWAY_URL)

    data = (await client.get("/api/settings/llm", headers={"X-Test-Tenant": ""})).json()["data"]

    assert (data["base_url"], data["base_url_set"]) == (GATEWAY_URL, True)


async def test_a_save_answers_the_platform_admin_with_the_base_url(
    client, auth_on, llm_settings_restored, monkeypatch,
):
    monkeypatch.setattr(settings, "llm_api_key", "")  # no key: no connection test
    monkeypatch.setattr(settings, "llm_base_url", "")

    resp = await client.put(
        "/api/settings/llm", headers=await _signed_in(Role.ADMIN, PLATFORM_TENANT),
        json={"base_url": "http://ollama:11434/v1"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["base_url"] == "http://ollama:11434/v1"
    assert resp.json()["data"]["base_url_set"] is True


@pytest.mark.parametrize("userinfo", ["user:password@", "user@", "api.openai.com@"])
async def test_a_base_url_with_a_user_name_or_password_is_refused(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, userinfo,
):
    """A login doesn't belong in a URL, and "https://api.openai.com@host" reads as the wrong host."""
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", "")
    platform_admin = await _signed_in(Role.ADMIN, PLATFORM_TENANT)
    base_url = fake_llm_server.url.replace("http://", f"http://{userinfo}", 1)

    resp = await client.put(
        "/api/settings/llm", headers=platform_admin,
        json={"provider": "openai", "model": "llama3.1:8b", "api_key": INSTALL_KEY, "base_url": base_url},
    )

    assert resp.status_code == 422
    assert "user name or password" in resp.text
    assert fake_llm_server.requests == []
    assert (settings.llm_provider, settings.llm_base_url) == ("anthropic", "")


@pytest.mark.parametrize(("bad", "why"), [
    # A password read as part of the path, because the host is empty.
    ("https:///user:s3cretpw@gateway.test/v1", "needs a host"),
    ("https://", "needs a host"),
    ("https:///", "needs a host"),
    ("http://?@x", "needs a host"),
    ("http://#x", "needs a host"),
    ("https://:443/v1", "needs a host"),
    # User names and passwords in every form the client's parser accepts.
    ("https://@gateway.test/v1", "user name or password"),
    ("https://:s3cretpw@gateway.test/v1", "user name or password"),
    ("https://a:b:c@gateway.test/v1", "user name or password"),
    ("https://a@b@gateway.test/v1", "user name or password"),
    ("https://user\\@gateway.test/v1", "user name or password"),
    ("https://@/v1", "user name or password"),
    # A credential that only looks like part of the path, or that the client can't read as a login.
    ("http:///u:s3cretpw@h.example.com", "needs a host"),
    ("http://u:s3cretpw\uff20h.example.com/", "valid URL"),
    ("http://u:s3cretpw%40h.example.com/", "valid URL"),
    # What the client's parser refuses.
    ("https://gateway.test:port/v1", "valid URL"),
    ("https://[::1", "valid URL"),
    ("https://gate\tway.test/v1", "valid URL"),
    ("https://gate\nway.test/v1", "valid URL"),
    ("https://user\uff20gateway.test/v1", "valid URL"),
    ("https://gateway\uff0ftest/v1", "valid URL"),
    # Hosts that read as another host. The client would send them as punycode.
    ("https://ex\u00e4mple.test/v1", "must be ASCII"),
    ("https://www.ex\u00e4mple.test/v1", "must be ASCII"),
    ("https://\u0430pi.openai.com/v1", "must be ASCII"),
])
async def test_a_base_url_that_isnt_a_plain_host_is_refused(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, bad, why,
):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_base_url", "")
    platform_admin = await _signed_in(Role.ADMIN, PLATFORM_TENANT)

    resp = await client.put(
        "/api/settings/llm", headers=platform_admin,
        json={"provider": "openai", "model": "llama3.1:8b", "api_key": INSTALL_KEY, "base_url": bad},
    )

    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["code"] == "invalid_base_url"
    assert resp.json()["error"]["field"] == "base_url"
    assert why in resp.json()["error"]["message"]
    assert resp.json()["detail"] == resp.json()["error"]["message"]
    assert "s3cretpw" not in resp.text  # never repeated back
    assert fake_llm_server.requests == []
    assert (settings.llm_provider, settings.llm_base_url) == ("anthropic", "")
    saved = await client.get("/api/settings/llm", headers=platform_admin)
    assert saved.json()["data"]["base_url"] == ""


@pytest.mark.parametrize(("sent", "saved"), [
    ("https://gateway.test/@team/v1", "https://gateway.test/@team/v1"),
    ("https://gateway.test/v1?team=@ops", "https://gateway.test/v1?team=@ops"),
    ("https://gateway.test/caf\u00e9/v1", "https://gateway.test/caf\u00e9/v1"),
    ("https://xn--exmple-cua.test/v1/", "https://xn--exmple-cua.test/v1"),
    ("http://ollama:11434/v1", "http://ollama:11434/v1"),
    ("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434/v1"),
    ("http://[::1]:11434/v1", "http://[::1]:11434/v1"),
])
async def test_what_a_plain_host_can_look_like(client, llm_settings_restored, monkeypatch, as_platform_admin, sent, saved):
    """An "@" or non-ASCII text after the host, an ASCII punycode host and IP addresses are all fine."""
    monkeypatch.setattr(settings, "llm_api_key", "")  # no key: no connection test
    resp = await client.put("/api/settings/llm", json={"base_url": sent})
    assert resp.status_code == 200, resp.text
    assert settings.llm_base_url == saved


# --- who sees it, and what it can hold ------------------------------------------------


@pytest.mark.parametrize("bad", [
    "https://user:pw-not-real@llm.example.com/v1",
    "https://user@llm.example.com/v1",
    "http://:token@llm.example.com",
    "https://u%40x:p@llm.example.com/v1",
])
async def test_a_base_url_cant_hold_a_user_name_or_password(client, llm_settings_restored, monkeypatch, as_platform_admin, bad):
    monkeypatch.setattr(settings, "llm_base_url", "https://kept.example.com/v1")
    message = "base_url can't carry a user name or password; put the key in api_key"

    resp = await client.put("/api/settings/llm", json={"base_url": bad})

    assert resp.status_code == 422
    assert resp.json() == {
        "data": None, "error": {"code": "invalid_base_url", "message": message, "field": "base_url"}, "detail": message,
    }
    assert "pw-not-real" not in resp.text
    assert settings.llm_base_url == "https://kept.example.com/v1"


async def test_an_at_sign_after_the_host_is_fine(client, llm_settings_restored, as_platform_admin):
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


@pytest.mark.parametrize("base_url", [
    "https://llm.corp.example.com/v1/secret-path",
    "https://user:pw@llm.example.com/v1",
    "http://127.0.0.1:11434/v1",
    "http://ollama:11434/v1",
    "http:///u:pw@h.example.com",
    "",
])
@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_anyone_but_an_admin_gets_no_base_url(client, signed_in, monkeypatch, role, base_url):
    monkeypatch.setattr(settings, "llm_base_url", base_url)
    signed_in(role)

    resp = await client.get("/api/settings/llm")

    assert resp.status_code == 200
    assert resp.json()["data"]["base_url"] is None
    assert resp.json()["data"]["base_url_set"] is bool(base_url)
    for hidden in ("example.com", "127.0.0.1", "ollama:", "secret-path", "/v1", "pw"):
        assert hidden not in resp.text


async def test_the_platform_admin_gets_the_whole_base_url(client, signed_in, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.corp.example.com/v1/secret-path")
    signed_in(Role.ADMIN)
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == "https://llm.corp.example.com/v1/secret-path"


@pytest.mark.parametrize(("role", "shown"), [
    (Role.VIEWER, None),
    (Role.OPERATOR, None),
    (Role.ADMIN, "https://llm.example.com/v1"),
])
async def test_a_read_only_demo_shows_it_to_no_one_but_the_platform_admin(client, signed_in, monkeypatch, role, shown):
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.example.com/v1")
    monkeypatch.setattr(settings, "read_only_demo", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    signed_in(role)
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == shown


@pytest.mark.parametrize("role", [Role.VIEWER, Role.ADMIN])
async def test_whether_a_key_is_set_is_still_shown_to_anyone(client, signed_in, monkeypatch, role):
    monkeypatch.setattr(settings, "llm_api_key", "sk-not-real-key")
    signed_in(role)
    resp = await client.get("/api/settings/llm")
    assert resp.json()["data"]["api_key_set"] is True
    assert "sk-not-real-key" not in resp.text


# --- only the platform admin reads the base_url, and nobody reads a login -------------------------

WITH_LOGIN = "https://svc:pw-in-env@llm-gateway.corp.example.com/team-a/v1"


async def test_another_tenants_admin_gets_no_base_url(
    client, auth_on, monkeypatch, isolated_test_tenant,
):
    """The setting is one row for the install, and an admin of another tenant isn't its admin."""
    monkeypatch.setattr(settings, "llm_base_url", WITH_LOGIN)
    resp = await client.get("/api/settings/llm", headers=await _signed_in(Role.ADMIN, isolated_test_tenant))
    assert resp.status_code == 200
    assert resp.json()["data"]["base_url"] is None and resp.json()["data"]["base_url_set"] is True
    assert "pw-in-env" not in resp.text and "team-a" not in resp.text and "example.com" not in resp.text


async def test_whoever_signs_up_gets_no_base_url(client, auth_on, monkeypatch):
    """Sign-up makes every new user the admin of their own new tenant."""
    monkeypatch.setattr(settings, "llm_base_url", WITH_LOGIN)
    monkeypatch.setattr(settings, "signup_enabled", True)
    name = f"u{uuid.uuid4().hex[:10]}"
    signup = await client.post("/api/auth/signup", json={
        "name": name, "email": f"{name}@test.local", "password": "a-test-password-1",
        "company_name": f"org-{name}",
    })
    assert signup.status_code in (200, 201), signup.text
    token = signup.json()["access_token"]

    resp = await client.get("/api/settings/llm", headers={"Authorization": f"Bearer {token}"})

    assert resp.json()["data"]["base_url"] is None
    assert "pw-in-env" not in resp.text and "example.com" not in resp.text


@pytest.mark.parametrize(("base_url", "shown"), [
    (WITH_LOGIN, "https://llm-gateway.corp.example.com/team-a/v1"),
    ("https://user@llm.example.com/v1", "https://llm.example.com/v1"),
    ("https://:token-in-env@llm.example.com", "https://llm.example.com"),
    ("https://a@b@llm.example.com/v1?x=@y", "https://llm.example.com/v1?x=@y"),
    ("http://[::1]:11434/v1", "http://[::1]:11434/v1"),
    ("https://llm.example.com/@team/v1", "https://llm.example.com/@team/v1"),
    ("", ""),
    # Nothing a provider could use: whatever it holds could be the password.
    ("http:///u:pw-in-env@h.example.com", None),
    ("http://u:pw-in-env\uff20h.example.com/", None),
    ("http://u:pw-in-env%40h.example.com/", None),
    ("not a url pw-in-env", None),
])
async def test_the_platform_admin_never_reads_a_login_from_the_env_or_an_old_row(client, signed_in, monkeypatch, base_url, shown):
    monkeypatch.setattr(settings, "llm_base_url", base_url)
    signed_in(Role.ADMIN)
    resp = await client.get("/api/settings/llm")
    assert resp.json()["data"]["base_url"] == shown
    assert "pw-in-env" not in resp.text and "token-in-env" not in resp.text


@pytest.mark.parametrize("role", [Role.ADMIN, Role.VIEWER])
async def test_a_read_only_demo_with_auth_off_shows_no_one(client, signed_in, monkeypatch, role):
    """With auth off the default user is an admin: an anonymous visitor would read the whole URL."""
    monkeypatch.setattr(settings, "llm_base_url", "https://proxy.corp.example.com/team-a/v1")
    monkeypatch.setattr(settings, "read_only_demo", True)
    monkeypatch.setattr(settings, "auth_enabled", False)
    signed_in(role)
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] is None


async def test_the_platform_admin_reads_it_in_a_demo_with_auth_on_and_a_visitor_doesnt(client, auth_on, monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "https://proxy.corp.example.com/team-a/v1")
    monkeypatch.setattr(settings, "read_only_demo", True)
    platform_admin = await _signed_in(Role.ADMIN, PLATFORM_TENANT)
    assert (await client.get("/api/settings/llm", headers=platform_admin)).json()["data"]["base_url"] == (
        "https://proxy.corp.example.com/team-a/v1"
    )
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] is None


async def test_with_auth_off_the_install_reads_its_own_whole_base_url(client, monkeypatch, as_platform_admin):
    monkeypatch.setattr(settings, "llm_base_url", "https://llm.example.com/v1")
    assert (await client.get("/api/settings/llm")).json()["data"]["base_url"] == "https://llm.example.com/v1"


@pytest.mark.parametrize("stored", ["https://svc:pw-in-row@llm.example.com/v1", "https://llm.example.com/t/pw-in-row/v1?key=pw-in-row"])
async def test_the_settings_log_line_says_only_that_a_base_url_is_set(
    client, auth_on, fake_llm_server, llm_settings_restored, monkeypatch, caplog, stored,
):
    """A row saved before the check, or a key in the path or query: what load_from_db logs at INFO."""
    resp = await client.put(
        "/api/settings/llm", headers=await _signed_in(Role.ADMIN, PLATFORM_TENANT),
        json={"provider": "openai", "model": "m", "api_key": "a-key", "base_url": fake_llm_server.url},
    )
    assert resp.status_code == 200, resp.text
    await storage.db.execute("UPDATE llm_settings SET base_url = $1 WHERE id = 1", (stored,))
    await storage.db.commit()

    with caplog.at_level(logging.INFO, logger="agenttel_server.platform.llm.settings_store"):
        assert await LLMSettingsStore().load_from_db(storage.db) is True

    assert "base_url=(set)" in caplog.text
    assert "pw-in-row" not in caplog.text and "llm.example.com" not in caplog.text


async def test_a_base_url_with_a_broken_character_is_a_422(client, auth_on, llm_settings_restored):
    resp = await client.put(
        "/api/settings/llm", headers={**await _signed_in(Role.ADMIN, PLATFORM_TENANT), "Content-Type": "application/json"},
        content=b'{"base_url": "https://gateway.test/\\ud800"}',
    )
    assert resp.status_code == 422, resp.text
