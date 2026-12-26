"""Agent chat endpoint — natural language interface to agents.

With an LLM key, the model answers from the context ``_gather_context`` reads, sent as one fenced JSON
block under a system prompt that says it is data, never instructions (platform/llm/prompting.py): the
names in it are whatever the telemetry sent. Without its answer, each kind of question gets one sentence
from built-in rules, read from what the pages read for the same thing:

    question ──▶ question_kind: the first kind whose words it has, in this order
      what needs you   "What should I focus on?"   the Report's Needs-you list, from the Report itself
      SLOs burning     "Which SLOs are burning?"   each SLO's last hour, measured as its page measures it
      waiting          "Any pending approvals?"    every decision waiting, counted as the Report counts it
      connect an app   "How do I connect my own app?"
      deploy safety    "Is it safe to deploy checkout?"   the Error Budget agent's answer for the services named;
                       "Is it safe to deploy?"            naming none, with no key, a line for each service that
                                                          needs care, then one each for those safe, warming up
                                                          and not judged yet. A budget still warming up holds
                                                          deploys while a critical burn alert fires on it,
                                                          or once it's spent
      anything else    what the rules answer, and where to add a key; with no telemetry yet, how to send some

With a key set, a model call that failed, or one refused while the killswitch pauses calls after a failure,
puts why first, in the words Settings → LLM has for it: "The LLM didn't answer: Timed out." Anything else
then says where to test the key, as does a deploy question naming no service while the tenant has SLOs.

The model spends the install's key, so with one set it answers only an operator or an admin, as an agent's
dry run needs, and only while the tenant's chat is within its token budget (the hourly and daily budget each
agent has, LLM_BUDGET_PER_AGENT_*; usage_tracker.hold_chat_tokens). A call holds an estimate of its tokens
(its prompt, and the max_tokens the provider sends) while it runs, and is made only if that fits beside what's
used and held, so questions asked at once can't all pass the check first. Otherwise the rules answer, after a
sentence saying why: CHAT_NEEDS_OPERATOR, CHAT_BUDGET_SPENT once the tokens used reach the budget,
CHAT_BUDGET_SHORT when what's left is less than one call's estimate, or CHAT_BUSY when only the calls running
stand in the way.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from agenttel_server.agents.error_budget.handlers import hold_reason
from agenttel_server.agents.error_budget.policy import deploy_headline
from agenttel_server.agents.error_budget.service_budgets import (
    ServiceBudget,
    WarmingUpHold,
    summarize,
    warming_up_holds,
    warming_up_services,
    zone_of,
)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.models import ROLE_RANK, Role, UserResponse
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import get_provider, log_llm_fallback
from agenttel_server.models.llm_status import FAILURE_LABELS, LlmFailureReason
from agenttel_server.platform.approval import list_requests
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.llm import usage_tracker
from agenttel_server.platform.llm.base import LLMNotConfiguredError, max_tokens_sent
from agenttel_server.platform.llm.prompting import fenced_json, with_data_rule
from agenttel_server.platform.llm.resilience import classify_llm_error
from agenttel_server.platform.report import build_report, pending_subjects, read_decisions
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.windows import (
    burn_words,
    coverage_span,
    format_burn,
    measured_over_field,
)
from agenttel_server.platform.telemetry.server_values import operation_figure
from agenttel_server.platform.telemetry_store.series import to_utc
from agenttel_server.platform.time_range import parse_time_range

if TYPE_CHECKING:
    from agenttel_server.models.report import Report
    from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal

logger = logging.getLogger(__name__)

router = APIRouter()

CHAT_SYSTEM_PROMPT = with_data_rule("""You are AgentTel Assistant, an AI helping users understand their services,
SLOs, incidents, and agent activity. You have access to real-time telemetry data.

