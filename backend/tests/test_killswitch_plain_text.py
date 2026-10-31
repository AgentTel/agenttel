"""The kill switch shows only plain sentences: in GET /api/settings/llm and the llm_disabled event, to every tenant.

Whatever a caller hands disable() or trip(), and whatever an older row holds.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest

from agenttel_server.auth import dependencies
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.llm_status import FAILURE_MESSAGES, LlmFailureReason
from agenttel_server.platform.llm import base as llm_base
from agenttel_server.platform.llm.killswitch import LLMDisabledError, LLMKillswitch, get_killswitch
from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider
from agenttel_server.ws.events import event_bus

RAW = "AuthenticationError: Incorrect API key sk-ant-secretsecret123 PROVIDERTEXTMARK"
SENTENCES = set(FAILURE_MESSAGES.values())


@pytest.fixture
def published(monkeypatch):
    events: list[tuple[str, dict, bool]] = []

    async def publish(event_type, data, agent_id=None, tenant_id=None, broadcast=False):
        events.append((event_type, data, broadcast))

    monkeypatch.setattr(event_bus, "publish", publish)
    return events


@pytest.fixture
def llm_key(monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "test-placeholder-key")


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    await auth_storage.initialize(storage.db)


async def _signed_in(role: Role, tenant: str) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, password="a-test-password-1", email=f"{name}@test.local", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


def _assert_plain(text: str) -> None:
    assert "PROVIDERTEXTMARK" not in text and "sk-ant" not in text


@pytest.mark.parametrize(("code", "sentence"), [
    ("invalid_key", "The provider rejected the API key"),
    ("quota", "The provider's quota or billing limit was reached"),
    ("other", "The provider returned an error"),
    ("not-a-code", "The provider returned an error"),
])
async def test_disable_given_a_raw_reason_keeps_only_a_plain_sentence(published, code, sentence):
    ks = LLMKillswitch()
    await ks.disable(RAW, reason_code=code)
    assert ks.reason == sentence
    assert ks.status()["reason"] == sentence
    assert ks.status()["reason_code"] == ("other" if code == "not-a-code" else code)
    assert published[0][0] == "llm_disabled"
    assert published[0][1]["reason"] == sentence
    _assert_plain(str(published[0][1]))
    await LLMKillswitch()._persist_to_db()


def test_trip_given_a_raw_reason_keeps_only_a_plain_sentence():
    ks = LLMKillswitch()
    ks.trip("invalid_key", RAW)
    assert ks.reason == "The provider rejected the API key"


def test_every_sentence_we_wrote_stays_as_it_is():
    for reason, sentence in FAILURE_MESSAGES.items():
        ks = LLMKillswitch()
        ks.trip(reason.value, sentence)
        assert ks.reason == sentence


async def test_the_event_a_failed_call_publishes_is_plain_and_goes_to_everyone(published):
    class _Error(Exception):
        status_code = 401

    provider = AsyncMock()
    provider.complete = AsyncMock(side_effect=_Error(RAW))
    config = ResilienceConfig(max_retries=1, base_delay=0.001, max_delay=0.01, timeout_seconds=5.0)
    with pytest.raises(RuntimeError):
        await ResilientLLMProvider(provider, config=config, generation=llm_base.get_provider_generation()).complete("s", "u")
    await get_killswitch().settled()

    event = next(data for kind, data, _ in published if kind == "llm_disabled")
    assert event["reason"] in SENTENCES and event["reason_code"] == "invalid_key"
    assert next(broadcast for kind, _, broadcast in published if kind == "llm_disabled") is True
    _assert_plain(str(event))
    await LLMKillswitch()._persist_to_db()


class _FakeSocket:
    """What the event bus sends to: a client of one tenant."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def send_json(self, data: dict) -> None:
        self.sent.append(json.dumps(data))


async def test_every_tenants_websocket_gets_the_plain_sentence():
    """The real bus, with a client on each of two tenants: the event is for the whole install."""
    ours, theirs = _FakeSocket(), _FakeSocket()
    event_bus._clients[ours] = "tenant-a"
    event_bus._clients[theirs] = "tenant-b"
    try:
        await LLMKillswitch().disable(RAW, reason_code="invalid_key")
    finally:
        del event_bus._clients[ours], event_bus._clients[theirs]
        await LLMKillswitch()._persist_to_db()
    for socket in (ours, theirs):
        assert len(socket.sent) == 1
        assert "The provider rejected the API key" in socket.sent[0]
        _assert_plain(socket.sent[0])


