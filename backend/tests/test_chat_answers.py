"""Ask Agent's answers from built-in rules: one sentence for each kind of question, from what the pages read.

    question ──▶ question_kind (its words; the first kind when it has two) ──▶ one sentence
      what needs you   the Report's Needs-you list, from the Report itself          "Needs you: ..."
      SLOs burning     each SLO's last hour, measured from the store as its page   "1 of 3 SLOs burns ..."
      waiting          every pending proposal and agent request, as the Report     "8 decisions are waiting: ..."
      connect an app                                                               "Point an OpenTelemetry ..."
      deploy safety    the Error Budget agent's answer for the services named     "Safe to deploy checkout"
                       naming none, a line per service needing care, then per     "- Hold deploys to checkout"
                       group: safe, warming up, not judged yet
      anything else    with no key                                                 "Without an LLM key I ..."

With a key whose model call failed, each starts with "The LLM didn't answer: <reason>.", the reason in the
LLM settings' words, and anything else says what the rules answer and where to test the key. Only with no key
does a deploy question naming no service get an answer for every service.

It used to send back the whole context for every question: up to 250 lines, enums by name.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.api import chat as chat_module
from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.llm_status import FAILURE_MESSAGES, LlmFailureReason
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.llm.base import (
    LLMNotConfiguredError,
    LLMResponse,
    get_provider_generation,
)
from agenttel_server.platform.llm.killswitch import get_killswitch
from agenttel_server.platform.llm.prompting import fenced_json
from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import save_slo, seed_operation, write_traffic

# The chat's suggested questions (ChatPanel.tsx, FALLBACK_QUESTIONS), and the two others the fresh-install
# test asked, then one of no kind.
FOCUS, BURNING, PENDING = "What should I focus on?", "Which SLOs are burning?", "Any pending approvals?"
CONNECT, DEPLOY, WHY = "How do I connect my own app?", "Is it safe to deploy checkout?", "Why did checkout's errors go up?"

BUILT_IN_RULES = (
    "Without an LLM key I answer from built-in rules: what needs you, which SLOs are burning, what's waiting, "
    "how to connect an app and whether it's safe to deploy a service. Add an LLM key in Settings for written answers."
)
# After "The LLM didn't answer: <reason>.", for a question of no kind
RULES_WITH_A_KEY = (
    "I answer from built-in rules: what needs you, which SLOs are burning, what's waiting, how to connect an app "
    "and whether it's safe to deploy a service. Check it with Test connection in Settings → LLM."
)
NO_TELEMETRY = (
    "No telemetry yet. To get started:\n"
    "1. Point an OpenTelemetry exporter at the ingest service with your ingest key; Settings → Connect your app "
    "has both. Or run the demo traffic: `docker compose --profile demo up -d`\n"
    "2. Wait a minute for services to appear, then ask me again."
)
NOTHING = "Nothing needs you right now."
NONE_BURNING = "No SLO burns above 1×, the sustainable rate, over the last 1 h."
NO_BUDGETS = "No budgets yet. Accept an SLO proposal to start one."


# The Error Budget agent's page's verdict while budgets warm up, and when none can set a zone, as sentences
def warming_up(services: str, starts: str) -> str:
    return (
        f"Budgets warming up for {services}: no deploy advice yet. "
        f"A few hours of data swing too much to judge; advice and warnings start {starts}."
    )


def none_to_judge(services: str) -> str:
    return f"No budgets to judge yet for {services}: too few slow or failed requests, or under 24 h of history."


# A fresh install, as the README's quick start leaves it: 3 services and 8 availability proposals waiting.
FRESH = [
    ("accounts", "GET /me"), ("accounts", "POST /login"),
    ("checkout", "GET /orders/{id}"), ("checkout", "POST /checkout"), ("checkout", "POST /payments"),
    ("storefront", "GET /products"), ("storefront", "GET /products/{id}"), ("storefront", "POST /cart"),
]
FRESH_NEEDS_YOU = (
    "Needs you: 8 SLO proposals are waiting for accounts · GET /me, accounts · POST /login, "
    "checkout · GET /orders/{id} and 5 more, in Decisions."
)
FRESH_WAITING = "8 decisions are waiting: 8 SLO proposals on 3 services, in Decisions."


@pytest.fixture
def no_key(monkeypatch):
    def provider():
        raise LLMNotConfiguredError()

    monkeypatch.setattr(chat_module, "get_provider", provider)


@pytest.fixture
def ask(no_key, client: AsyncClient):
    async def send(message: str, headers: dict[str, str] | None = None) -> str:
        resp = await client.post("/api/chat", json={"message": message}, headers=headers or {})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    return send


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    """The SLO tests' stores: the in-memory one, and Postgres's, CI's default here."""
    if request.param == "memory":
        return request.getfixturevalue("memory_telemetry_store")
    return telemetry_store


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def _proposal(service: str, operation: str, slo_type: SloType = SloType.AVAILABILITY, status: str = "pending") -> SloProposal:
    target = 0.999 if slo_type == SloType.AVAILABILITY else 250.0
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=service, operation_name=operation, slo_type=slo_type,
        proposed_target=target, reasoning="baseline + headroom", observed_baseline=target, headroom_pct=0.0, status=status,
    )


def _request(description: str, status: ApprovalStatus = ApprovalStatus.PENDING) -> ApprovalRequest:
    return ApprovalRequest(
        id=str(ULID()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="freeze_deploys",
        description=description, reasoning="Because", risk_level="high", params={"service": "checkout"}, status=status,
    )


async def _fresh_install() -> None:
    for service in ("accounts", "checkout", "storefront"):
        await storage.save_service(Service(name=service, tier="standard"))
    for service, operation in FRESH:
        await storage.save_slo_proposal(_proposal(service, operation))


async def _slo_with_budget(service: str, operation: str, remaining: float, slo_type: SloType = SloType.AVAILABILITY) -> SloDefinition:
    """An SLO on a service that's sending, its budget saved as the SLO agent saves it."""
    await seed_operation(service, operation)
    slo = await save_slo(slo_type, 0.999 if slo_type == SloType.AVAILABILITY else 300.0, service, operation)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=1.01))
    return slo


async def _report(client: AsyncClient) -> dict:
    """The Report as its page reads it: its default range, the last 7 days."""
    resp = await client.get("/api/report")
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


# --- which kind a question is ------------------------------------------------------------------


def test_each_question_lands_on_its_kind():
    kind = chat_module.question_kind
    # The three the chat suggests, then the two others the fresh-install test asked
    assert [kind(q) for q in (FOCUS, BURNING, PENDING)] == ["needs_you", "burning", "waiting"]
    assert [kind(q) for q in (CONNECT, DEPLOY)] == ["connect", "deploy"]
    assert kind(WHY) is None
    # Words in passing don't make one: a deploy that went out, a service's connections
    assert kind("Why did errors go up after the deploy?") is None
    assert kind("Why can't checkout connect to the database?") is None
    assert kind("What decisions are waiting?") == "waiting"


@pytest.mark.parametrize(("question", "kind"), [
    # Asked in other words
    ("What needs my attention?", "needs_you"),
    ("What's the burn rate of checkout?", "burning"),
    ("Any SLO proposals?", "waiting"),
    ("What's waiting for me?", "waiting"),
    ("Anything pending?", "waiting"),
    ("Anything to approve?", "waiting"),
    ("How do I connect the app?", "connect"),
    ("How do I connect?", "connect"),
    ("How can I hook up my app?", "connect"),
    ("How do I send my telemetry?", "connect"),
    ("Can checkout be deployed?", "deploy"),
    ("May I deploy checkout?", "deploy"),
    ("Deploy checkout?", "deploy"),
    ("Is it safe to ship checkout?", "deploy"),
    ("Am I clear to deploy checkout?", "deploy"),
    ("Is checkout safe to deploy?", "deploy"),
    # Words of a kind in another sense: a service's requests waiting, pending or rejected, a review of its
    # latency, a deploy that went out, a service's own connections, a word inside another word
    ("Why did checkout reject requests?", None),
    ("Why is checkout waiting on the database?", None),
    ("Why are requests pending on checkout?", None),
    ("Can you review checkout's latency?", None),
    ("What is the p99 under review?", None),
    ("Show me a preview of checkout", None),
    ("Can I see deploys for checkout?", None),
    ("Was the last deploy of checkout risky?", None),
    ("Why did the deploy fail? Is it safe to retry?", None),
    ("Why can't checkout connect a socket?", None),
    ("Why can't checkout connect our cache?", None),
    ("Why can't checkout connect?", None),
    ("Does checkout need memory?", None),
    ("Any heartburn?", None),
])
def test_a_question_is_a_kind_by_its_whole_words(question, kind):
    assert chat_module.question_kind(question) == kind