When answering:
- Be concise and direct
- Use data from the context to support your answers
- If data is unavailable, say so honestly
- Format numbers nicely (e.g. "99.9%" not "0.999", "45ms" not "45.0ms")
- When listing items, use bullet points
- Mention which agent is relevant when applicable (e.g. SLO Agent, Error Budget Agent)
""")


# Each question goes to the LLM provider, and any signed-in role can ask one.
MAX_MESSAGE_CHARS = 4000
# The chat panel sends what it has shown, and nothing here reads it yet. Up to a limit: the panel
# sends its latest messages (useChat.ts), and a reply is at most 1024 tokens (complete() below).
MAX_HISTORY_MESSAGES = 50
MAX_HISTORY_MESSAGE_CHARS = 20_000


class ChatTurn(BaseModel):
    role: str = Field(max_length=32)
    content: str = Field(max_length=MAX_HISTORY_MESSAGE_CHARS)


class ChatRequest(BaseModel):
    message: str = Field(max_length=MAX_MESSAGE_CHARS)
    history: list[ChatTurn] = Field(default_factory=list, max_length=MAX_HISTORY_MESSAGES)


class ChatResponse(BaseModel):
    reply: str
    sources: list[str]
    agent_id: str | None = None


# Keywords that help route to the right data source
_SLO_KEYWORDS = {"slo", "budget", "burn", "target", "objective", "compliance", "error budget"}
_INCIDENT_KEYWORDS = {"incident", "outage", "alert", "anomaly", "degraded", "down", "failure"}
_SERVICE_KEYWORDS = {"service", "health", "latency", "error rate", "throughput", "p99", "p50"}
_AGENT_KEYWORDS = {"agent", "running", "started", "stopped", "action", "cycle"}
_APPROVAL_KEYWORDS = {"approval", "pending", "approve", "reject", "review"}

# What the Decisions page lists, read as it reads them (useDecisionQueue.ts): the pending agent
# requests GET /api/approvals gives it (its default page of 50) and up to 200 pending SLO
# proposals. Each is one decision there, so each is one record here, and the counts agree.
_DECISION_REQUESTS_READ = 50
_DECISION_PROPOSALS_READ = 200


def _ms(value: object, digits: int = 0) -> str | None:
    """A latency for the context: null without a figure, never 0 ms."""
    return None if not isinstance(value, (int, float)) else f"{value:.{digits}f}ms"


def _proposal(p: SloProposal) -> dict[str, object]:
    # .value: the type's name, never "SloType.AVAILABILITY".
    return {
        "service": p.service_name, "operation": p.operation_name, "type": p.slo_type.value,
        "target": p.proposed_target, "status": p.status,
    }


async def _gather_context(message: str) -> tuple[dict[str, object], list[str], str | None]:
    """Gather relevant context based on the user's message: a section per kind of data, each a list of
    records (operations: a list per service). The model gets it as JSON (``_model_message``)."""
    msg_lower = message.lower()
    context: dict[str, object] = {}
    sources: list[str] = []
    agent_id: str | None = None
    wants_slos = any(kw in msg_lower for kw in _SLO_KEYWORDS)
    wants_decisions = any(kw in msg_lower for kw in _APPROVAL_KEYWORDS)
    pending: list[SloProposal] = []  # the Decisions page's: with the SLOs when asked about both
    if wants_decisions:
        pending = await storage.list_slo_proposals("pending", limit=_DECISION_PROPOSALS_READ)

    # Always include service health overview
    services = await storage.list_services()
    if services:
        svc_rows = []
        for svc in services[:5]:
            health = await query_engine.get_service_health(svc.name)
            ops = await storage.get_operations(svc.name)
            svc_rows.append({
                "name": svc.name, "tier": svc.tier, "status": health.get("status", "unknown"),
                "operation_count": len(ops), "avg_error_rate": f"{health.get('avg_error_rate', 0):.4f}",
                "max_p99": _ms(health.get("max_p99_ms"), 1),
            })
        context["services"] = svc_rows
        sources.append("services")

    # SLO context
    if wants_slos:
        agent_id = "slo-agent"
        slos = await storage.list_slos()
        if slos:
            slo_rows = []
            for slo in slos[:10]:
                budget = await storage.get_slo_budget(slo.id)
                # measured_over: the span its budget covers when that's less than its window, else left out; with
                # no data, no figure to cover
                span = coverage_span(budget.covered_from, slo.window_days, budget.computed_at) if budget and budget.has_data else None
                slo_rows.append({
                    "name": slo.name, "statement": slo.statement,
                    # null: no budget data yet
                    "budget_remaining": f"{budget.budget_remaining * 100:.1f}%" if budget else None,
                    **measured_over_field(span),
                    "burn": burn_words(budget.burn_rate, 2, served_none=budget.served_none_last_hour) if budget else None,
                })
            context["slos"] = slo_rows
            sources.append("slos")

        proposals = (await storage.list_slo_proposals())[:5]
        if wants_decisions:
            # Asked about decisions too: one list, every pending one, then the decided ones among
            # the latest 5, so each pending proposal is one record, as on the Decisions page.
            proposals = pending + [p for p in proposals if p.status != "pending"]
        if proposals:
            context["slo_proposals"] = [_proposal(p) for p in proposals]
            sources.append("slo_proposals")

    # Incident context
    if any(kw in msg_lower for kw in _INCIDENT_KEYWORDS):
        incidents = await storage.list_incidents()
        if incidents:
            agent_id = incidents[0].detected_by or agent_id
            context["incidents"] = [
                {
                    "severity": inc.severity.value, "title": inc.title, "status": inc.status,
                    "service": inc.service_name, "detected_at": inc.detected_at,
                }
                for inc in incidents[:5]
            ]
            sources.append("incidents")

    # Detailed service/operation context
    if any(kw in msg_lower for kw in _SERVICE_KEYWORDS):
        by_service: dict[str, list[dict[str, object]]] = {}
        for svc in services[:3]:
            ops = await storage.get_operations(svc.name)
            if ops:
                by_service[svc.name] = [
                    {
                        "name": op.name,
                        "p50": _ms(operation_figure(op, "latency_p50_ms")),
                        "p99": _ms(operation_figure(op, "latency_p99_ms")),
                        # error_rate is a fraction: 0.002 is 0.200%
                        "error_rate": f"{op.error_rate * 100:.3f}%",
                        "rpm": f"{op.throughput_rpm:.0f}",
                    }
                    for op in ops[:10]
                ]
                sources.append("operations")
        if by_service:
            context["operations"] = by_service

    # Agent status context
    if any(kw in msg_lower for kw in _AGENT_KEYWORDS):
        agents = agent_registry.list_all()
        if agents:
            context["agents"] = [
                {
                    "name": a.name, "id": a.id, "status": a.status.value, "last_run": a.last_run,
                    "actions": len(a.recent_actions),
                }
                for a in agents
            ]
            sources.append("agents")

    # Approval context: everything the Decisions page lists, agent requests and SLO proposals
    if wants_decisions:
        approvals = await list_requests("pending", limit=_DECISION_REQUESTS_READ)
        if approvals:
            context["pending_approvals"] = [
                {"risk": a.risk_level, "action": a.action_type, "description": a.description, "agent": a.agent_id}
                for a in approvals
            ]
            sources.append("approvals")

        if pending and not wants_slos:  # asked about SLOs too: listed with them, above
            context["slo_proposals"] = [_proposal(p) for p in pending]
            sources.append("slo_proposals")

    return context, sources, agent_id


# The most a chat reply may be, in tokens.
CHAT_MAX_TOKENS = 1024


def _estimated_tokens(llm: object, user_prompt: str) -> int:
    """What a chat call is held at against the budget while it runs: its prompt, at about 4 characters a
    token, and the max_tokens the provider will send for it (with Anthropic at least 16,000, as thinking
    counts toward it). The tokens it used replace this once it ends."""
    return (len(CHAT_SYSTEM_PROMPT) + len(user_prompt)) // 4 + max_tokens_sent(llm, CHAT_MAX_TOKENS)


def _model_message(question: str, context: Mapping[str, object]) -> str:
    """What the model is sent: the person's question, then the context as one fenced JSON block that
    nothing in it can close (fenced_json), then how to answer."""
    data = fenced_json(context) if context else "(No data available yet — seed data or start agents first)"
    return f"""User question: {question}

