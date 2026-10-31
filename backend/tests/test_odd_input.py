"""Odd input never makes a 500, and is never answered back.

    a request that fails validation ──▶ 422 with no ``input`` (ingest: 400, see test_ingest_*)
    a channel_type or channel id with NUL ──▶ 422 (body) or 404 (path): Postgres text can't hold it
    an offset Postgres can't read ──▶ 422
    bad text in the LLM provider, model or fallback ──▶ 422, and nothing is assigned

Every input here came from an attack on the channel APIs and PUT /api/settings/llm. No
send can leave: every name fails to resolve, and the socket guard in conftest.py stops
anything else.
"""

from __future__ import annotations

import asyncio
import json
import socket
from unittest.mock import AsyncMock

import pytest
from fastapi.exceptions import RequestValidationError
from httpx import ASGITransport, AsyncClient

from agenttel_server.auth import dependencies
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform import destinations
from agenttel_server.platform.llm import base as llm_base

JSON = {"content-type": "application/json"}
CHANNEL_APIS = ("/api/notifications/channels", "/api/notification-channels")
CHANNEL_TYPES = ("webhook", "slack", "email", "pagerduty", "in_app")

CONFIG_VALUES = [
    r'{"x": NaN}', r'{"x": Infinity}', r'{"x": -Infinity}', r'{"x": 1e999}', r'{"smtp_port": NaN}', r'{"smtp_port": 1e999}',
    r'{"url": NaN}', r'{"headers": {"a": NaN}}', r'{"headers": [["a", 1e999]]}',
    r'{"x": "a\u0000b"}', r'{"from_address": "\u0000"}', r'{"url": "https://example.com/\u0000"}', r'{"a\u0000b": 1}',
    r'{"headers": {"X-A": "a\u0000b"}}', r'{"smtp_host": "a\u0000b.example.com"}', r'{"secret": "\u0000"}',
    r'{"x": "\ud800"}', r'{"\ud800": 1}', r'{"x": {"y": ["\ud800"]}}', r'{"url": "https://example.com/\ud800"}',
    r'{"headers": {"X-A": "\ud800"}}', r'{"headers": {"\ud800": "a"}}', r'{"smtp_host": "\ud800.example.com"}',
    r'{"url": "http://' + "1" * 5000 + r'/"}', r'{"smtp_host": "' + "9" * 5000 + r'"}', r'{"url": "http://1.' + "9" * 5000 + r'/"}',
    r'{"url": "http://0x' + "f" * 5000 + r'/"}', r'{"url": "http://0' + "7" * 5000 + r'/"}',
    r'{"url": "http://' + "a" * 70 + r'.example.com/"}', r'{"url": "http://' + "a." * 200 + r'com/"}', r'{"smtp_host": "' + "a" * 70 + r'.example.com"}',
    r'{"url": "http://[' + "1:" * 50 + r':1]/"}', r'{"url": "http://[::ffff:' + "1" * 5000 + r']/"}',
    r'{"url": "http://%ff/"}', r'{"url": "http://­/"}', r'{"url": "http:// /"}', r'{"url": "http://.。/"}', r'{"url": "http://xn--/"}',
    r'{"url": "http://xn--a/"}', r'{"url": "http://xn--é.com/"}',
    r'{"smtp_host": "xn--"}', r'{"smtp_host": "­"}', r'{"smtp_host": ".."}', r'{"smtp_host": " "}', r'{"smtp_host": "[::1"}',
    r'{"smtp_host": "[::1]"}', r'{"smtp_host": "[]"}', r'{"smtp_host": 1}', r'{"smtp_host": 1.5}', r'{"smtp_host": true}',
    r'{"smtp_host": false}', r'{"smtp_host": 0}', r'{"smtp_host": []}', r'{"smtp_host": {}}', r'{"smtp_host": ["a"]}',
    r'{"url": 1}', r'{"url": false}', r'{"url": 0}', r'{"url": []}', r'{"url": ["http://example.com"]}', r'{"url": {"a":1}}',
    r'{"url": null}', r'{"url": ""}', r'{"webhook_url": 1}', r'{"webhook_url": {"a":1}}', r'{"webhook_url": null, "url": null}',
    r'{"url": "https://a.example.com", "webhook_url": "https://b.example.com"}',
    r'{"headers": 1}', r'{"headers": "x"}', r'{"headers": []}', r'{"headers": [[]]}', r'{"headers": [["a"]]}', r'{"headers": [null]}',
    r'{"headers": [{"name":1,"value":2}]}', r'{"headers": {"":"x"}}', r'{"headers": {"a":null}}', r'{"headers": {"a":{"b":1}}}',
    r'{"to": 1}', r'{"to": [1]}', r'{"to": [[]]}', r'{"recipients": {}}', r'{"recipients": [null]}', r'{"channel_name": {"a":1}}', r'{"channel": 5}',
    r'{"use_tls": null}', r'{"use_tls": []}', r'{"verify_ssl": {}}', r'{"smtp_port": -1}', r'{"smtp_port": 99999999999999999999}',
    r'{"smtp_port": "abc"}', r'{"smtp_port": [1]}', r'{"secret": 5}', r'{"secret": []}', r'{"secret": {"a":1}}',
    r'{"username": 1, "password": 2}', r'{"from_address": 1}',
]