@pytest.mark.parametrize(("question", "first"), [
    ("Any pending approvals I should focus on?", "needs_you"),     # needs you over waiting
    ("Which SLOs are burning, and what should I focus on?", "needs_you"),  # needs you over burning
    ("Which SLOs are burning, and any pending approvals?", "burning"),  # burning over waiting
    ("Any pending approvals before I connect my app?", "waiting"),  # waiting over connect
    ("Is it safe to deploy checkout once I connect my app?", "connect"),  # connect over deploy
    ("Is it safe to deploy checkout while it's burning?", "burning"),  # burning over deploy
])
def test_a_question_of_two_kinds_is_the_first_ones(question, first):
    assert chat_module.question_kind(question) == first


# --- a fresh install ----------------------------------------------------------------------------


async def test_a_fresh_install_gets_one_sentence_for_each(ask):
    await _fresh_install()

    assert await ask(FOCUS) == FRESH_NEEDS_YOU
    assert await ask(BURNING) == "No SLOs yet. 8 proposals are waiting in Decisions."
    assert await ask(PENDING) == FRESH_WAITING
    assert await ask(CONNECT) == (
        "Point an OpenTelemetry exporter at the ingest service with your ingest key. Settings → Connect your app has both."
    )
    assert await ask(DEPLOY) == NO_BUDGETS
    assert await ask(WHY) == BUILT_IN_RULES


async def test_with_nothing_at_all_each_says_so(ask):
    assert await ask(FOCUS) == NOTHING
    assert await ask(BURNING) == "No SLOs yet."
    assert await ask(PENDING) == "Nothing is waiting for you."
    assert await ask(DEPLOY) == NO_BUDGETS


async def test_with_nothing_on_the_reports_list_nothing_needs_you(ask):
    """checkout sends, and its one SLO has most of its budget left: the Report lists nothing."""
    await _slo_with_budget("checkout", "POST /pay", 0.9)

    assert await ask(FOCUS) == NOTHING
    assert await ask(BURNING) == NONE_BURNING
    assert await ask(PENDING) == "Nothing is waiting for you."


async def test_with_no_telemetry_yet_anything_else_says_how_to_send_some(ask):
    assert await ask(WHY) == NO_TELEMETRY


# --- what needs you: the Report's Needs-you list, from the Report --------------------------------

# The last span of a service gone quiet: the Report writes it in UTC, as "3 Sept, 07:05" (report/words.ts, when)
QUIET_SINCE = datetime(2026, 9, 3, 7, 5, tzinfo=timezone.utc)


async def test_needs_you_follows_the_reports_list_in_its_order(ask, client: AsyncClient):
    """The Report's Needs you, in its order (report/words.ts, needsYou): proposals, agent requests, breached,
    at risk, quiet services, then services with no SLO and nothing proposed. Its SLO names, not its detail."""
    await storage.save_service(Service(name="orders", tier="standard"))
    await storage.save_slo_proposal(_proposal("orders", "GET /orders/{id}"))
    await storage.save_approval(_request("Freeze deploys to checkout"))
    await _slo_with_budget("storefront", "GET /products", 0.0)  # spent: breached
    await _slo_with_budget("checkout", "POST /pay", 0.1)  # 25% or less left: at risk
    await storage.save_service(Service(
        name="accounts", tier="standard", first_seen=QUIET_SINCE - timedelta(days=30), last_seen=QUIET_SINCE,
    ))
    await storage.save_service(Service(name="inventory", tier="standard"))  # no SLO, nothing proposed

    reply = await ask(FOCUS)

    assert reply == (
        "Needs you: 1 SLO proposal is waiting for orders · GET /orders/{id}; 1 agent request is waiting for your "
        "answer, in Decisions; storefront · GET /products is breached; checkout · POST /pay is at risk; "
        "accounts has sent nothing since 3 Sept, 07:05; inventory has no SLO."
    )
    # Each from the Report itself
    report = await _report(client)
    summary = report["summary"]
    assert (summary["pending_proposals"], summary["pending_approvals"]) == (1, 1)
    assert {(s["service"], s["status_now"]) for s in report["slos"]} == {("storefront", "breached"), ("checkout", "at_risk")}
    services = {s["name"]: s for s in report["services"]}
    assert services["accounts"]["quiet_since"].startswith("2026-09-03T07:05")
    assert (services["inventory"]["status"], services["inventory"]["pending_proposals"]) == ("no_slo", 0)
    # The burn sentence is the burning question's: here no SLO had a request in the last hour
    assert await ask(BURNING) == NONE_BURNING


async def test_several_of_a_kind_are_named_as_the_report_names_them(ask):
    """Two breached and four at risk, named as the Report's listOf names them; two quiet services, each since its
    own last span; two services with no SLO."""
    await _slo_with_budget("search", "GET /q", 0.0)
    await _slo_with_budget("storefront", "GET /products", 0.0)
    for i in range(1, 5):
        await _slo_with_budget(f"a{i}", f"GET /{i}", 0.1)
    for name, last in (("accounts", QUIET_SINCE), ("ledger", datetime(2026, 1, 2, 23, 59, tzinfo=timezone.utc))):
        await storage.save_service(Service(name=name, tier="standard", first_seen=last - timedelta(days=30), last_seen=last))
    for name in ("inventory", "billing"):
        await storage.save_service(Service(name=name, tier="standard"))

    assert await ask(FOCUS) == (
        "Needs you: search · GET /q and storefront · GET /products are breached; a1 · GET /1, a2 · GET /2, "
        "a3 · GET /3 and 1 more are at risk; accounts has sent nothing since 3 Sept, 07:05; ledger has sent "
        "nothing since 2 Jan, 23:59; billing and inventory have no SLO."
    )


async def test_two_slos_of_one_operation_name_it_once(ask):
    await _slo_with_budget("storefront", "GET /products", 0.0)
    await _slo_with_budget("storefront", "GET /products", 0.0, SloType.LATENCY)

    assert await ask(FOCUS) == "Needs you: storefront · GET /products is breached."


async def test_a_spent_budget_needs_you_and_its_burn_answers_the_burning_question(ask, store):
    """Case B: storefront · GET /products has spent its budget, and burns at 1.45× over the last hour. The
    Report says it's breached; the burn over an hour is the burning question's answer."""
    slos = await _three_slos(store)
    await storage.save_slo_budget(SloBudget(slo_id=slos["storefront"].id, budget_remaining=0.0, burn_rate=1.45))

    assert await ask(FOCUS) == "Needs you: storefront · GET /products is breached."
    assert await ask(BURNING) == (
        "1 of 3 SLOs burns above 1×, the sustainable rate, over the last 1 h: storefront · GET /products availability at 1.45×."
    )


async def test_a_service_with_no_slo_needs_you(ask):
    await storage.save_service(Service(name="checkout", tier="standard"))

    assert await ask(FOCUS) == "Needs you: checkout has no SLO."