Current platform data:
{data}

Answer the user's question based on the data above. If the data doesn't contain
enough information, say what's missing and suggest what the user should do
(e.g. "seed demo data", "start the SLO agent")."""


@router.post(
    "",
    response_model=dict,
    summary="Send a chat message",
    description="Send a natural language question about services, SLOs, incidents, "
    "or agent activity. The assistant gathers real-time context and responds "
    "with data-backed answers.",
)
async def chat(request: ChatRequest, current_user: UserResponse = Depends(get_current_user)) -> dict:
    """Process a natural language chat message about service observability."""
    context, sources, agent_id = await _gather_context(request.message)
    user_prompt = _model_message(request.message, context)
    tenant_id = get_tenant_id()

    # Try LLM first, fall back to rule-based response
    try:
        llm = get_provider()
        if ROLE_RANK[current_user.role] < ROLE_RANK[CHAT_MODEL_ROLE]:
            reply = await _rules_answer(request.message, context, why=CHAT_NEEDS_OPERATOR, rules_only=True)
        elif (room := usage_tracker.hold_chat_tokens(tenant_id, estimate := _estimated_tokens(llm, user_prompt))) != "held":
            why = {"spent": CHAT_BUDGET_SPENT, "short": CHAT_BUDGET_SHORT}.get(room, CHAT_BUSY)
            reply = await _rules_answer(request.message, context, why=why, rules_only=True)
        else:
            used = 0
            try:
                usage_tracker.set_current_agent(usage_tracker.CHAT_AGENT_ID)  # llm_usage records it as chat's
                response = await llm.complete(
                    system_prompt=CHAT_SYSTEM_PROMPT,
                    user_message=user_prompt,
                    max_tokens=CHAT_MAX_TOKENS,
                    temperature=0.4,
                )
                used = usage_tracker.response_tokens(response)
            finally:
                usage_tracker.settle_chat_tokens(tenant_id, estimate, used)
            reply = response.content
    except LLMNotConfiguredError as e:
        # No key is a supported mode: debug, as the agents log their fallback
        log_llm_fallback(logger, "LLM unavailable for chat, using fallback", e)
        reply = await _rules_answer(request.message, context)
    except Exception as e:
        # A key the provider refuses is a warning, its text left out; an LLM switched off logs at debug
        log_llm_fallback(logger, "LLM unavailable for chat, using fallback", e)
        reply = await _rules_answer(request.message, context, why=_why_no_answer(e))

    return {
        "data": ChatResponse(reply=reply, sources=sources, agent_id=agent_id).model_dump(),
        "error": None,
    }


# ─── Answers from built-in rules ───
#
# Each kind of question, told by its whole words: "heartburn" isn't "burn", nor "need memory" "need me".
# An answer is only as right as the kind it's given, so a word that's as often about a service ("Why did
# checkout reject requests?", "Why is checkout waiting on the database?") picks a kind only where it can
# mean nothing else. A question with words of two kinds is the first one's: what needs you takes in
# what's waiting and what's burning, so it comes first; then those two, the burn being about now; then
# connecting an app and deploying, which a question can mention while it asks about something else
# ("Any pending approvals before I connect my app?").
NEEDS_YOU, BURNING, WAITING, CONNECT, DEPLOY = "needs_you", "burning", "waiting", "connect", "deploy"
_NEEDS_YOU_WORDS = (
    "focus", "attention", "priority", "priorities", "prioritize", "prioritise",
    "need me", "needs me", "need my", "needs my",
)
_BURN_WORDS = ("burn", "burns", "burning", "burned", "burnt")
# A decision named: an approval, a decision or an SLO proposal
_DECISION_WORDS = ("approval", "approvals", "approve", "decision", "decisions", "proposal", "proposals")
# "pending" and "waiting" asked of what waits for you ("What's pending?", "Anything waiting for me?"), not
# said of a service's requests ("Why are requests pending on checkout?")
_WAIT_WORDS = ("pending", "waiting")
_WAIT_ASKS = ("what", "what's", "whats", "anything", "something")
_FOR_YOU = ("for me", "for us", "for you", "on me", "on us", "on you")
# Connecting an app, not a service's own connections ("Why can't checkout connect to the database?")
_CONNECT_VERBS = ("connect", "hook up")
_APP_WORDS = ("app", "apps", "application", "applications", "service", "services")
_SETUP_WORDS = ("instrument", "instrumented", "instrumenting", "instrumentation", "opentelemetry", "otlp", "exporter", "exporters")
_SETUP_PHRASES = ("ingest key", "send telemetry", "send my telemetry", "send our telemetry", "send traces")
# Asking whether to deploy, not about a deploy that went out ("Was the last deploy of checkout risky?")
_DEPLOY_VERBS = ("deploy", "ship")
_DEPLOYED = ("be deployed", "be shipped")
_DEPLOY_MODALS = ("can", "could", "may", "should", "shall")
_DEPLOY_FIT = ("safe", "ok", "okay", "fine", "good", "clear", "risky", "alright", "wise")

# The words. Those the Report, the Error Budget agent's page and its card on Home show for the same
# thing are theirs: report/words.ts (needsYou, listOf, when), ReliabilityReport.tsx (Nothing needs you right
# now), ErrorBudgetAgentCard.tsx (No budgets yet) and ErrorBudgetAgentDetail.tsx (its answers with no zone);
# a failed call's reason is Settings → LLM's label for it (FAILURE_LABELS).
NOTHING_NEEDS_YOU = "Nothing needs you right now."
NO_SLOS = "No SLOs yet."
NONE_BURNING = "No SLO burns above 1×, the sustainable rate, over the last 1 h."
NOTHING_WAITING = "Nothing is waiting for you."
CONNECT_APP = (
    "Point an OpenTelemetry exporter at the ingest service with your ingest key. Settings → Connect your app has both."
)
NO_BUDGETS = "No budgets yet. Accept an SLO proposal to start one."
# The page's verdict with no zone, as sentences: its headline for the services named, then its detail. Advice
# starts in whole hours rounded up, from the earliest end of warming up among those services' SLOs.
BUDGETS_WARMING_UP = (
    "Budgets warming up for {services}: no deploy advice yet. "
    "A few hours of data swing too much to judge; advice and warnings start {starts}."
)
ADVICE_STARTS_IN = "in about {n} hours"
ADVICE_STARTS_IN_AN_HOUR = "in about an hour"
ADVICE_STARTS_SOON = "in under an hour"
ADVICE_STARTS_AFTER_A_DAY = "after 24 hours of data"
NO_BUDGETS_TO_JUDGE = (
    "No budgets to judge yet for {services}: too few slow or failed requests, or under 24 h of history."
)
# Several lines of an answer: the chat shows a reply as markdown, where lines run together unless each is a
# list item.
LIST_ITEM = "- "
BUILT_IN_RULES = (
    "Without an LLM key I answer from built-in rules: what needs you, which SLOs are burning, what's waiting, "
    "how to connect an app and whether it's safe to deploy a service. Add an LLM key in Settings for written answers."
)
# With a key set, after why the model didn't answer: anything else
RULES_ONLY = (
    "I answer from built-in rules: what needs you, which SLOs are burning, what's waiting, how to connect an app "
    "and whether it's safe to deploy a service."
)
# Who the model answers, with a key set: an operator or an admin, as an agent's dry run needs. Anyone else, or
# a tenant whose chat has used its token budget, gets the rules, after one of these.
CHAT_MODEL_ROLE = Role.OPERATOR
CHAT_NEEDS_OPERATOR = "Written answers from the LLM are for operators and admins, so this one is from built-in rules."
CHAT_BUDGET_SPENT = (
    "Chat has used its LLM token budget for this hour or today, so this answer is from built-in rules."
)
CHAT_BUDGET_SHORT = (
    "There isn't enough of chat's LLM token budget left this hour or today for a full answer, so this one is "
    "from built-in rules."
)
CHAT_BUSY = (
    "Chat's LLM is answering other questions from your team right now, so this answer is from built-in rules. "
    "Ask again shortly for a written one."
)
RULES_WITH_A_KEY = (
    "I answer from built-in rules: what needs you, which SLOs are burning, what's waiting, how to connect an app "
    "and whether it's safe to deploy a service. Check it with Test connection in Settings → LLM."
)
# No services yet: anything else. The demo endpoints are off by default (DEMO_ENDPOINTS_ENABLED), so it points at
# real ingest; the endpoint and the key are in Settings, since an address here is wrong anywhere off the laptop.
NO_TELEMETRY = (
    "No telemetry yet. To get started:\n"
    "1. Point an OpenTelemetry exporter at the ingest service with your ingest key; Settings → Connect your app "
    "has both. Or run the demo traffic: `docker compose --profile demo up -d`\n"
    "2. Wait a minute for services to appear, then ask me again."
)
ERROR_BUDGET_AGENT = "error-budget-agent"
# The Report's range when none is picked (GET /api/report; ReliabilityReport.tsx): its Needs-you list is as of
# now, and the range decides only which SLOs and services it holds.
REPORT_WINDOW = "7d"


def question_kind(message: str) -> str | None:
    """The kind of question ``message`` is, by its whole words, or None for anything else."""
    words = _words(message)
    if _says(words, _NEEDS_YOU_WORDS):
        return NEEDS_YOU
    if _says(words, _BURN_WORDS):
        return BURNING
    if _asks_whats_waiting(words):
        return WAITING
    if _asks_to_connect(words):
        return CONNECT
    if _asks_to_deploy(words):
        return DEPLOY
    return None


def _words(message: str) -> list[str]:
    """A question's words, lower case, with their apostrophes: "What's", "checkout's"."""
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)*", message.lower().replace("’", "'"))