BAD_BODIES = [
    b"", b"null", b"[]", b"1", b'"x"', b"{", b"\xff\xfe", b'{"config": "\\ud800"}', b'{"config": ["\\ud800"], "channel_type":"webhook"}',
    b'{"channel_type": "\\ud800", "config": {}}', b'{"channel_type": ["\\ud800"], "config": {}}', b'{"channel_type": "a\\u0000b", "config": {}}',
    b'{"channel_type": "webhook", "enabled": "\\ud800", "config": {}}', b'{"channel_type": "webhook", "enabled": NaN, "config": {}}',
    b'{"name":"n","channel_type": "webhook", "config": NaN}', b'{"channel_type":"' + b"x" * 200000 + b'","config":{}}',
    b'{"name": "\\ud800", "channel_type": "webhook", "config": {}}', b'{"name": "a\\u0000", "channel_type": "webhook", "config": {}}',
    b'{"name": ["\\ud800"], "channel_type": "webhook", "config": {}}', b'{"name": "n", "channel_type": "\\ud800", "config": {}}',
    b'{"name": "n", "channel_type": "webhook", "config": "\\ud800"}',
    b'{"channel_type":"webhook","config":' + b"[" * 100000 + b"]" * 100000 + b"}",
    b'{"channel_type":"webhook","config":{"x":' + b'{"a":' * 100000 + b"1" + b"}" * 100000 + b"}}",
    b'{"channel_type":"webhook","config":{"x":' + b"9" * 5000 + b"}}",
]

PATCH_BODIES = [
    b'{"name":"\\ud800"}', b'{"name":"a\\u0000"}', b'{"enabled":"\\ud800"}', b'{"config":"\\ud800"}', b'{"config":{"x":"\\ud800"}}',
    b'{"name":5}', b'{"enabled":null,"config":null,"name":null}',
]

ODD_PATH_IDS = ("%00", "a%00b", "%ED%A0%80", "%FF", "..%2f..%2f", "%0a", "'", "1;drop")

ODD_QUERIES = (
    "channel_type=%00", "enabled=x", "limit=-1", "limit=99999999999999999999", "offset=-1", "offset=99999999999999999999",
    "sort_by=%00", "sort_by=x;drop", "sort_order=x", "channel_type=%ED%A0%80", "channel_type=" + "x" * 20000,
)

SAVED_BEFORE = [
    {"url": 1}, {"url": ["x"]}, {"url": "http://127.0.0.1/"}, {"url": "not a url"}, {"url": "http://" + "1" * 5000},
    {"url": "https://example.com", "headers": 5}, {"url": "https://example.com", "headers": {"Host": "x"}},
    {"url": "https://example.com", "secret": 5}, {"url": "https://example.com", "headers": {"X": "é中"}},
    {"webhook_url": 5}, {"webhook_url": "http://10.0.0.1"}, {"url": "http://10.0.0.1"},
    {"webhook_url": "https://example.com", "channel": {"a": 1}}, {"webhook_url": "https://example.com", "channel_name": 5},
    {"smtp_host": 5}, {"smtp_host": ["a"]}, {"smtp_host": "10.0.0.1"}, {"smtp_host": "mail.example.com", "smtp_port": {"a": 1}},
    {"smtp_host": "mail.example.com", "smtp_port": 99999999}, {"smtp_host": "mail.example.com", "to": 5},
    {"smtp_host": "mail.example.com", "recipients": [None]}, {"smtp_host": "mail.example.com", "from_address": 5},
    {"smtp_host": "mail.example.com", "username": 1}, {},
]