async def test_a_store_that_cant_answer_the_report_is_the_apis_503(no_key, client: AsyncClient, monkeypatch):
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    async def unavailable(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    await storage.save_service(Service(name="checkout", tier="standard"))
    monkeypatch.setattr(chat_module, "build_report", unavailable)

    resp = await client.post("/api/chat", json={"message": FOCUS})

    assert resp.status_code == 503


# --- what's waiting: every pending decision, counted as the Report counts it ---------------------


async def test_every_decision_waiting_is_counted_as_the_report_counts_it(ask, client: AsyncClient):
    """73 agent requests and 230 SLO proposals wait: more than a page of either (GET /api/approvals gives 50,
    the Decisions page reads 200 proposals). Both answers give the Report's numbers."""
    for i in range(73):
        await storage.save_approval(_request(f"Freeze deploys to service {i}"))
    await storage.save_approval(_request("An approved freeze", ApprovalStatus.APPROVED))
    for i in range(115):
        for slo_type in (SloType.AVAILABILITY, SloType.LATENCY):
            await storage.save_slo_proposal(_proposal("checkout" if i < 100 else "search", f"GET /op{i:03d}", slo_type))
    await storage.save_slo_proposal(_proposal("checkout", "GET /dismissed", status="rejected"))

    summary = (await _report(client))["summary"]
    assert (summary["pending_proposals"], summary["pending_approvals"]) == (230, 73)
    assert await ask(PENDING) == (
        "303 decisions are waiting: 230 SLO proposals on 2 services and 73 agent requests, in Decisions."
    )
    assert await ask(FOCUS) == (
        "Needs you: 230 SLO proposals are waiting for checkout · GET /op000, checkout · GET /op001, "
        "checkout · GET /op002 and 112 more; 73 agent requests are waiting for your answer, in Decisions."
    )
    assert await ask(BURNING) == "No SLOs yet. 230 proposals are waiting in Decisions."


async def test_one_of_each_is_said_in_the_singular(ask):
    await storage.save_slo_proposal(_proposal("checkout", "POST /pay"))
    await storage.save_slo_proposal(_proposal("checkout", "POST /pay", SloType.LATENCY))  # the same operation
    assert await ask(FOCUS) == "Needs you: 2 SLO proposals are waiting for checkout · POST /pay, in Decisions."
    assert await ask(BURNING) == "No SLOs yet. 2 proposals are waiting in Decisions."

    await storage.save_approval(_request("Freeze deploys to checkout"))
    assert await ask(PENDING) == "3 decisions are waiting: 2 SLO proposals on checkout and 1 agent request, in Decisions."


async def test_a_single_decision(ask):
    await storage.save_slo_proposal(_proposal("checkout", "POST /pay"))
    assert await ask(PENDING) == "1 decision is waiting: 1 SLO proposal on checkout, in Decisions."
    assert await ask(FOCUS) == "Needs you: 1 SLO proposal is waiting for checkout · POST /pay, in Decisions."
    assert await ask(BURNING) == "No SLOs yet. 1 proposal is waiting in Decisions."


async def test_agent_requests_alone(ask):
    await storage.save_approval(_request("Freeze deploys to checkout"))
    assert await ask(PENDING) == "1 decision is waiting: 1 agent request, in Decisions."
    assert await ask(FOCUS) == "Needs you: 1 agent request is waiting for your answer, in Decisions."


# --- SLOs burning: the last hour, measured from the store ------------------------------------------


async def _three_slos(store) -> dict[str, SloDefinition]:
    """storefront · GET /products at 1.45× over the last hour, checkout · POST /pay at 0.5×, and
    accounts · GET /me with no requests at all."""
    for service, operation in (("storefront", "GET /products"), ("checkout", "POST /pay"), ("accounts", "GET /me")):
        await seed_operation(service, operation)
    slos = {
        "storefront": await save_slo(SloType.AVAILABILITY, 0.999, "storefront", "GET /products"),
        "checkout": await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay"),
        "accounts": await save_slo(SloType.AVAILABILITY, 0.999, "accounts", "GET /me"),
    }
    # 14.5 bad of 10,000 against 0.1% allowed: 1.45×
    await write_traffic(store, "storefront", "GET /products", requests=10_000, errors=14.5)
    await write_traffic(store, "checkout", "POST /pay", requests=10_000, errors=5)
    return slos


async def test_the_slos_burning_over_the_last_hour_are_named_at_their_rate(ask, store):
    slos = await _three_slos(store)
    # What a saved budget says is not what's read: the store is
    await storage.save_slo_budget(SloBudget(slo_id=slos["checkout"].id, budget_remaining=0.3, burn_rate=9.0))

    assert await ask(BURNING) == (
        "1 of 3 SLOs burns above 1×, the sustainable rate, over the last 1 h: storefront · GET /products availability at 1.45×."
    )
    # Not on the Report's list: no budget is spent or low
    assert await ask(FOCUS) == NOTHING


async def test_none_burning_says_so(ask, store):
    await seed_operation("checkout", "POST /pay")
    await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
    await write_traffic(store, "checkout", "POST /pay", requests=10_000, errors=10)  # exactly 1×: not above

    assert await ask(BURNING) == NONE_BURNING
    assert await ask(FOCUS) == NOTHING


async def test_a_burn_that_shows_as_1x_is_not_above_it(ask, store):
    """1.003× shows as "1×", so it isn't said to burn above 1×; 1.006× shows as "1.01×", and is."""
    await seed_operation("checkout", "POST /pay")
    await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
    await write_traffic(store, "checkout", "POST /pay", requests=100_000, errors=100.3)  # 1.003×

    assert await ask(BURNING) == NONE_BURNING

    await write_traffic(store, "checkout", "POST /pay", requests=100_000, errors=100.9)  # 201.2 of 200,000: 1.006×
    assert await ask(BURNING) == (
        "1 of 1 SLO burns above 1×, the sustainable rate, over the last 1 h: checkout · POST /pay availability at 1.01×."
    )


async def test_an_hour_with_no_requests_is_not_burning(ask, store):
    """Every request failed three hours ago, and none came since: its last hour has no rate, so it
    isn't burning, however low its budget is. An SLO with no data at all isn't either."""
    await seed_operation("checkout", "POST /pay")
    await seed_operation("accounts", "GET /me")
    await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
    await save_slo(SloType.AVAILABILITY, 0.999, "accounts", "GET /me")
    await write_traffic(store, "checkout", "POST /pay", requests=100, errors=100, at=_ago(hours=3))

    assert await ask(BURNING) == NONE_BURNING


async def test_several_burning_are_listed_fastest_first(ask, store):
    await _three_slos(store)
    await write_traffic(store, "checkout", "POST /pay", requests=10_000, errors=20)  # 25 of 20,000: 1.25×
    await seed_operation("search", "GET /q")
    await save_slo(SloType.AVAILABILITY, 0.99, "search", "GET /q")
    await write_traffic(store, "search", "GET /q", requests=1_000, errors=250)  # 25% against 1%: 25×

    assert await ask(BURNING) == (
        "3 of 4 SLOs burn above 1×, the sustainable rate, over the last 1 h: search · GET /q availability at 25×, "
        "storefront · GET /products availability at 1.45× and checkout · POST /pay availability at 1.25×."
    )


async def test_needs_you_leaves_the_burn_to_the_burning_question(ask, store):
    await _three_slos(store)
    await storage.save_slo_proposal(_proposal("checkout", "GET /orders/{id}"))
    await storage.save_approval(_request("Freeze deploys to checkout"))

    assert await ask(FOCUS) == (
        "Needs you: 1 SLO proposal is waiting for checkout · GET /orders/{id}; 1 agent request is waiting for your "
        "answer, in Decisions."
    )


async def test_a_store_that_cant_answer_is_the_apis_503(no_key, client: AsyncClient, monkeypatch):
    from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError

    async def unavailable(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    await save_slo(SloType.AVAILABILITY, 0.999)
    monkeypatch.setattr(chat_module, "measure_slos", unavailable)

    resp = await client.post("/api/chat", json={"message": BURNING})

    assert resp.status_code == 503


# --- deploy safety: the Error Budget agent's answer -----------------------------------------------


async def _budget(service: str, remaining: float, **over) -> SloDefinition:
    await storage.save_service(Service(name=service, tier="standard"))
    slo = await save_slo(SloType.AVAILABILITY, 0.999, service, "POST /pay")
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=0.5, **over))
    return slo