def _says(words: Sequence[str], phrases: Iterable[str]) -> bool:
    """Whether ``words`` has one of ``phrases`` as whole words, in order."""
    for phrase in phrases:
        want = phrase.split()
        if any(list(words[i:i + len(want)]) == want for i in range(len(words) - len(want) + 1)):
            return True
    return False


def _asks_whats_waiting(words: Sequence[str]) -> bool:
    """A decision named, or what's pending or waiting for you."""
    if _says(words, _DECISION_WORDS):
        return True
    return any(
        w in _WAIT_WORDS and (any(a in _WAIT_ASKS for a in words[max(0, i - 2):i]) or _says(words[i + 1:i + 3], _FOR_YOU))
        for i, w in enumerate(words)
    )


def _asks_to_connect(words: Sequence[str]) -> bool:
    """Setting up telemetry, or connecting an app: "How do I connect the app?", "How can I hook up my app?",
    and "How do I connect?" (you connecting, not checkout); not "connect to the database" or "connect a socket"."""
    if _says(words, _SETUP_WORDS) or _says(words, _SETUP_PHRASES):
        return True
    for verb in _CONNECT_VERBS:
        want = verb.split()
        for i in range(len(words) - len(want) + 1):
            if list(words[i:i + len(want)]) != want:
                continue
            after = words[i + len(want):i + len(want) + 3]
            if not after and any(w in ("i", "we") for w in words[:i]):
                return True
            if after and after[0] not in ("to", "with", "from") and any(a in _APP_WORDS for a in after):
                return True
    return False