LLM_BODIES = [
    b"", b"null", b"[]", b"\xff", b'{"base_url": "\\ud800"}', b'{"base_url": ["\\ud800"]}', b'{"base_url": 1}',
    b'{"base_url": "https://h.example.com/\\ud800"}', b'{"base_url": "https://\\ud800/"}', b'{"base_url": "https://h.example.com/\\u0000"}',
    b'{"base_url": "https://h\\u0000.example.com/"}', b'{"base_url": "http://' + b"1" * 5000 + b'/"}', b'{"base_url": "http://' + b"a" * 70 + b'.com/"}',
    b'{"base_url":"http://[::1"}', b'{"base_url":"http://[::1]:99999"}',
    b'{"provider": "\\ud800"}', b'{"provider": "a\\u0000"}', b'{"provider": 1}', b'{"model": "\\ud800"}', b'{"model": "a\\u0000"}',
    b'{"api_key": "\\ud800"}', b'{"api_key": "a\\u0000b"}', b'{"api_key": "a\\nb"}', b'{"api_key": "\\u00e9"}', b'{"api_key": ["x"]}',
    b'{"fallback_provider": "\\ud800"}', b'{"fallback_provider": "a\\u0000"}', b'{"background_agents_enabled": "\\ud800"}',
    b'{"background_agents_enabled": NaN}', b'{"provider": "' + b"x" * 200000 + b'"}', b'{"api_key": "' + b"x" * 2000000 + b'"}',
]

_LLM_FIELDS = ("llm_provider", "llm_model", "llm_api_key", "llm_base_url", "llm_anthropic_base_url", "llm_fallback_provider", "llm_background_agents_enabled")


def _short(value: bytes | str) -> str:
    text = value if isinstance(value, str) else value.decode("latin-1")
    return ascii(text[:40])


@pytest.fixture
async def odd_client(isolated_test_tenant):
    """Answers a 500 as a 500, rather than raising what caused it."""
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as client:
        yield client


@pytest.fixture
def no_name_resolves(monkeypatch):
    def lookup(host: str) -> list[str]:
        raise socket.gaierror(socket.EAI_NONAME, "no such name")

    monkeypatch.setattr(destinations, "_lookup", lookup)


@pytest.fixture
def llm_settings_kept(monkeypatch, isolated_test_tenant):
    """This test's tenant is the install's own, and the LLM settings are put back after it."""
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    for name in _LLM_FIELDS:
        monkeypatch.setattr(settings, name, getattr(settings, name))
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(llm_base, "_provider", llm_base._provider)
    monkeypatch.setattr(llm_base, "_provider_generation", llm_base._provider_generation)
    # A body that sets a key tests it: this provider answers no one.
    provider = AsyncMock()
    provider.complete = AsyncMock(side_effect=RuntimeError("no provider in this test"))
    monkeypatch.setattr(llm_base, "_create_provider", lambda name: provider)


def _raw(body: dict, config: str) -> bytes:
    return (json.dumps(body)[:-1] + ', "config": ' + config + "}").encode("utf-8", "surrogatepass")


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("config", CONFIG_VALUES, ids=_short)
async def test_an_odd_config_is_refused_or_saved_and_nothing_after_it_fails(odd_client, no_name_resolves, api, config):
    client = odd_client
    extra = {"name": "n"} if api == CHANNEL_APIS[1] else {}
    failures: list[tuple] = []
    for channel_type in CHANNEL_TYPES:
        created = await client.post(api, content=_raw({**extra, "channel_type": channel_type}, config), headers=JSON)
        if created.status_code >= 500:
            failures.append(("create", channel_type, created.status_code))
        if created.status_code not in (200, 201):
            continue
        channel_id = created.json()["data"]["id"]
        for method, path in (
            ("GET", f"{api}/{channel_id}"), ("GET", api), ("POST", f"{api}/{channel_id}/test"), ("GET", f"{api}/{channel_id}"),
        ):
            answer = await client.request(method, path)
            if answer.status_code >= 500:
                failures.append((method, path.replace(channel_id, "ID"), channel_type, answer.status_code))
        edited = await client.patch(f"{api}/{channel_id}", content=_raw({}, config), headers=JSON)
        if edited.status_code >= 500:
            failures.append(("edit", channel_type, edited.status_code))
        for method in ("GET", "DELETE"):
            answer = await client.request(method, f"{api}/{channel_id}")
            if answer.status_code >= 500:
                failures.append((method, "after the edit", channel_type, answer.status_code))
    assert failures == []


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("body", BAD_BODIES, ids=_short)
async def test_a_bad_channel_body_is_never_a_500(odd_client, api, body):
    created = await odd_client.post(api, content=body, headers=JSON)
    assert created.status_code < 500
    saved = await odd_client.post(api, json={"name": "n", "channel_type": "webhook", "config": {"url": "https://example.com/x"}})
    edited = await odd_client.patch(f"{api}/{saved.json()['data']['id']}", content=body, headers=JSON)
    assert edited.status_code < 500


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("body", PATCH_BODIES, ids=_short)
async def test_a_bad_channel_edit_is_never_a_500(odd_client, api, body):
    saved = await odd_client.post(api, json={"name": "n", "channel_type": "webhook", "config": {"url": "https://example.com/x"}})
    edited = await odd_client.patch(f"{api}/{saved.json()['data']['id']}", content=body, headers=JSON)
    assert edited.status_code < 500


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("channel_id", ODD_PATH_IDS)
async def test_an_odd_channel_id_is_not_found(odd_client, api, channel_id):
    for method, path in (
        ("GET", f"{api}/{channel_id}"), ("PATCH", f"{api}/{channel_id}"), ("DELETE", f"{api}/{channel_id}"),
        ("POST", f"{api}/{channel_id}/test"),
    ):
        answer = await odd_client.request(method, path, json={"enabled": True} if method == "PATCH" else None)
        assert answer.status_code < 500, (method, path)


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("method", ["GET", "PATCH", "DELETE", "POST"])
async def test_a_channel_id_with_nul_is_a_404(odd_client, api, method):
    path = f"{api}/a%00b" + ("/test" if method == "POST" else "")
    answer = await odd_client.request(method, path, json={"enabled": True} if method == "PATCH" else None)
    assert answer.status_code == 404