@pytest.mark.parametrize(("remaining", "frozen", "headline"), [
    (0.9, False, "Safe to deploy checkout"),
    (0.4, False, "Deploy checkout with care"),
    (0.2, False, "Deploy fixes only to checkout"),
    (0.05, False, "Hold deploys to checkout"),
    (0.9, True, "Hold deploys to checkout"),
])
async def test_deploying_a_service_gets_the_error_budget_agents_own_answer(
    ask, client: AsyncClient, all_agents, remaining, frozen, headline,
):
    from agenttel_server.agents.error_budget.policy import deploy_headline

    await _budget("checkout", remaining)
    await _budget("storefront", 0.95)
    if frozen:
        await storage.start_deploy_freeze("checkout", reason="release train", started_by="alice")

    reply = await ask("Is it safe to deploy checkout?")

    assert reply == headline
    # The one its page and its card on Home headline it with, from the insights, and from the one function
    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]
    [row] = [s for s in insights["service_budgets"] if s["service"] == "checkout"]
    assert row["headline"] == reply == deploy_headline("checkout", row["zone"], frozen=row["is_frozen"])
    assert await ask("Can I deploy storefront?") == "Safe to deploy storefront"


async def test_deploying_with_no_budget_to_go_by(ask, all_agents):
    await _budget("checkout", 0.9)
    # A service with no SLO, while others have them
    await storage.save_service(Service(name="accounts", tier="standard"))
    assert await ask("Is it safe to deploy accounts?") == NO_BUDGETS
    # Under 24 h of history: its page's answer while budgets warm up
    await _budget("storefront", 0.9, warming_up=True)
    # With no time to go by: after a day's data
    assert await ask("Is it safe to deploy storefront?") == warming_up("storefront", "after 24 hours of data")
    # Too few bad requests to set a zone: its page's answer when no budget can
    await _budget("search", 0.2, low_traffic=True)
    assert await ask("Is it safe to deploy search?") == none_to_judge("search")
    # A frozen one, with no SLO: hold, as its page reads a freeze
    await storage.save_service(Service(name="payments", tier="standard"))
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await ask("Should we deploy payments today?") == "Hold deploys to payments"


async def test_a_deploy_question_naming_none_of_the_services_answers_for_each_with_an_slo(ask, all_agents):
    await _budget("checkout", 0.9)
    # inventory isn't one of the tenant's services: the question names none
    assert await ask("Is it safe to deploy inventory?") == "Safe to deploy checkout"
    assert await ask("Is it safe to deploy now?") == "Safe to deploy checkout"
    # A name inside another isn't it; a possessive is
    await _budget("checkout-api", 0.05)
    assert await ask("Is it safe to deploy checkout-api?") == "Hold deploys to checkout-api"
    assert await ask("Is checkout's deploy safe?") == "Safe to deploy checkout"


async def test_a_name_inside_a_longer_one_the_question_names_is_that_one(ask, all_agents):
    await _budget("checkout", 0.05)  # held: the answer, were "checkout" in "checkout.v2" counted as named
    await _budget("checkout.v2", 0.9)

    assert await ask("Is it safe to deploy checkout.v2?") == "Safe to deploy checkout.v2"
    assert await ask("Is it safe to deploy checkout?") == "Hold deploys to checkout"


async def test_a_deploy_question_naming_several_services_gets_the_one_that_needs_care_first(ask, all_agents):
    """The Error Budget agent's page answers "Can I deploy?" for several services with the one that needs
    care first (deployAdvice.ts, worstFirst): worst zone, a frozen one's being to hold, then least budget left.
    With every one safe, it names them all. Services it can't judge yet have no say, as on its page."""
    await _budget("checkout", 0.05)  # red
    await _budget("storefront", 0.9)  # green
    await _budget("payments", 0.95)  # green
    await _budget("search", 0.45)  # yellow
    await _budget("cart", 0.3)  # yellow, less left
    await _budget("orders", 0.2)  # orange

    assert await ask("Is it safe to deploy checkout and storefront?") == "Hold deploys to checkout"
    assert await ask("Can I deploy storefront, checkout?") == "Hold deploys to checkout"
    assert await ask("Is it safe to deploy search, orders and payments?") == "Deploy fixes only to orders"
    assert await ask("Is it safe to deploy search and cart?") == "Deploy cart with care"
    assert await ask("Is it safe to deploy storefront and payments?") == "Safe to deploy storefront and payments"
    # Every one safe: each named, however many
    await _budget("shipping", 0.9)
    await _budget("billing", 0.85)
    assert await ask("Is it safe to deploy shipping, storefront, billing and payments?") == (
        "Safe to deploy shipping, storefront, billing and payments"
    )

    # With no budget to go by: a service with no SLO has no say beside one the agent judges
    await storage.save_service(Service(name="accounts", tier="standard"))
    await storage.save_service(Service(name="inventory", tier="standard"))
    assert await ask("Is it safe to deploy storefront and accounts?") == "Safe to deploy storefront"
    assert await ask("Is it safe to deploy accounts and inventory?") == NO_BUDGETS
    await _budget("ledger", 0.9, warming_up=True)
    # Only the ones warming up are named: accounts has no SLO
    assert await ask("Is it safe to deploy accounts and ledger?") == warming_up("ledger", "after 24 hours of data")

    # A frozen one holds, whatever its budget
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await ask("Is it safe to deploy search and payments?") == "Hold deploys to payments"


def _from_now(**delta) -> datetime:
    return datetime.now(timezone.utc) + timedelta(**delta)


async def _warming(service: str, until: datetime | None, operation: str = "POST /pay") -> SloDefinition:
    await storage.save_service(Service(name=service, tier="standard"))
    slo = await save_slo(SloType.AVAILABILITY, 0.999, service, operation)
    await storage.save_slo_budget(
        SloBudget(slo_id=slo.id, budget_remaining=0.9, burn_rate=0.5, warming_up=True, warming_up_until=until),
    )
    return slo


async def test_warming_up_says_when_advice_starts_in_whole_hours_rounded_up(ask, all_agents):
    await _warming("checkout", _from_now(hours=1, minutes=1))
    assert await ask("Is it safe to deploy checkout?") == warming_up("checkout", "in about 2 hours")

    await _warming("storefront", _from_now(hours=22, minutes=30))
    assert await ask("Can I deploy storefront?") == warming_up("storefront", "in about 23 hours")


async def test_warming_up_under_an_hour_says_so(ask, all_agents):
    await _warming("checkout", _from_now(minutes=30))
    assert await ask("Is it safe to deploy checkout?") == warming_up("checkout", "in under an hour")


async def test_warming_up_goes_by_the_earliest_end_among_the_services_named(ask, all_agents):
    await _warming("checkout", _from_now(hours=5, minutes=30))
    await _warming("checkout", _from_now(hours=2, minutes=10), operation="GET /orders")  # its earlier SLO
    await _warming("storefront", _from_now(hours=3, minutes=40))
    await _warming("search", _from_now(minutes=20))  # not named: no say

    assert await ask("Is it safe to deploy checkout?") == warming_up("checkout", "in about 3 hours")
    assert await ask("Is it safe to deploy storefront?") == warming_up("storefront", "in about 4 hours")
    assert await ask("Is it safe to deploy storefront and checkout?") == warming_up("storefront and checkout", "in about 3 hours")
    # One with no time beside one with a time: the time goes
    await _warming("ledger", None)
    assert await ask("Is it safe to deploy ledger and storefront?") == warming_up("ledger and storefront", "in about 4 hours")


