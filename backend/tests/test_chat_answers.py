"""Ask Agent with no LLM key: one sentence for each kind of question, from what the pages read.

    question ──▶ question_kind (its words; the first kind when it has two) ──▶ one sentence
      what needs you   the Decisions page's two reads, then each SLO's last hour  "Needs you: ..."
      SLOs burning     each SLO's last hour, measured from the store as its page   "1 of 3 SLOs burns ..."
      waiting          GET /api/approvals (50) + pending SLO proposals (200)       "8 decisions are waiting: ..."
      connect an app                                                               "Point an OpenTelemetry ..."
      deploy safety    the Error Budget agent's answer for the services named     "Safe to deploy checkout"
      anything else                                                                "Without an LLM key I ..."

It used to send back the whole context for every question: up to 250 lines, enums by name.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.api import chat as chat_module
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.llm.base import LLMNotConfiguredError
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
NONE_BURNING = "No SLO burns above 1×, the sustainable rate, over the last 1 h."
NO_BUDGETS = "No budgets yet. Accept an SLO proposal to start one."

# A fresh install, as the README's quick start leaves it: 3 services and 8 availability proposals waiting.
FRESH = [
    ("accounts", "GET /me"), ("accounts", "POST /login"),
    ("checkout", "GET /orders/{id}"), ("checkout", "POST /checkout"), ("checkout", "POST /payments"),
    ("storefront", "GET /products"), ("storefront", "GET /products/{id}"), ("storefront", "POST /cart"),
]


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


async def _decisions_page_count(client: AsyncClient, headers: dict[str, str] | None = None) -> int:
    """The Decisions page's count, read as useDecisionQueue.ts reads it."""
    approvals = (await client.get("/api/approvals", headers=headers or {})).json()["data"]
    proposals = (await client.get("/api/slos/proposals?status=pending&limit=200", headers=headers or {})).json()["data"]
    return len([a for a in approvals if a["status"] in ("pending", "pending_approval")]) + len(
        [p for p in proposals if p["status"] == "pending"]
    )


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


async def test_a_fresh_install_gets_one_sentence_for_each(ask, client: AsyncClient):
    await _fresh_install()

    assert await ask(FOCUS) == (
        "Needs you: 8 SLO proposals are waiting for accounts · GET /me, accounts · POST /login, "
        "checkout · GET /orders/{id} and 5 more, in Decisions."
    )
    assert await ask(BURNING) == "No SLOs yet. 8 proposals are waiting in Decisions."
    assert await ask(PENDING) == "8 decisions are waiting: 8 SLO proposals on 3 services, in Decisions."
    assert await _decisions_page_count(client) == 8
    assert await ask(CONNECT) == (
        "Point an OpenTelemetry exporter at the ingest service with your ingest key. Settings → Connect your app has both."
    )
    assert await ask(DEPLOY) == NO_BUDGETS
    assert await ask(WHY) == BUILT_IN_RULES


async def test_with_nothing_waiting_or_burning_each_says_so(ask):
    await storage.save_service(Service(name="checkout", tier="standard"))

    assert await ask(FOCUS) == "Nothing needs you right now."
    assert await ask(BURNING) == "No SLOs yet."
    assert await ask(PENDING) == "Nothing is waiting for you."
    assert await ask(DEPLOY) == NO_BUDGETS


async def test_with_no_telemetry_yet_anything_else_says_how_to_send_some(ask):
    reply = await ask(WHY)

    assert reply.startswith("No telemetry yet. To get started:")
    assert "Point an OpenTelemetry exporter at the ingest service" in reply


# --- what's waiting: the Decisions page's two reads ---------------------------------------------


async def test_the_decisions_are_counted_as_the_decisions_page_counts_them(ask, client: AsyncClient):
    # More agent requests than GET /api/approvals' default page of 50, which is what the page lists
    for i in range(52):
        await storage.save_approval(_request(f"Freeze deploys to service {i}"))
    await storage.save_approval(_request("An approved freeze", ApprovalStatus.APPROVED))
    for operation in ("GET /a", "GET /b", "GET /c"):
        await storage.save_slo_proposal(_proposal("checkout", operation))
    await storage.save_slo_proposal(_proposal("checkout", "GET /dismissed", status="rejected"))

    page = await _decisions_page_count(client)
    reply = await ask(PENDING)

    assert page == 53
    assert reply == "53 decisions are waiting: 3 SLO proposals on checkout and 50 agent requests, in Decisions."
    assert await ask(FOCUS) == (
        "Needs you: 3 SLO proposals are waiting for checkout · GET /a, checkout · GET /b and checkout · GET /c; "
        "50 agent requests are waiting for your answer, in Decisions."
    )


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
    await storage.save_slo_budget(SloBudget(slo_id=slos["checkout"].id, budget_remaining=0.2, burn_rate=9.0))

    sentence = "1 of 3 SLOs burns above 1×, the sustainable rate, over the last 1 h: storefront · GET /products availability at 1.45×."
    assert await ask(BURNING) == sentence
    assert await ask(FOCUS) == f"Needs you: {sentence}"