async def test_a_channel_type_with_nul_is_a_422_and_saves_nothing(odd_client):
    api = CHANNEL_APIS[0]
    answer = await odd_client.post(api, content=b'{"channel_type": "a\\u0000b", "config": {}}', headers=JSON)
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "invalid_config"
    assert answer.json()["error"]["field"] == "channel_type"
    assert (await odd_client.get(api)).json()["data"] == []


async def test_a_channel_type_with_nul_is_a_422_on_the_other_api_too(odd_client):
    answer = await odd_client.post(
        CHANNEL_APIS[1], content=b'{"name": "n", "channel_type": "a\\u0000b", "config": {}}', headers=JSON,
    )
    assert answer.status_code == 422


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("query", ODD_QUERIES, ids=_short)
async def test_an_odd_channel_list_query_is_never_a_500(odd_client, api, query):
    assert (await odd_client.get(f"{api}?{query}")).status_code < 500


@pytest.mark.parametrize("path", [
    "/api/notifications/channels?offset=99999999999999999999",
    "/api/notifications?offset=99999999999999999999",
    "/api/notifications/inbox?offset=99999999999999999999",
    "/api/notifications/channels?channel_type=%00",
    "/api/notifications?channel_type=%00",
    "/api/notifications?status=%00",
])
async def test_what_postgres_cant_read_in_a_list_query_is_a_422(odd_client, path):
    assert (await odd_client.get(path)).status_code == 422


@pytest.mark.parametrize("channel_type", ["webhook", "slack", "email", "pagerduty", "weird"])
async def test_a_row_saved_before_these_rules_breaks_nothing(odd_client, no_name_resolves, channel_type):
    api = CHANNEL_APIS[0]
    ids = []
    for position, config in enumerate(SAVED_BEFORE):
        channel = NotificationChannel(id=f"odd-{position}-{channel_type}", channel_type=channel_type, config=config)
        await storage.save_channel(channel)
        ids.append(channel.id)
    assert (await odd_client.get(f"{api}?limit=200")).status_code == 200
    for channel_id in ids:
        for method, path, body in (
            ("POST", f"{api}/{channel_id}/test", None), ("PATCH", f"{api}/{channel_id}", {"enabled": False}),
            ("PATCH", f"{api}/{channel_id}", {"config": {"zz": "1"}}), ("GET", f"{api}/{channel_id}", None),
        ):
            answer = await odd_client.request(method, path, json=body)
            assert answer.status_code < 500, (method, path, body, channel_type)


# ---------------------------------------------------------------------------
# What a refused request answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "body"), [
    ("/api/notifications/channels", b'{"channel_type": "webhook", "enabled": NaN, "config": {}}'),
    ("/api/notification-channels", b'{"name": "n", "channel_type": "webhook", "config": NaN}'),
])
async def test_a_refused_value_can_be_rendered(odd_client, path, body):
    answer = await odd_client.post(path, content=body, headers=JSON)
    assert answer.status_code == 422
    assert isinstance(answer.json()["detail"], list)
    assert all("input" not in error for error in answer.json()["detail"])