async def test_warming_up_goes_only_by_the_ends_of_measured_budgets(ask, all_agents):
    await _warming("checkout", _from_now(hours=4, minutes=30))
    # checkout's second SLO has no measured budget: its end has no say
    slo = await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "GET /orders")
    await storage.save_slo_budget(SloBudget(
        slo_id=slo.id, budget_remaining=0.9, burn_rate=0.5, has_data=False, warming_up=True,
        warming_up_until=_from_now(minutes=10),
    ))
    await _budget("search", 0.2, has_data=False)

    assert await ask("Is it safe to deploy checkout and search?") == warming_up("checkout", "in about 5 hours")


async def test_a_deploy_answer_names_every_service_the_question_names_in_its_order(ask, all_agents):
    """A service the person asked about is never hidden behind "and N more": that's only for services
    a question didn't name, and a deploy answer lists only the ones it did."""
    for service in ("cart", "ledger", "orders", "payments", "billing"):
        await _warming(service, None)
    await _budget("search", 0.2, low_traffic=True)
    await _budget("accounts", 0.3, low_traffic=True)
    await _budget("profile", 0.3, low_traffic=True)
    await _budget("reviews", 0.3, low_traffic=True)
    await storage.save_service(Service(name="inventory", tier="standard"))  # no SLO

    assert await ask("Can I deploy payments, cart, orders and ledger?") == warming_up(
        "payments, cart, orders and ledger", "after 24 hours of data",
    )
    assert await ask("Can I deploy billing, payments, cart, orders and ledger?") == warming_up(
        "billing, payments, cart, orders and ledger", "after 24 hours of data",
    )
    assert await ask("Is it safe to deploy reviews, search, inventory, profile and accounts?") == none_to_judge(
        "reviews, search, profile and accounts",
    )
    # Warming up decides beside a budget too few requests leave without a zone, and names only the ones warming up
    assert await ask("Can I deploy search and ledger?") == warming_up("ledger", "after 24 hours of data")
    # With none warming up: those with an SLO, as named
    assert await ask("Is it safe to deploy search, inventory and accounts?") == none_to_judge("search and accounts")


async def test_a_service_the_agent_judges_still_answers_beside_one_warming_up(ask, all_agents):
    await _budget("checkout", 0.05)
    await _budget("storefront", 0.9)
    await _warming("ledger", _from_now(hours=3))

    assert await ask("Is it safe to deploy ledger and storefront?") == "Safe to deploy storefront"
    assert await ask("Is it safe to deploy ledger and checkout?") == "Hold deploys to checkout"
    await storage.start_deploy_freeze("ledger", reason="release train", started_by="alice")
    assert await ask("Is it safe to deploy ledger?") == "Hold deploys to ledger"


@pytest.mark.parametrize(("left", "starts"), [
    (timedelta(hours=1), "in about an hour"),
    (timedelta(hours=1, microseconds=1), "in about 2 hours"),
    (timedelta(hours=1, minutes=1), "in about 2 hours"),
    (timedelta(hours=2), "in about 2 hours"),
    (timedelta(hours=23, minutes=59), "in about 24 hours"),
    (timedelta(minutes=59, seconds=59), "in under an hour"),
    (timedelta(minutes=1), "in under an hour"),
    (timedelta(0), "in under an hour"),
    (-timedelta(minutes=5), "in under an hour"),  # ended, until the budget is measured again
])
def test_when_advice_starts_rounds_up_to_the_hour(left, starts):
    now = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
    assert chat_module._advice_starts(now + left, now) == starts
    # A time without a zone is UTC's
    assert chat_module._advice_starts((now + left).replace(tzinfo=None), now) == starts


def test_with_no_time_advice_starts_after_a_days_data():
    assert chat_module._advice_starts(None, datetime.now(timezone.utc)) == "after 24 hours of data"


async def test_the_deploy_answer_reads_the_zone_with_the_agents_lines_for_the_service(ask, client: AsyncClient, all_agents):
    """40% left is "with care" by the default lines; the agent keeps checkout's own lines, under which it's red."""
    from agenttel_server.agents.registry import agent_registry

    await _budget("checkout", 0.4)
    await agent_registry.get("error-budget-agent").memory.set(
        "zone_thresholds_checkout", {"green": 0.9, "yellow": 0.6, "orange": 0.45},
    )

    reply = await ask("Is it safe to deploy checkout?")

    assert reply == "Hold deploys to checkout"
    insights = (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]
    [row] = [s for s in insights["service_budgets"] if s["service"] == "checkout"]
    assert (row["zone"], row["headline"]) == ("red", reply)


# --- deploy safety with no service named: a line per service needing care, then one per group ----


def _lines(*answers: str) -> str:
    """Several lines of an answer, as a markdown list: the chat shows replies as markdown."""
    return "\n".join(f"- {a}" for a in answers)


async def test_with_no_service_named_services_warming_up_share_one_line(ask, all_agents):
    """As on the demo stack: three services warming up get one line, the answer to asking about the three by
    name, and no list."""
    await _warming("accounts", _from_now(hours=23, minutes=30))
    await _warming("storefront", _from_now(hours=23, minutes=40))
    await _warming("checkout", _from_now(hours=23, minutes=50))

    reply = await ask("Is it safe to deploy?")

    assert reply == (
        "Budgets warming up for accounts, storefront and checkout: no deploy advice yet. "
        "A few hours of data swing too much to judge; advice and warnings start in about 24 hours."
    )
    assert reply == await ask("Is it safe to deploy accounts, storefront and checkout?")


async def test_with_no_service_named_services_that_are_safe_share_one_line_worst_first(ask, all_agents):
    await _budget("storefront", 0.9)
    await _budget("checkout", 0.7)

    assert await ask("Is it safe to deploy?") == "Safe to deploy checkout and storefront"


async def test_with_no_service_named_mixed_states_group_all_but_those_that_need_care(ask, all_agents):
    """Each service that needs care, frozen ones too, has its own line, worst first (worst zone, a frozen
    one's being to hold, then least budget left, then name); then one line for those safe, worst first; one
    for those warming up and one for those it can't judge yet, each by its oldest SLO. Each line is the answer
    to a question naming just its services. A service with no SLO isn't listed."""
    await _budget("storefront", 0.9)  # met: green
    await _budget("search", 0.45)  # at risk: yellow
    await _budget("orders", 0.2)  # orange
    await _budget("checkout", 0.05)  # breached: red
    await _budget("payments", 0.95)  # green, but frozen
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    await _budget("billing", 0.6, stale_since=_ago(minutes=10))  # stale: its last figures, as for one service
    await _warming("ledger", _from_now(hours=2, minutes=30))  # warming up
    await _warming("accounts", _from_now(hours=5))  # warming up
    await _budget("reviews", 0.3, low_traffic=True)  # too few bad requests to set a zone
    await _budget("profile", 1.0, has_data=False)  # No data
    await storage.save_service(Service(name="inventory", tier="standard"))  # no SLO

    reply = await ask("Is it safe to deploy?")

    assert reply == (
        "- Hold deploys to checkout\n"
        "- Hold deploys to payments\n"
        "- Deploy fixes only to orders\n"
        "- Deploy search with care\n"
        "- Safe to deploy billing and storefront\n"
        "- Budgets warming up for ledger and accounts: no deploy advice yet. "
        "A few hours of data swing too much to judge; advice and warnings start in about 3 hours.\n"
        "- No budgets to judge yet for reviews and profile: too few slow or failed requests, "
        "or under 24 h of history."
    )
    groups = ("checkout", "payments", "orders", "search", "billing and storefront", "ledger and accounts",
              "reviews and profile")
    assert reply == _lines(*[await ask(f"Is it safe to deploy {g}?") for g in groups])