async def test_none_burning_says_so(ask, store):
    await seed_operation("checkout", "POST /pay")
    await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
    await write_traffic(store, "checkout", "POST /pay", requests=10_000, errors=10)  # exactly 1×: not above

    assert await ask(BURNING) == NONE_BURNING
    assert await ask(FOCUS) == "Nothing needs you right now."


async def test_a_burn_that_shows_as_1x_is_not_above_it(ask, store):
    """1.003× shows as "1×", so it isn't said to burn above 1×; 1.006× shows as "1.01×", and is."""
    await seed_operation("checkout", "POST /pay")
    await save_slo(SloType.AVAILABILITY, 0.999, "checkout", "POST /pay")
    await write_traffic(store, "checkout", "POST /pay", requests=100_000, errors=100.3)  # 1.003×

    assert await ask(BURNING) == NONE_BURNING
    assert await ask(FOCUS) == "Nothing needs you right now."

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


async def test_needs_you_names_the_decisions_then_the_slos_burning(ask, store):
    await _three_slos(store)
    await storage.save_slo_proposal(_proposal("checkout", "GET /orders/{id}"))
    await storage.save_approval(_request("Freeze deploys to checkout"))

    assert await ask(FOCUS) == (
        "Needs you: 1 SLO proposal is waiting for checkout · GET /orders/{id}; 1 agent request is waiting for your "
        "answer, in Decisions; 1 of 3 SLOs burns above 1×, the sustainable rate, over the last 1 h: "
        "storefront · GET /products availability at 1.45×."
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
    assert await ask("Is it safe to deploy storefront?") == "Budgets warming up"
    # Too few bad requests to set a zone: its page's answer when no budget can
    await _budget("search", 0.2, low_traffic=True)
    assert await ask("Is it safe to deploy search?") == "No budgets to judge yet"
    # A frozen one, with no SLO: hold, as its page reads a freeze
    await storage.save_service(Service(name="payments", tier="standard"))
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await ask("Should we deploy payments today?") == "Hold deploys to payments"


async def test_a_deploy_question_naming_no_service_gets_what_the_rules_answer(ask, all_agents):
    await _budget("checkout", 0.9)
    assert await ask("Is it safe to deploy inventory?") == BUILT_IN_RULES
    assert await ask("Is it safe to deploy now?") == BUILT_IN_RULES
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

    # With no budget to go by: a service with no SLO has no say beside one the agent judges
    await storage.save_service(Service(name="accounts", tier="standard"))
    await storage.save_service(Service(name="inventory", tier="standard"))
    assert await ask("Is it safe to deploy storefront and accounts?") == "Safe to deploy storefront"
    assert await ask("Is it safe to deploy accounts and inventory?") == NO_BUDGETS
    await _budget("ledger", 0.9, warming_up=True)
    assert await ask("Is it safe to deploy accounts and ledger?") == "Budgets warming up"

    # A frozen one holds, whatever its budget
    await storage.start_deploy_freeze("payments", reason="release train", started_by="alice")
    assert await ask("Is it safe to deploy search and payments?") == "Hold deploys to payments"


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


# --- a key that's set, with a model call that fails -----------------------------------------------


async def test_a_failed_model_call_gets_the_same_sentences_and_anything_else_the_context(client: AsyncClient, monkeypatch):
    def provider():
        raise RuntimeError("the provider timed out")

    monkeypatch.setattr(chat_module, "get_provider", provider)
    await _fresh_install()

    async def send(message: str) -> str:
        resp = await client.post("/api/chat", json={"message": message})
        assert resp.status_code == 200, resp.text
        return resp.json()["data"]["reply"]

    assert await send(PENDING) == "8 decisions are waiting: 8 SLO proposals on 3 services, in Decisions."
    assert await send(FOCUS) == (
        "Needs you: 8 SLO proposals are waiting for accounts · GET /me, accounts · POST /login, "
        "checkout · GET /orders/{id} and 5 more, in Decisions."
    )
    # Not "Without an LLM key": a key is set. Anything else gets the reply from the context, as before.
    why = await send(WHY)
    assert why.startswith("Here's the relevant data I found:\n\nSERVICES:")
    assert "Without an LLM key" not in why


# --- with a key: the model's prompt is the context, as it was ---------------------------------------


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
        f"User question: {FOCUS}\n\nCurrent platform data:\n{context}\n\n"
        "Answer the user's question based on the data above. If the data doesn't contain\n"
        "enough information, say what's missing and suggest what the user should do\n"
        '(e.g. "seed demo data", "start the SLO agent").'
    ]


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

    assert await send(FOCUS) == "Nothing needs you right now."
    assert await send(BURNING) == "No SLOs yet."
    assert await send(PENDING) == "Nothing is waiting for you."
    assert await send(DEPLOY) == NO_BUDGETS