@pytest.mark.parametrize(("path", "body"), [
    ("/api/notifications/channels", b'{"channel_type": ["\\ud800"], "config": {}}'),
    ("/api/notifications/channels", b'{"channel_type": "webhook", "enabled": "\\ud800", "config": {}}'),
    ("/api/notification-channels", b'{"name": ["\\ud800"], "channel_type": "webhook", "config": {}}'),
])
async def test_half_a_surrogate_pair_is_refused_when_the_body_is_read(odd_client, path, body):
    answer = await odd_client.post(path, content=body, headers=JSON)
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "invalid_input"


async def test_a_submitted_password_isnt_answered_back(odd_client):
    """A missing field reports the whole body as its input."""
    answer = await odd_client.post("/api/auth/login", json={"password": "my-secret-password", "extra": "x"})
    assert answer.status_code == 422
    assert "my-secret-password" not in answer.text
    assert [error["loc"] for error in answer.json()["detail"]] == [["body", "username"]]
    assert answer.json()["detail"][0]["msg"] == "Field required"


async def test_an_ingest_body_that_fails_validation_is_still_a_400(odd_client):
    answer = await odd_client.post("/v1/traces", content=b'{"resourceSpans": 5}', headers=JSON)
    assert answer.status_code == 400


def test_a_key_in_the_body_that_cant_be_rendered_doesnt_break_the_answer():
    """``loc`` can carry a key from the body: half a surrogate pair there breaks the answer too."""
    from starlette.requests import Request

    from agenttel_server.api.telemetry_errors import _invalid_body

    error = {"type": "string_type", "loc": ("body", "labels", "\ud800"), "msg": "Input should be a valid string", "input": 1}
    request = Request({"type": "http", "method": "POST", "path": "/api/x", "headers": []})
    answer = asyncio.run(_invalid_body(request, RequestValidationError([error])))
    assert answer.status_code == 422
    assert json.loads(answer.body)["detail"] == [
        {"type": "string_type", "loc": ["body", "labels", "?"], "msg": "Input should be a valid string"},
    ]


# ---------------------------------------------------------------------------
# PUT /api/settings/llm
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", LLM_BODIES, ids=_short)
async def test_a_bad_llm_settings_body_breaks_neither_the_save_nor_the_next_read(odd_client, llm_settings_kept, body):
    saved = await odd_client.put("/api/settings/llm", content=body, headers=JSON)
    assert saved.status_code < 500
    assert (await odd_client.get("/api/settings/llm")).status_code == 200


@pytest.mark.parametrize("field", ["provider", "model", "fallback_provider"])
@pytest.mark.parametrize("text", ["\\ud800", "a\\udfffb"])
async def test_half_a_pair_in_llm_text_changes_nothing(odd_client, llm_settings_kept, field, text):
    before = {name: getattr(settings, name) for name in _LLM_FIELDS}
    body = f'{{"model": "a-good-model", "background_agents_enabled": false, "{field}": "{text}"}}'
    answer = await odd_client.put("/api/settings/llm", content=body.encode(), headers=JSON)
    assert answer.status_code == 422
    assert answer.json()["error"]["code"] == "invalid_input"
    assert {name: getattr(settings, name) for name in _LLM_FIELDS} == before


@pytest.mark.parametrize("field", ["provider", "model", "fallback_provider"])
@pytest.mark.parametrize("text", ["\\u0000", "a\\u0000b", "a\\nb", "a\\u0007", "x" * 201])
async def test_bad_llm_text_is_refused_before_anything_is_assigned(odd_client, llm_settings_kept, field, text):
    before = {name: getattr(settings, name) for name in _LLM_FIELDS}
    body = f'{{"model": "a-good-model", "background_agents_enabled": false, "{field}": "{text}"}}'
    answer = await odd_client.put("/api/settings/llm", content=body.encode(), headers=JSON)
    assert answer.status_code == 422
    assert answer.json()["error"] == {
        "code": "invalid_llm_setting", "message": f"{field} must be plain text", "field": field,
    }
    assert {name: getattr(settings, name) for name in _LLM_FIELDS} == before


@pytest.mark.parametrize(("field", "value"), [("model", "gpt-4o-mini"), ("model", ""), ("provider", "openai"), ("fallback_provider", "")])
async def test_plain_llm_text_is_still_saved(odd_client, llm_settings_kept, field, value):
    answer = await odd_client.put("/api/settings/llm", json={field: value})
    assert answer.status_code == 200
    assert answer.json()["data"][field] == value