async def test_with_no_service_named_a_service_with_several_slos_reads_as_when_its_named(ask, all_agents):
    """One line per service. Its SLOs combine as they do when it's named: its tightest budget among those
    that can set a zone; one warming up beside one that sets a zone has no say; while all warm up, the
    earliest end among them."""
    await _budget("checkout", 0.9)
    slo = await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "GET /orders")
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.3, burn_rate=0.5))
    await _budget("storefront", 0.9)
    await _warming("storefront", _from_now(minutes=20), operation="GET /products")
    await _warming("ledger", _from_now(hours=5, minutes=30))
    await _warming("ledger", _from_now(hours=1, minutes=30), operation="GET /entries")

    reply = await ask("Is it safe to deploy?")

    assert reply == _lines("Deploy checkout with care", "Safe to deploy storefront", warming_up("ledger", "in about 2 hours"))
    assert reply == _lines(*[await ask(f"Is it safe to deploy {s}?") for s in ("checkout", "storefront", "ledger")])


async def test_with_no_service_named_and_no_slo_it_says_there_are_no_budgets_yet(ask, all_agents):
    assert await ask("Is it safe to deploy?") == NO_BUDGETS
    # Services sending, and proposals waiting, but no SLO yet: the answer for a named service with none
    await _fresh_install()
    assert await ask("Is it safe to deploy?") == NO_BUDGETS
    assert await ask("Is it safe to deploy checkout?") == NO_BUDGETS


async def test_with_no_service_named_a_frozen_service_with_no_slo_still_holds(ask, all_agents):
    await storage.save_service(Service(name="payments", tier="standard"))
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await ask("Is it safe to deploy?") == "Hold deploys to payments"

    await _budget("checkout", 0.9)
    assert await ask("Is it safe to deploy?") == _lines("Hold deploys to payments", "Safe to deploy checkout")


@pytest.mark.parametrize("question", [
    "Is it safe to deploy?",
    "Can I deploy?",
    "Can we ship?",
    "Deploy?",
    "Is it safe to ship now?",
    "Am I clear to deploy?",
    "Should we deploy today?",
    "Is it okay to deploy now?",
    "Go ahead and deploy?",
])
async def test_each_way_of_asking_to_deploy_with_no_service_gets_every_services_answer(ask, all_agents, question):
    await _budget("checkout", 0.05)
    await _budget("storefront", 0.9)

    assert await ask(question) == _lines("Hold deploys to checkout", "Safe to deploy storefront")


async def test_with_no_service_named_other_questions_and_one_service_keep_their_answers(ask, all_agents):
    await _budget("checkout", 0.05)
    await _budget("storefront", 0.9)

    assert await ask("hello") == BUILT_IN_RULES
    assert await ask("Why did the deploy fail? Is it safe to retry?") == BUILT_IN_RULES
    assert await ask("Is it safe to deploy storefront?") == "Safe to deploy storefront"
    assert await ask("Is it safe to deploy checkout and storefront?") == "Hold deploys to checkout"


async def test_a_misspelt_service_name_names_none_of_the_services(ask, all_agents):
    """A name that isn't one of the tenant's services, misspelt or unknown, names none: each service's own
    answer, which names its service."""
    await _budget("storefront", 0.9)
    assert await ask("Is it safe to deploy storefrnt?") == "Safe to deploy storefront"
    assert await ask("Is it safe to deploy paymnts?") == "Safe to deploy storefront"

    await _budget("checkout", 0.05)
    assert await ask("Can I deploy chekout?") == _lines("Hold deploys to checkout", "Safe to deploy storefront")


async def test_with_no_service_named_another_tenants_services_never_reach_the_answer(client: AsyncClient, as_role, no_key, all_agents):
    viewer = await as_role(Role.VIEWER)  # signed in: the tenant is the one in the token
    ours = get_tenant_id()
    theirs = f"test_{uuid.uuid4().hex[:12]}"
    set_tenant_id(theirs)
    try:
        # Their payments is spent and frozen, and their ledger warms up
        await _budget("payments", 0.0)
        await storage.start_deploy_freeze("payments", reason="their freeze", started_by="them")
        await _warming("ledger", _from_now(hours=3))
    finally:
        set_tenant_id(ours)

    async def send(message: str) -> str:
        resp = await client.post("/api/chat", json={"message": message}, headers=viewer)
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    # Ours has no SLO yet
    assert await send("Is it safe to deploy?") == NO_BUDGETS
    await _budget("storefront", 0.9)
    assert await send("Is it safe to deploy?") == "Safe to deploy storefront"
    # Naming their service names none of ours
    assert await send("Is it safe to deploy payments?") == "Safe to deploy storefront"


# --- deploy safety on the first day: a budget still warming up that holds deploys -----------------

# A critical burn alert firing, as the saved budget holds it (firing_alert)
CRITICAL = {
    "severity": "critical", "threshold": 14.4, "long_window_hours": 1.0, "short_window_minutes": 5.0,
    "long_burn_rate": 158.0, "short_burn_rate": 160.0, "covered": True,
}


def held(service: str, left: str = "0%", burn: str = "158×", span: str = "40 minutes of 30 days") -> str:
    """The answer for a service a budget still warming up holds: the red headline, then that budget in a
    freeze's words, and with budget left, that the hold ends with its alert."""
    ends = "" if left == "0%" else " The hold ends when the alert clears, unless the budget is spent by then."
    return (
        f"Hold deploys to {service}. Its budget is down to {left} left (measured over {span}), "
        f"burning at {burn} over the last hour.{ends}"
    )


# A hold's recovery fields with nothing to say: its alert still fires, or its budget was saved with no counts
NO_RECOVERY = {"alert_cleared_at": None, "requests_to_recover": None, "hours_to_recover": None}


async def _holding(
    service: str, remaining: float = 0.0, *, severity: str | None = "critical", operation: str = "POST /pay",
    burn: float = 158.0, **over,
) -> SloDefinition:
    """An SLO 40 minutes into its history, its budget warming up, with a burn alert of ``severity`` firing."""
    await storage.save_service(Service(name=service, tier="standard"))
    slo = await save_slo(SloType.AVAILABILITY, 0.999, service, operation)
    now = datetime.now(timezone.utc)
    await storage.save_slo_budget(SloBudget(**{
        "slo_id": slo.id, "budget_remaining": remaining, "burn_rate": burn, "warming_up": True,
        "warming_up_until": now + timedelta(hours=23, minutes=20), "covered_from": now - timedelta(minutes=40),
        "computed_at": now, "firing_alert": {**CRITICAL, "severity": severity} if severity else None, **over,
    }))
    return slo


async def _insights(client: AsyncClient) -> dict:
    return (await client.get("/api/agents/error-budget-agent/insights")).json()["data"]


async def test_a_warming_budget_with_a_critical_alert_holds_deploys_wherever_its_asked(ask, client: AsyncClient, all_agents):
    """Every checkout order fails, a critical alert fires at 158×, and every budget is still warming up, which
    gave no deploy advice. Its service now holds, named alone, beside a safe one, and
    with none named; the insights give the same headline."""
    await _holding("checkout")
    await _budget("storefront", 0.9)
    await _warming("ledger", _from_now(hours=5))

    assert await ask("Is it safe to deploy checkout?") == held("checkout")
    assert await ask("Is it safe to deploy storefront and checkout?") == held("checkout")
    # Named first or last, the hold beats a safe service
    assert await ask("Can I deploy checkout and storefront?") == held("checkout")
    # None named: a line of its own, worst first, and out of the warming-up group
    assert await ask("Is it safe to deploy?") == _lines(
        held("checkout"), "Safe to deploy storefront", warming_up("ledger", "in about 5 hours"),
    )

    insights = await _insights(client)
    [hold] = insights.get("warming_up_holds") or [None]
    assert hold is not None and (hold["service"], hold["min_budget_remaining"]) == ("checkout", 0.0)
    assert (await ask("Is it safe to deploy checkout?")).startswith(f"{hold['headline']}. ")
    assert hold["headline"] == "Hold deploys to checkout"
    # Warming up is listed as before, and no zone is counted for it
    assert sorted(insights["warming_up_services"]) == ["checkout", "ledger"]
    assert [s["service"] for s in insights["service_budgets"]] == ["storefront"]
    assert insights["summary"]["zone_counts"] == {"green": 1, "yellow": 0, "orange": 0, "red": 0}