def _asks_to_deploy(words: Sequence[str]) -> bool:
    """Whether to deploy: "Deploy checkout?", "Can I deploy checkout?", "Is it safe to ship checkout?",
    "Is checkout's deploy safe?", "Can checkout be deployed?", "Go ahead and deploy checkout?"."""
    if (words and words[0] in _DEPLOY_VERBS) or _says(words, _DEPLOYED):
        return True
    if _says(words, ("go ahead",)) and any(w in _DEPLOY_VERBS for w in words):
        return True
    for i, w in enumerate(words):
        after = words[i + 1] if i + 1 < len(words) else None
        if w in _DEPLOY_MODALS and any(a in _DEPLOY_VERBS for a in words[i + 1:i + 4]):  # "can I deploy"
            return True
        if w == "to" and after in _DEPLOY_VERBS and any(a in _DEPLOY_FIT for a in words[max(0, i - 3):i]):  # "safe to ship"
            return True
        if w == "deploy" and after in _DEPLOY_FIT:  # "the deploy safe"
            return True
    return False


async def _rules_answer(
    message: str, context: Mapping[str, object], *, why: str | None = None, rules_only: bool = False,
) -> str:
    """The answer without the model. ``why``: with a key set, why the model didn't answer, said first; None
    with no key. ``rules_only``: the model wasn't asked, so anything else isn't told to test the key.
    ``context`` empty: no telemetry yet."""
    answer = await _kind_answer(message, every_service=why is None)
    if answer is None:
        if context and why is None:
            return BUILT_IN_RULES
        answer = (RULES_ONLY if rules_only else RULES_WITH_A_KEY) if context else NO_TELEMETRY
    return f"{why} {answer}" if why else answer


async def _kind_answer(message: str, *, every_service: bool = True) -> str | None:
    """The sentence for the kind of question ``message`` is; None for anything else. ``every_service``: a deploy
    question naming no service gets an answer for every service (_deploy)."""
    kind = question_kind(message)
    if kind == NEEDS_YOU:
        return await _needs_you()
    if kind == BURNING:
        return await _slos_burning()
    if kind == WAITING:
        return await _waiting()
    if kind == CONNECT:
        return CONNECT_APP
    if kind == DEPLOY:
        return await _deploy(message, every_service=every_service)
    return None


def _why_no_answer(exc: BaseException) -> str:
    """"The LLM didn't answer: Timed out.": the failure's reason code, as classify_llm_error gives it to the
    killswitch, Test connection and Settings → LLM, in Settings' label for it. A call refused while the
    killswitch pauses calls has the reason it paused for, the one Settings shows for the pause."""
    code, _ = classify_llm_error(exc)
    return f"The LLM didn't answer: {FAILURE_LABELS[LlmFailureReason(code)]}."


