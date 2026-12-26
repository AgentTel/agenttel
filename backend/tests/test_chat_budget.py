"""Chat spends the install's LLM key only within each tenant's token budget, and only for an operator or admin.

Chat called the model for anyone signed in, viewer included, with no token budget: the background agents'
budgets (LLM_BUDGET_PER_AGENT_HOURLY and _DAILY) never applied to it. Each tenant's chat now has those budgets
of its own, and a viewer's question is answered by the built-in rules, as other model calls a person starts
(an agent's dry run) need the operator role.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.api import chat as chat_module
from agenttel_server.auth.jwt import JWTManager
from agenttel_server.auth.models import Role, UserCreate
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import LLMNotConfiguredError

QUESTION = "Why did checkout get slower this morning?"


class Model:
    """A model that answers every call, each costing ``tokens``."""

    def __init__(self, tokens: int = 400) -> None:
        self.calls = 0
        self.tokens = tokens

    async def complete(self, **_: object):
        self.calls += 1
        half = self.tokens // 2
        return type("Reply", (), {"content": "Written answer.", "usage": {"input_tokens": half, "output_tokens": half}})()


@pytest.fixture
def model(monkeypatch) -> Model:
    answering = Model()
    monkeypatch.setattr(chat_module, "get_provider", lambda: answering)
    return answering


ESTIMATE = 200  # what each call holds while it runs, in these tests (the real one: test_the_hold_is_what_the_provider_sends)


@pytest.fixture
async def auth_on(monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(chat_module, "_estimated_tokens", lambda _llm, _prompt: ESTIMATE)
    await auth_storage.initialize(storage.db)
    usage_tracker.reset_chat_tokens()
    yield
    usage_tracker.reset_chat_tokens()


async def _tenant() -> str:
    tenant_id = f"cb-{uuid.uuid4().hex[:10]}"
    await storage.save_tenant(tenant_id, tenant_id, tenant_id, datetime.now(timezone.utc).isoformat())
    return tenant_id


async def _signed_in(tenant: str, role: Role) -> dict[str, str]:
    name = f"u{uuid.uuid4().hex[:10]}"
    user = await auth_storage.create_user(UserCreate(
        username=name, email=f"{name}@example.com", password="a-long-enough-password", role=role, tenant_id=tenant,
    ))
    token = JWTManager(settings.jwt_secret_key).create_access_token(user.id, name, role.value, tenant)
    return {"Authorization": f"Bearer {token}"}


async def _ask(client: AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post("/api/chat", json={"message": QUESTION}, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["reply"]


# --- who the model answers -----------------------------------------------------------------------


async def test_a_viewer_is_answered_by_the_rules(client: AsyncClient, auth_on, model):
    reply = await _ask(client, await _signed_in(await _tenant(), Role.VIEWER))
    assert model.calls == 0
    assert reply.startswith(chat_module.CHAT_NEEDS_OPERATOR)


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.ADMIN])
async def test_an_operator_or_admin_is_answered_by_the_model(client: AsyncClient, auth_on, model, role):
    assert await _ask(client, await _signed_in(await _tenant(), role)) == "Written answer."
    assert model.calls == 1


async def test_with_no_key_a_viewer_gets_the_answer_everyone_gets_without_one(client: AsyncClient, auth_on, monkeypatch):
    def no_key():
        raise LLMNotConfiguredError()

    monkeypatch.setattr(chat_module, "get_provider", no_key)
    reply = await _ask(client, await _signed_in(await _tenant(), Role.VIEWER))
    assert chat_module.CHAT_NEEDS_OPERATOR not in reply


# --- the budget, per tenant ----------------------------------------------------------------------


async def test_a_tenant_past_its_hourly_budget_gets_the_rules(client: AsyncClient, auth_on, model, monkeypatch):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 1000)
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    tenant = await _tenant()
    operator = await _signed_in(tenant, Role.OPERATOR)
    replies = [await _ask(client, operator) for _ in range(4)]  # 400 tokens each: past 1000 after the third
    assert replies[:3] == ["Written answer."] * 3
    assert replies[3].startswith(chat_module.CHAT_BUDGET_SPENT)
    assert model.calls == 3


async def test_another_tenant_keeps_its_own_budget(client: AsyncClient, auth_on, model, monkeypatch):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 400)
    spent, other = await _tenant(), await _tenant()
    spender = await _signed_in(spent, Role.OPERATOR)
    await _ask(client, spender)
    assert (await _ask(client, spender)).startswith(chat_module.CHAT_BUDGET_SPENT)
    assert await _ask(client, await _signed_in(other, Role.OPERATOR)) == "Written answer."


async def test_the_daily_budget_holds_too(client: AsyncClient, auth_on, model, monkeypatch):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 0)
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 400)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    await _ask(client, operator)
    assert (await _ask(client, operator)).startswith(chat_module.CHAT_BUDGET_SPENT)


async def test_no_budget_means_no_limit(client: AsyncClient, auth_on, model, monkeypatch):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 0)
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    for _ in range(5):
        assert await _ask(client, operator) == "Written answer."


async def test_a_model_reply_without_usage_costs_nothing_counted(client: AsyncClient, auth_on, monkeypatch):
    class Bare:
        async def complete(self, **_: object):
            return type("Reply", (), {"content": "Written answer."})()

    monkeypatch.setattr(chat_module, "get_provider", lambda: Bare())
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", ESTIMATE + 100)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    assert await _ask(client, operator) == "Written answer."
    assert await _ask(client, operator) == "Written answer."


# --- questions asked at once ---------------------------------------------------------------------


class SlowModel(Model):
    """A model whose calls all wait until ``go`` is set, so they overlap."""

    def __init__(self) -> None:
        super().__init__()
        self.started = 0
        self.go = asyncio.Event()

    async def complete(self, **kwargs: object):
        self.started += 1
        await self.go.wait()
        return await super().complete(**kwargs)


async def test_questions_asked_at_once_dont_overrun_the_budget(client: AsyncClient, auth_on, monkeypatch, caplog):
    """Each call holds an estimate of its tokens while it runs, and one is made only if its own fits beside
    them, so questions asked at once can't together spend past the budget. The others are told chat is
    busy, not that the budget is spent, and nothing is logged as spent."""
    slow = SlowModel()
    monkeypatch.setattr(chat_module, "get_provider", lambda: slow)
    monkeypatch.setattr(chat_module, "_estimated_tokens", lambda _llm, _prompt: 600)
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 1000)
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    asking = [asyncio.create_task(_ask(client, operator)) for _ in range(5)]
    while slow.started < 1:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)  # the others have had their turn to ask by now
    slow.go.set()
    replies = await asyncio.gather(*asking)
    assert slow.started == 1
    assert replies.count("Written answer.") == 1
    assert sum(reply.startswith(chat_module.CHAT_BUSY) for reply in replies) == 4
    assert "LLM token budget" not in caplog.text


async def test_a_call_that_fails_gives_its_estimate_back(client: AsyncClient, auth_on, monkeypatch):
    class Failing:
        async def complete(self, **_: object):
            raise RuntimeError("the provider is down")

    monkeypatch.setattr(chat_module, "get_provider", lambda: Failing())
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 1000)
    tenant = await _tenant()
    operator = await _signed_in(tenant, Role.OPERATOR)
    await _ask(client, operator)
    assert usage_tracker.chat_tokens_held(tenant) == 0
    monkeypatch.setattr(chat_module, "get_provider", lambda: Model())
    assert await _ask(client, operator) == "Written answer."


async def test_a_call_whose_estimate_doesnt_fit_what_is_left_isnt_made(client: AsyncClient, auth_on, model, monkeypatch, caplog):
    """Past what's used plus this call's own estimate there's too little left for it, held calls or not. The
    budget isn't used up, so it isn't said to be, nor logged as spent."""
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", ESTIMATE + 300)  # room for one 400-token call
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    assert await _ask(client, operator) == "Written answer."
    reply = await _ask(client, operator)  # 400 used of 500, and this one would hold 200
    assert reply.startswith(chat_module.CHAT_BUDGET_SHORT)
    assert "has used" not in reply
    assert model.calls == 1
    assert "LLM token budget" not in caplog.text


async def test_the_budget_is_logged_as_spent_once_the_tokens_used_reach_it(client: AsyncClient, auth_on, model, monkeypatch, caplog):
    monkeypatch.setattr(settings, "llm_budget_per_agent_hourly", 400)  # one 400-token call reaches it
    monkeypatch.setattr(settings, "llm_budget_per_agent_daily", 0)
    operator = await _signed_in(await _tenant(), Role.OPERATOR)
    assert await _ask(client, operator) == "Written answer."
    assert (await _ask(client, operator)).startswith(chat_module.CHAT_BUDGET_SPENT)
    assert "used its hourly LLM token budget: 400/400" in caplog.text


def test_the_hold_is_what_the_provider_sends():
    """The Anthropic provider sends at least 16,000 max_tokens, thinking included: a chat call is held at
    that, through the resilient wrapper, not at the 1,024 chat asks for."""
    from agenttel_server.platform.llm.anthropic import MIN_MAX_TOKENS, AnthropicProvider
    from agenttel_server.platform.llm.base import max_tokens_sent
    from agenttel_server.platform.llm.resilience import ResilientLLMProvider

    anthropic = AnthropicProvider()
    assert anthropic.max_tokens_sent(chat_module.CHAT_MAX_TOKENS) == MIN_MAX_TOKENS
    wrapped = ResilientLLMProvider(primary=Model(), fallback=anthropic)
    assert max_tokens_sent(wrapped, chat_module.CHAT_MAX_TOKENS) == MIN_MAX_TOKENS  # a call may go to either
    assert max_tokens_sent(Model(), chat_module.CHAT_MAX_TOKENS) == chat_module.CHAT_MAX_TOKENS
    estimate = chat_module._estimated_tokens(wrapped, "a question")
    assert estimate > MIN_MAX_TOKENS