@pytest.mark.parametrize(("remaining", "severity", "answer"), [
    (0.0, "critical", held("checkout")),
    (0.4, "critical", held("checkout", left="40.0%")),
    # A high alert with budget left: today's words
    (0.4, "high", warming_up("checkout", "in about 24 hours")),
    (0.4, None, warming_up("checkout", "in about 24 hours")),
])
async def test_only_a_critical_alert_holds_a_warming_budget_with_budget_left(
    ask, client: AsyncClient, all_agents, remaining, severity, answer,
):
    await _holding("checkout", remaining, severity=severity)

    assert await ask("Is it safe to deploy checkout?") == answer
    holds = (await _insights(client)).get("warming_up_holds") or []
    assert [h["service"] for h in holds] == (["checkout"] if answer.startswith("Hold") else [])


@pytest.mark.parametrize(("older", "headline"), [
    (0.9, "Safe to deploy checkout"),
    (0.4, "Deploy checkout with care"),
    (0.2, "Deploy fixes only to checkout"),
])
async def test_a_hold_beats_the_zone_an_older_slo_sets(ask, client: AsyncClient, all_agents, older, headline):
    """An older SLO of the service sets a green, yellow or orange zone; a newer one, still warming up, has a
    critical alert firing: hold, with the warming SLO's reason. Its row keeps its zone and takes the hold's
    headline."""
    await _budget("checkout", older)
    slo = await _holding("checkout", 0.4, operation="POST /orders")

    assert await ask("Is it safe to deploy checkout?") == held("checkout", left="40.0%")
    assert await ask("Is it safe to deploy?") == held("checkout", left="40.0%")

    insights = await _insights(client)
    [row] = insights["service_budgets"]
    assert row["zone"] == {0.9: "green", 0.4: "yellow", 0.2: "orange"}[older]
    assert row["headline"] == "Hold deploys to checkout" != headline
    assert insights.get("warming_up_holds") == [
        {"service": "checkout", "slo_id": slo.id, "headline": "Hold deploys to checkout", "min_budget_remaining": 40.0, **NO_RECOVERY},
    ]


async def test_a_red_zone_or_a_freeze_keeps_its_answer_over_a_hold(ask, client: AsyncClient, all_agents):
    """Guard: a service red by an older SLO, or frozen, holds as it did, in today's words."""
    await _budget("checkout", 0.05)
    await _holding("checkout", 0.0, operation="POST /orders")
    await _budget("payments", 0.9)
    await _holding("payments", 0.0, operation="POST /orders")
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")

    assert await ask("Is it safe to deploy checkout?") == "Hold deploys to checkout"
    assert await ask("Is it safe to deploy payments?") == "Hold deploys to payments"
    insights = await _insights(client)
    assert insights.get("warming_up_holds", []) == []
    assert {r["service"]: r["headline"] for r in insights["service_budgets"]} == {
        "checkout": "Hold deploys to checkout", "payments": "Hold deploys to payments",
    }


async def test_a_frozen_service_with_only_warming_budgets_that_holds_keeps_todays_answer(ask, client: AsyncClient, all_agents):
    """Ask Agent holds a frozen service in today's words; the insights give the hold, for the page, which
    read "Budgets warming up" for it."""
    slo = await _holding("checkout", 0.0)
    await storage.start_deploy_freeze("checkout", reason="release train", started_by="alice")

    assert await ask("Is it safe to deploy checkout?") == "Hold deploys to checkout"
    insights = await _insights(client)
    assert insights["service_budgets"] == []
    assert insights.get("warming_up_holds") == [
        {"service": "checkout", "slo_id": slo.id, "headline": "Hold deploys to checkout", "min_budget_remaining": 0.0, **NO_RECOVERY},
    ]


@pytest.mark.parametrize("budget", [
    pytest.param({"has_data": False}, id="no data"),
    pytest.param({"low_traffic": True}, id="too few bad requests"),
    pytest.param({"warming_up": False, "remaining": 0.9}, id="past its first day, green"),
])
async def test_a_budget_that_cant_hold_keeps_todays_answer(ask, client: AsyncClient, all_agents, budget):
    """Guard: a critical alert on a budget with no data, on one spent by too few bad requests, or on one past
    its first 24 hours that its zone reads green (that zone rule is a change of its own) holds nothing."""
    over = dict(budget)
    remaining = over.pop("remaining", 0.0)
    await _holding("checkout", remaining, **over)
    answers = {
        "has_data": none_to_judge("checkout"),
        "low_traffic": warming_up("checkout", "in about 24 hours"),
        "warming_up": "Safe to deploy checkout",
    }

    assert await ask("Is it safe to deploy checkout?") == answers[next(iter(budget))]
    assert (await _insights(client)).get("warming_up_holds", []) == []


@pytest.mark.parametrize(("burn", "after"), [
    (3.0, "burning at 3× over the last hour."),
    (0.0, "with none of it spent in the last hour."),
    (None, "with no requests in the last hour."),
])
async def test_a_spent_warming_budget_holds_with_no_alert_firing(ask, client: AsyncClient, all_agents, burn, after):
    """An outage in the first minutes spent the budget and no alert fires any more: hold, as a spent budget
    does after the first day, in a freeze's words for its last hour."""
    slo = await _holding("checkout", 0.0, severity=None, burn=burn)
    await _holding("search", 0.0, severity=None, operation="GET /q", low_traffic=True)  # too few bad requests

    assert await ask("Is it safe to deploy checkout?") == (
        f"Hold deploys to checkout. Its budget is down to 0% left (measured over 40 minutes of 30 days), {after}"
    )
    assert await ask("Is it safe to deploy search?") == warming_up("search", "in about 24 hours")
    assert (await _insights(client)).get("warming_up_holds") == [
        {"service": "checkout", "slo_id": slo.id, "headline": "Hold deploys to checkout", "min_budget_remaining": 0.0, **NO_RECOVERY},
    ]


async def test_held_services_rank_as_red_by_the_holding_budget_then_name(ask, client: AsyncClient, all_agents):
    """Among several, a held one ranks as red, by its holding SLO's budget left, then by name; with several
    SLOs holding one service, the least budget left, then the fastest burn, then the one made first."""
    await _holding("payments", 0.0, burn=20.0)
    await _holding("cart", 0.0, burn=30.0)
    await _holding("checkout", 0.3)
    await _budget("orders", 0.2)  # orange
    await _budget("search", 0.05)  # red, 5% left
    # Two SLOs of search hold it too, but its own zone is red: today's words
    await _holding("search", 0.0, operation="POST /orders")
    await _holding("ledger", 0.1, burn=50.0)
    entries = await _holding("ledger", 0.1, burn=90.0, operation="GET /entries")  # the fastest burn names it
    await _holding("ledger", 0.1, burn=90.0, operation="GET /later")  # the same, made later

    assert await ask("Is it safe to deploy?") == _lines(
        held("cart", burn="30×"),
        held("payments", burn="20×"),
        "Hold deploys to search",
        held("ledger", left="10.0%", burn="90×"),
        held("checkout", left="30.0%"),
        "Deploy fixes only to orders",
    )
    assert await ask("Is it safe to deploy orders, checkout and ledger?") == held("ledger", left="10.0%", burn="90×")
    # The same SLO, made first, is the one the insights name
    holds = {hold["service"]: hold["slo_id"] for hold in (await _insights(client))["warming_up_holds"]}
    assert holds["ledger"] == entries.id


# --- a key that's set, with a model call that fails -----------------------------------------------


class _ProviderError(Exception):
    """An SDK error carrying an HTTP status, as anthropic's and openai's do."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def _resilient(primary: AsyncMock) -> ResilientLLMProvider:
    """The provider get_provider() builds around the SDK's: retries, then the killswitch on a failure."""
    return ResilientLLMProvider(
        primary, config=ResilienceConfig(max_retries=1, base_delay=0.001, max_delay=0.01, timeout_seconds=5.0),
        generation=get_provider_generation(),
    )