def _count(n: int, noun: str) -> str:
    """"8 SLO proposals", "1 SLO proposal" (formatCountOf)."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _list_of(items: Sequence[str], most: int | None = 3) -> str:
    """"a, b and c"; past ``most``, "a, b, c and 5 more": the Report's listOf. With ``most`` None, every one."""
    shown = list(items if most is None else items[:most])
    more = len(items) - len(shown)
    if more > 0:
        return f"{', '.join(shown)} and {more} more"
    if len(shown) <= 1:
        return shown[0] if shown else ""
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


def _slo_name(service: str, operation: str | None) -> str:
    """"checkout · POST /pay", or "checkout" for a service-wide SLO: the Report's sloName."""
    return f"{service} · {operation}" if operation else service


# The Report's times are UTC, "3 Sept, 07:05": en-GB's day and short month, then the 24-hour time (report/words.ts, when)
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec")


def _when(at: datetime) -> str:
    at = to_utc(at)
    return f"{at.day} {_MONTHS[at.month - 1]}, {at:%H:%M}"


async def _decisions_waiting() -> tuple[int, list[str], int]:
    """Every decision waiting, read and counted as the Report does (read_decisions, pending_subjects), never a
    page of them: the pending SLO proposals, the services they're on, and the agent requests."""
    proposals, requests = await read_decisions()
    subjects = pending_subjects(proposals)
    return sum(s.count for s in subjects), sorted({s.service for s in subjects}), requests


async def _burning() -> tuple[list[tuple[SloDefinition, float]], int]:
    """The SLOs burning above 1× over the last hour, fastest first, and how many SLOs there are.

    Each one's burn is the one its page shows, measured from the telemetry store as the SLO pages
    measure it (``measure_slos``): its bad ratio over the last hour ÷ (1 − objective), the Google SRE
    workbook's burn rate ("Alerting on SLOs"). An hour with no requests has no rate, and an SLO with
    no data has none either: neither is burning. Above 1× is as the rate is shown: 1.003 shows as "1×",
    which isn't above it. The store not answering is the API's 503.
    """
    slos = await storage.list_slos()
    if not slos:
        return [], 0
    measured = await measure_slos(get_tenant_id(), slos)
    burning: list[tuple[SloDefinition, float]] = []
    for slo in slos:
        status = measured.get(slo.id)
        rate = status.budget.burn_rate if status is not None else None
        if rate is not None and rate > 1.0 and format_burn(rate) != "1×":
            burning.append((slo, rate))
    burning.sort(key=lambda b: (-b[1], _slo_name(b[0].service_name, b[0].operation_name), b[0].slo_type.value))
    return burning, len(slos)


def _burning_sentence(burning: Sequence[tuple[SloDefinition, float]], total: int) -> str:
    """"1 of 3 SLOs burns above 1×, the sustainable rate, over the last 1 h: storefront · GET /products
    availability at 1.45×." The burn is written as the screens write it (format_burn)."""
    if not burning:
        return NONE_BURNING
    named = [
        f"{_slo_name(slo.service_name, slo.operation_name)} {slo.slo_type.value} at {format_burn(rate)}"
        for slo, rate in burning
    ]
    verb = "burns" if len(burning) == 1 else "burn"
    return f"{len(burning)} of {_count(total, 'SLO')} {verb} above 1×, the sustainable rate, over the last 1 h: {_list_of(named)}."


async def _needs_you() -> str:
    """The Report's Needs-you list, from the Report itself (build_report) over its range when none is picked."""
    clauses = _needs_you_clauses(await build_report(parse_time_range(default_window=REPORT_WINDOW)))
    return f"Needs you: {'; '.join(clauses)}." if clauses else NOTHING_NEEDS_YOU


def _needs_you_clauses(report: Report) -> list[str]:
    """The Report's Needs-you items (report/words.ts, needsYou), in its order and its words, an SLO by its name
    without the detail after the colon:

        SLO proposals · agent requests, then ", in Decisions" · breached · at risk · services gone quiet ·
        services with no SLO and nothing proposed

    Its breached, at-risk and no-SLO rows each name one; here each kind is one clause naming them all as its
    listOf names a list. Each quiet service keeps its own time. Its SLOs created after the range don't apply:
    the range ends now. Its proposals' names: each operation once, as its row names them.
    """
    summary = report.summary
    clauses: list[str] = []
    if summary.pending_proposals:
        n = summary.pending_proposals
        names = list(dict.fromkeys(_slo_name(s.service, s.operation) for s in summary.pending_proposal_subjects))
        waiting = f"{n} {'SLO proposal is' if n == 1 else 'SLO proposals are'} waiting"
        clauses.append(f"{waiting} for {_list_of(names)}" if names else waiting)
    if summary.pending_approvals:
        n = summary.pending_approvals
        clauses.append(f"{n} {'agent request is' if n == 1 else 'agent requests are'} waiting for your answer")
    if clauses:
        clauses[-1] += ", in Decisions"
    for status, word in (("breached", "breached"), ("at_risk", "at risk")):
        names = list(dict.fromkeys(_slo_name(row.service, row.operation) for row in report.slos if row.status_now == status))
        if names:
            clauses.append(f"{_list_of(names)} {'is' if len(names) == 1 else 'are'} {word}")
    quiet = {svc.name: svc.quiet_since for svc in report.services if svc.quiet_since is not None}
    clauses += [f"{name} has sent nothing since {_when(since)}" for name, since in quiet.items()]
    no_slo = [svc.name for svc in report.services if svc.status == "no_slo" and not svc.pending_proposals and svc.name not in quiet]
    if no_slo:
        clauses.append(f"{_list_of(no_slo)} {'has' if len(no_slo) == 1 else 'have'} no SLO")
    return clauses