@pytest.mark.parametrize("same_tenant", [True, False])
@pytest.mark.parametrize("role", [Role.ADMIN, Role.VIEWER])
async def test_settings_show_every_tenant_the_plain_sentence(client, auth_on, llm_key, published, role, same_tenant):
    await get_killswitch().disable(RAW, reason_code="invalid_key")
    tenant = dependencies.PLATFORM_TENANT if same_tenant else f"t-{uuid.uuid4().hex[:8]}"
    try:
        answer = await client.get("/api/settings/llm", headers=await _signed_in(role, tenant))
    finally:
        await LLMKillswitch()._persist_to_db()
    assert answer.status_code == 200
    data = answer.json()["data"]
    assert data["llm_disabled_reason"] == "The provider rejected the API key"
    assert data["status"]["message"] == "The provider rejected the API key"
    _assert_plain(answer.text)


@pytest.mark.parametrize("code", [None, "", "invalid_key", "not-a-code"], ids=repr)
async def test_a_row_saved_with_raw_text_is_rewritten_whatever_its_code(code):
    db = storage.db
    await db.execute(
        "UPDATE llm_killswitch SET disabled=true, reason=$1, reason_code=$2, disabled_at=now(), first_failed_at=NULL WHERE id=1",
        (RAW, code),
    )
    await db.commit()
    try:
        ks = LLMKillswitch()
        await ks.load_from_db(db)
        assert ks.reason in SENTENCES
        _assert_plain(ks.reason)
        row = await (await db.execute("SELECT reason, reason_code FROM llm_killswitch WHERE id=1")).fetchone()
        assert row[0] in SENTENCES
        assert row[1] in {reason.value for reason in LlmFailureReason}
    finally:
        await LLMKillswitch()._persist_to_db()


async def test_a_row_thats_not_disabled_doesnt_keep_raw_text():
    db = storage.db
    await db.execute(
        "UPDATE llm_killswitch SET disabled=false, reason=$1, reason_code=NULL, disabled_at=NULL, first_failed_at=NULL WHERE id=1",
        (RAW,),
    )
    await db.commit()
    ks = LLMKillswitch()
    await ks.load_from_db(db)
    assert ks.reason == ""
    row = await (await db.execute("SELECT reason FROM llm_killswitch WHERE id=1")).fetchone()
    assert row[0] == ""


def test_the_error_a_gated_call_raises_is_plain():
    ks = LLMKillswitch()
    ks.trip("quota", RAW)
    assert str(LLMDisabledError(ks.reason)) == "The provider's quota or billing limit was reached"


async def test_the_persist_task_is_kept_until_it_ends_and_can_be_waited_for():
    """It runs on the loop every test shares: conftest waits for it, so it can't write the row during the next test."""
    ks = get_killswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    ks.persist_in_background()
    assert ks._background
    await ks.settled()
    assert not ks._background
    row = await (await storage.db.execute("SELECT disabled, reason_code FROM llm_killswitch WHERE id=1")).fetchone()
    assert tuple(row) == (True, "quota")
    await LLMKillswitch()._persist_to_db()


def test_persist_in_background_with_no_loop_leaves_no_coroutine_behind():
    ks = LLMKillswitch()
    ks.trip("quota", FAILURE_MESSAGES[LlmFailureReason.QUOTA])
    with pytest.raises(RuntimeError):
        ks.persist_in_background()
    assert not ks._background


@pytest.mark.timeout(5, func_only=True)
async def test_settled_returns_when_a_task_has_finished_and_its_callback_is_still_queued():
    """A finished task leaves ``_background`` by a done callback, which needs the loop to run.

    A gather of finished tasks completes without giving the loop a turn, so ``settled`` used to
    spin here for good. It took a test's task finishing just before the teardown's first step.
    """
    switch = LLMKillswitch()

    async def finishes_at_once() -> None:
        return None

    switch._in_background(finishes_at_once())
    await asyncio.sleep(0)  # the task's step ran just before this one: its callback is queued for the next turn
    assert all(task.done() for task in switch._background)
    assert switch._background

    await switch.settled()

    assert not switch._background