def _failing(error: Exception) -> ResilientLLMProvider:
    primary = AsyncMock()
    primary.complete = AsyncMock(side_effect=error)
    return _resilient(primary)


@pytest.fixture
def key_set(monkeypatch, client: AsyncClient):
    """A key is set (a placeholder: no provider is called), and the chat's questions go through the client."""
    monkeypatch.setattr(settings, "llm_api_key", "test-placeholder-key")

    async def send(message: str) -> str:
        resp = await client.post("/api/chat", json={"message": message})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    return send


@pytest.mark.parametrize(("error", "label"), [
    (TimeoutError(), "Timed out"),
    (_ProviderError("invalid x-api-key", status_code=401), "Invalid key"),
])
async def test_after_a_failed_model_call_each_reply_says_the_llm_didnt_answer_and_why(
    key_set, client: AsyncClient, monkeypatch, error, label,
):
    monkeypatch.setattr(chat_module, "get_provider", lambda: _failing(error))
    await _fresh_install()

    # The call fails: anything else says what the rules answer, and where to test the key
    assert await key_set(WHY) == f"The LLM didn't answer: {label}. {RULES_WITH_A_KEY}"
    # The failure paused the calls (the killswitch): the next ones aren't made, and say why as the LLM settings do
    status = (await client.get("/api/settings/llm")).json()["data"]["status"]
    assert (status["mode"], status["reason_label"]) == ("paused", label)
    assert await key_set(PENDING) == f"The LLM didn't answer: {label}. {FRESH_WAITING}"
    assert await key_set(FOCUS) == f"The LLM didn't answer: {label}. {FRESH_NEEDS_YOU}"
    assert await key_set(WHY) == f"The LLM didn't answer: {label}. {RULES_WITH_A_KEY}"


async def test_a_failed_call_on_a_kind_of_question_says_why_then_its_sentence(key_set, monkeypatch):
    monkeypatch.setattr(chat_module, "get_provider", lambda: _failing(TimeoutError()))
    await _fresh_install()

    assert await key_set(PENDING) == f"The LLM didn't answer: Timed out. {FRESH_WAITING}"


async def test_while_calls_are_paused_the_reason_is_the_pauses(key_set, monkeypatch):
    """Paused by a rejected key, the calls aren't made: the reason is the one Settings → LLM shows for the
    pause, not one read from the error the pause raises."""
    get_killswitch().trip("invalid_key", FAILURE_MESSAGES[LlmFailureReason.INVALID_KEY])
    answering = AsyncMock()
    answering.complete = AsyncMock(return_value=LLMResponse(content="An answer", model="m", usage={}))
    monkeypatch.setattr(chat_module, "get_provider", lambda: _resilient(answering))
    await _fresh_install()

    assert await key_set(PENDING) == f"The LLM didn't answer: Invalid key. {FRESH_WAITING}"
    answering.complete.assert_not_called()


async def test_with_no_telemetry_yet_a_failed_call_says_why_then_how_to_send_some(key_set, monkeypatch):
    monkeypatch.setattr(chat_module, "get_provider", lambda: _failing(TimeoutError()))

    assert await key_set(WHY) == f"The LLM didn't answer: Timed out. {NO_TELEMETRY}"


async def test_with_no_key_nothing_says_the_llm_didnt_answer(ask):
    await _fresh_install()

    assert await ask(PENDING) == FRESH_WAITING
    assert await ask(WHY) == BUILT_IN_RULES


# --- with a key: the model's prompt carries the context, as fenced JSON -----------------------------


async def test_with_a_key_the_model_gets_the_context_and_its_reply_is_the_answer(client: AsyncClient, monkeypatch):
    sent: list[str] = []

    class Model:
        async def complete(self, *, system_prompt: str, user_message: str, **_: object):
            sent.append(user_message)
            return type("Reply", (), {"content": "Nothing needs you."})()

    monkeypatch.setattr(chat_module, "get_provider", lambda: Model())
    await _fresh_install()

    resp = await client.post("/api/chat", json={"message": FOCUS})

    assert resp.json()["data"]["reply"] == "Nothing needs you."
    context, _, _ = await chat_module._gather_context(FOCUS)
    assert sent == [
        f"User question: {FOCUS}\n\nCurrent platform data:\n{fenced_json(context)}\n\n"
        "Answer the user's question based on the data above. If the data doesn't contain\n"
        "enough information, say what's missing and suggest what the user should do\n"
        '(e.g. "seed demo data", "start the SLO agent").'
    ]


async def test_with_a_key_a_deploy_question_naming_no_service_gets_the_models_answer(client: AsyncClient, monkeypatch, all_agents):
    sent: list[str] = []

    class Model:
        async def complete(self, *, system_prompt: str, user_message: str, **_: object):
            sent.append(user_message)
            return type("Reply", (), {"content": "Hold deploys to checkout."})()

    monkeypatch.setattr(chat_module, "get_provider", lambda: Model())
    await _budget("checkout", 0.05)
    await _budget("storefront", 0.9)

    resp = await client.post("/api/chat", json={"message": "Is it safe to deploy?"})

    assert resp.json()["data"]["reply"] == "Hold deploys to checkout."
    context, _, _ = await chat_module._gather_context("Is it safe to deploy?")
    assert sent == [chat_module._model_message("Is it safe to deploy?", context)]


async def test_after_a_failed_call_a_deploy_question_naming_no_service_keeps_its_reply(key_set, monkeypatch, all_agents):
    """With a key set, the reply after a failed call is the one it was: each service's own answer is for no key.
    A question naming a service still gets its answer after the reason."""
    monkeypatch.setattr(chat_module, "get_provider", lambda: _failing(TimeoutError()))
    why = "The LLM didn't answer: Timed out."

    # No SLO yet, even with a service frozen: no budgets yet
    assert await key_set("Is it safe to deploy?") == f"{why} {NO_BUDGETS}"
    await storage.save_service(Service(name="payments", tier="standard"))
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await key_set("Is it safe to deploy?") == f"{why} {NO_BUDGETS}"

    await _budget("checkout", 0.05)
    await _budget("storefront", 0.9)
    assert await key_set("Is it safe to deploy checkout?") == f"{why} Hold deploys to checkout"
    assert await key_set("Is it safe to deploy?") == f"{why} {RULES_WITH_A_KEY}"
    assert await key_set("Is it safe to deploy inventory?") == f"{why} {RULES_WITH_A_KEY}"


# --- another tenant's data never reaches the answers ---------------------------------------------


async def test_another_tenants_slos_budgets_and_decisions_never_reach_the_answers(client: AsyncClient, as_role, no_key, store):
    viewer = await as_role(Role.VIEWER)  # signed in: the tenant is the one in the token
    ours = get_tenant_id()
    await storage.save_service(Service(name="checkout", tier="standard"))
    theirs = f"test_{uuid.uuid4().hex[:12]}"
    set_tenant_id(theirs)
    try:
        # Their checkout burns at 50× over the last hour, its budget is spent, and it's frozen
        await seed_operation("checkout", "POST /pay")
        slo = await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
        await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.0, burn_rate=50.0))
        await storage.start_deploy_freeze("checkout", reason="their freeze", started_by="them")
        await storage.save_slo_proposal(_proposal("checkout", "GET /theirs"))
        await storage.save_approval(_request("Their freeze"))
    finally:
        set_tenant_id(ours)
    await write_traffic(store, "checkout", "POST /pay", requests=1_000, errors=50, tenant_id=theirs)

    async def send(message: str) -> str:
        resp = await client.post("/api/chat", json={"message": message}, headers=viewer)
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    # Ours has no SLO and nothing proposed; theirs is breached, with a proposal and a request waiting
    assert await send(FOCUS) == "Needs you: checkout has no SLO."
    assert await send(BURNING) == "No SLOs yet."
    assert await send(PENDING) == "Nothing is waiting for you."
    assert await send(DEPLOY) == NO_BUDGETS