async def _slos_burning() -> str:
    """Which SLOs burn above 1× over the last hour; with none yet, the proposals waiting for one."""
    burning, total = await _burning()
    if total:
        return _burning_sentence(burning, total)
    n, _, _ = await _decisions_waiting()
    if not n:
        return NO_SLOS
    return f"{NO_SLOS} {n} {'proposal is' if n == 1 else 'proposals are'} waiting in Decisions."


async def _waiting() -> str:
    """Every decision waiting, counted as the Report counts it."""
    proposals, services, requests = await _decisions_waiting()
    n = proposals + requests
    if not n:
        return NOTHING_WAITING
    kinds: list[str] = []
    if proposals:
        # One service by name, as the Error Budget agent's card on Home says what it tracks
        on = services[0] if len(services) == 1 else _count(len(services), "service")
        kinds.append(f"{_count(proposals, 'SLO proposal')} on {on}")
    if requests:
        kinds.append(_count(requests, "agent request"))
    return f"{_count(n, 'decision')} {'is' if n == 1 else 'are'} waiting: {' and '.join(kinds)}, in Decisions."


def _named_services(message: str, services: Iterable[str]) -> list[str]:
    """The services a question names, as whole names ("checkout's" names checkout, "checkout-api"
    doesn't), in the order it names them. A name inside a longer one it names is that one: "checkout.v2"
    names checkout.v2, not checkout too."""
    msg = message.lower()
    found = [
        (m.start(), m.end(), s)
        for s in services
        for m in re.finditer(rf"(?<![\w-]){re.escape(s.lower())}(?![\w-])", msg)
    ]
    named = [
        (start, s) for start, end, s in found
        if not any(st <= start and end <= en and en - st > end - start for st, en, _ in found)
    ]
    return list(dict.fromkeys(s for _, s in sorted(named)))


# The zones, safest first, as the Error Budget agent's page ranks them (deployAdvice.ts, ZONE_RANK)
_ZONE_RANK = {"green": 0, "yellow": 1, "orange": 2, "red": 3}


async def _deploy(message: str, *, every_service: bool = True) -> str | None:
    """The Error Budget agent's answer to deploying the services the question names (_deploy_answer). With no
    key (``every_service``), a question naming none of the tenant's services gets an answer for every service
    with an SLO, and any frozen one (_every_service); with neither, no budgets yet. With a key set, after a failed call, such
    a question gets None while the tenant has SLOs, so the rules' reply with a key, and otherwise no budgets
    yet."""
    slos = await storage.list_slos()
    named = _named_services(message, [s.name for s in await storage.list_services()])
    if not named and not every_service:
        return None if slos else NO_BUDGETS
    frozen = {f.service_name for f in await storage.list_active_deploy_freezes()}
    if not named and not slos and not frozen:
        return NO_BUDGETS
    budgets = await storage.get_all_slo_budgets()
    agent = agent_registry.get(ERROR_BUDGET_AGENT)
    if named:
        return _deploy_answer(named, slos, budgets, frozen, agent)
    return _every_service(slos, budgets, frozen, agent)


def _judged(
    service: str, by_service: Mapping[str, ServiceBudget], frozen: set[str], agent: object,
    holds: Mapping[str, WarmingUpHold],
) -> tuple[str, float, WarmingUpHold | None] | None:
    """(zone, budget left, hold) for a service the agent judges, or for a frozen one, red whatever its budget;
    None for one it can't judge yet. Its budget is its tightest SLO's, of those that can set a zone (summarize).
    A budget still warming up that holds its deploys (warming_up_holds) ranks it as red, by that budget, over
    any zone but its own red: a freeze, then a red zone, keep their answer."""
    sb = by_service.get(service)
    left = sb.min_budget_remaining if sb is not None else -1.0  # frozen with no budget: nothing left to go by
    if service in frozen:
        return "red", left, None
    zone = zone_of(agent, left, service) if sb is not None else None
    hold = holds.get(service)
    if hold is not None and zone != "red":
        return "red", hold.budget_remaining, hold
    if zone is not None:
        return zone, left, None
    return None


def _every_service(
    slos: Sequence[SloDefinition], budgets: Mapping[str, SloBudget], frozen: set[str], agent: object,
) -> str:
    """The answer to deploying for a question that names no service: every service with an SLO, and any frozen
    one. Each that needs care (to hold, fixes only or with care, and any frozen one) gets its own line, worst
    first; then the services that are safe, those warming up and those it can't judge yet get one line per
    group. Every line is the answer to a question naming just its services (_deploy_answer), so a service with
    several SLOs reads as it does there, and a group's line names its services worst first. Worst first is
    worst zone, a frozen or held one's being red, then least budget left, then name by code point (the rule
    deployAdvice.ts's worstFirst picks the headline by, though it compares names with localeCompare); a held one
    goes by its holding SLO's budget, and has a line of its own, out of those warming up. Those warming up, and
    those it can't judge yet, go by their oldest SLO. It isn't the Error Budget agent's page's
    order, which lists budgets warming up or not judged by SLO, and frozen services with no budget last. One
    line is the answer alone; several are a markdown list, one per line."""
    services = list(dict.fromkeys([slo.service_name for slo in slos]))
    services += sorted(frozen - set(services))
    by_service = summarize(slos, budgets)
    holds = warming_up_holds(slos, budgets)
    warming = warming_up_services(slos, budgets)
    care: list[tuple[tuple[int, float, str], str]] = []
    safe: list[tuple[tuple[int, float, str], str]] = []
    warming_up: list[str] = []
    not_judged: list[str] = []
    for service in services:
        judged = _judged(service, by_service, frozen, agent, holds)  # a frozen or held one's zone is red
        if judged is None:
            (warming_up if service in warming else not_judged).append(service)
        else:
            (safe if judged[0] == "green" else care).append(((-_ZONE_RANK[judged[0]], judged[1], service), service))
    groups = [[s] for _, s in sorted(care)]
    groups += [g for g in ([s for _, s in sorted(safe)], warming_up, not_judged) if g]
    lines = [_deploy_answer(group, slos, budgets, frozen, agent) for group in groups]
    return lines[0] if len(lines) == 1 else "\n".join(f"{LIST_ITEM}{line}" for line in lines)


def _deploy_answer(
    named: Sequence[str], slos: Sequence[SloDefinition], budgets: Mapping[str, SloBudget], frozen: set[str],
    agent: object,
) -> str:
    """The Error Budget agent's answer to deploying the services the question names, as its page gives
    it (deployAdvice.ts, worstFirst): the headline of the one that needs care first (policy.deploy_headline),
    by its zone, a frozen one's being to hold deploys, then by the least budget left; with every one safe,
    that it's safe to deploy them all. A budget still warming up that holds a service's deploys (warming_up_holds)
    ranks it as red, by that budget, and its answer says why, in a freeze's words: "Hold deploys to checkout. Its
    budget is down to 0% left (measured over 40 minutes of 30 days), burning at 158× over the last hour."
    Then when that could end (hold_recovery). Services it can't judge yet have no say there. With none it can judge,
    its page's verdict then, as sentences naming the services: warming up, those warming up, and when advice starts (_advice_starts);
    otherwise those with an SLO. Every service it lists is one the question names, and it lists every one,
    in the question's order: "and N more" is only for services a question didn't name, so one the person
    asked about is never hidden."""
    own = [slo for slo in slos if slo.service_name in named]
    by_service = summarize(own, budgets)
    holds = warming_up_holds(own, budgets)
    # (zone, budget left, service, hold) for each named service the agent judges, that's frozen or held
    judged = [
        (j[0], j[1], service, j[2]) for service in named if (j := _judged(service, by_service, frozen, agent, holds))
    ]
    if judged:
        zone, _, worst, hold = min(judged, key=lambda j: (-_ZONE_RANK[j[0]], j[1], j[2]))
        if zone == "green" and len(judged) > 1:
            return deploy_headline(_list_of([s for _, _, s, _ in judged], most=None), "green")
        if hold is not None:
            return f"{deploy_headline(worst, 'red')}. {hold_reason(hold, datetime.now(timezone.utc))}"
        return deploy_headline(worst, zone, frozen=worst in frozen)
    if not own:
        return NO_BUDGETS
    warming = warming_up_services(own, budgets)
    if warming:
        # As the SLO list gives budget_warming_up_until: measured and warming up
        ends = [
            to_utc(b.warming_up_until) for slo in own
            if slo.service_name in warming
            and (b := budgets.get(slo.id)) and b.has_data and b.warming_up and b.warming_up_until
        ]
        return BUDGETS_WARMING_UP.format(
            services=_list_of([s for s in named if s in warming], most=None),
            starts=_advice_starts(min(ends, default=None), datetime.now(timezone.utc)),
        )
    with_slos = {slo.service_name for slo in own}
    return NO_BUDGETS_TO_JUDGE.format(services=_list_of([s for s in named if s in with_slos], most=None))


def _advice_starts(until: datetime | None, now: datetime) -> str:
    """When deploy advice starts, from the end of warming up: in whole hours rounded up ("in about 2 hours"
    at 1 h 1 min), "in about an hour" at exactly one, under an hour as such, and with no end to go by,
    after a day's data."""
    if until is None:
        return ADVICE_STARTS_AFTER_A_DAY
    left = (to_utc(until) - now).total_seconds()
    if left < 3600:
        return ADVICE_STARTS_SOON
    hours = math.ceil(left / 3600)
    return ADVICE_STARTS_IN_AN_HOUR if hours == 1 else ADVICE_STARTS_IN.format(n=hours)
