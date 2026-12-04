"""Agent chat endpoint — natural language interface to agents."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter
from pydantic import BaseModel, Field

from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.query import query_engine
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import get_provider
from agenttel_server.platform.slo.windows import burn_words
from agenttel_server.platform.telemetry.server_values import operation_figure

if TYPE_CHECKING:
    from agenttel_server.models.slo import SloProposal

logger = logging.getLogger(__name__)

router = APIRouter()

CHAT_SYSTEM_PROMPT = """You are AgentTel Assistant, an AI helping users understand their services,
SLOs, incidents, and agent activity. You have access to real-time telemetry data.

When answering:
- Be concise and direct
- Use data from the context to support your answers
- If data is unavailable, say so honestly
- Format numbers nicely (e.g. "99.9%" not "0.999", "45ms" not "45.0ms")
- When listing items, use bullet points
- Mention which agent is relevant when applicable (e.g. SLO Agent, Error Budget Agent)
"""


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
# proposals. Each is one decision there, so each is one line here, and the counts agree.
_DECISION_REQUESTS_READ = 50
_DECISION_PROPOSALS_READ = 200


def _ms(value: object, digits: int = 0) -> str:
    """A latency for the context: "—" without a figure, as the pages show it, never 0 ms."""
    return "—" if not isinstance(value, (int, float)) else f"{value:.{digits}f}ms"


def _proposal_line(p: SloProposal) -> str:
    # .value: on Python 3.12 an f-string writes a str enum as "SloType.AVAILABILITY".
    return f"  {p.service_name}/{p.operation_name}: {p.slo_type.value} target={p.proposed_target} ({p.status})"


async def _gather_context(message: str) -> tuple[str, list[str], str | None]:
    """Gather relevant context based on the user's message."""
    msg_lower = message.lower()
    context_parts: list[str] = []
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
        svc_lines = []
        for svc in services[:5]:
            health = await query_engine.get_service_health(svc.name)
            ops = await storage.get_operations(svc.name)
            svc_lines.append(
                f"  {svc.name} (tier: {svc.tier}): status={health.get('status', 'unknown')}, "
                f"ops={len(ops)}, avg_error={health.get('avg_error_rate', 0):.4f}, "
                f"max_p99={_ms(health.get('max_p99_ms'), 1)}"
            )
        context_parts.append("SERVICES:\n" + "\n".join(svc_lines))
        sources.append("services")

    # SLO context
    if wants_slos:
        agent_id = "slo-agent"
        slos = await storage.list_slos()
        if slos:
            slo_lines = []
            for slo in slos[:10]:
                budget = await storage.get_slo_budget(slo.id)
                budget_str = f"budget={budget.budget_remaining * 100:.1f}%, burn={burn_words(budget.burn_rate, 2, served_none=budget.served_none_last_hour)}" if budget else "no budget data"
                slo_lines.append(f"  {slo.name}: {slo.statement}, {budget_str}")
            context_parts.append("SLOs:\n" + "\n".join(slo_lines))
            sources.append("slos")

        proposals = (await storage.list_slo_proposals())[:5]
        if wants_decisions:
            # Asked about decisions too: one list, every pending one, then the decided ones among
            # the latest 5, so each pending proposal is one line, as on the Decisions page.
            proposals = pending + [p for p in proposals if p.status != "pending"]
        if proposals:
            context_parts.append("SLO PROPOSALS:\n" + "\n".join(_proposal_line(p) for p in proposals))
            sources.append("slo_proposals")

    # Incident context
    if any(kw in msg_lower for kw in _INCIDENT_KEYWORDS):
        incidents = await storage.list_incidents()
        if incidents:
            agent_id = incidents[0].detected_by or agent_id
            inc_lines = []
            for inc in incidents[:5]:
                inc_lines.append(
                    f"  [{inc.severity.value}] {inc.title}: status={inc.status}, "
                    f"service={inc.service_name}, detected={inc.detected_at}"
                )
            context_parts.append("INCIDENTS:\n" + "\n".join(inc_lines))
            sources.append("incidents")

    # Detailed service/operation context
    if any(kw in msg_lower for kw in _SERVICE_KEYWORDS):
        for svc in services[:3]:
            ops = await storage.get_operations(svc.name)
            if ops:
                op_lines = []
                for op in ops[:10]:
                    op_lines.append(
                        f"  {op.name}: p50={_ms(operation_figure(op, 'latency_p50_ms'))}, "
                        f"p99={_ms(operation_figure(op, 'latency_p99_ms'))}, "
                        f"err={op.error_rate:.3f}%, rpm={op.throughput_rpm:.0f}"
                    )
                context_parts.append(f"OPERATIONS ({svc.name}):\n" + "\n".join(op_lines))
                sources.append("operations")

    # Agent status context
    if any(kw in msg_lower for kw in _AGENT_KEYWORDS):
        agents = agent_registry.list_all()
        if agents:
            agent_lines = [
                f"  {a.name} ({a.id}): status={a.status.value}, last_run={a.last_run}, "
                f"actions={len(a.recent_actions)}"
                for a in agents
            ]
            context_parts.append("AGENTS:\n" + "\n".join(agent_lines))
            sources.append("agents")

    # Approval context: everything the Decisions page lists, agent requests and SLO proposals
    if wants_decisions:
        approvals = await storage.list_approvals(status="pending", limit=_DECISION_REQUESTS_READ)
        if approvals:
            appr_lines = [
                f"  [{a.risk_level}] {a.action_type}: {a.description} (by {a.agent_id})"
                for a in approvals
            ]
            context_parts.append("PENDING APPROVALS:\n" + "\n".join(appr_lines))
            sources.append("approvals")

        if pending and not wants_slos:  # asked about SLOs too: listed with them, above
            context_parts.append("SLO PROPOSALS:\n" + "\n".join(_proposal_line(p) for p in pending))
            sources.append("slo_proposals")

    return "\n\n".join(context_parts), sources, agent_id


@router.post(
    "",
    response_model=dict,
    summary="Send a chat message",
    description="Send a natural language question about services, SLOs, incidents, "
    "or agent activity. The assistant gathers real-time context and responds "
    "with data-backed answers.",
)
async def chat(request: ChatRequest) -> dict:
    """Process a natural language chat message about service observability."""
    context, sources, agent_id = await _gather_context(request.message)

    # Build prompt with context
    user_prompt = f"""User question: {request.message}

Current platform data:
{context if context else "(No data available yet — seed data or start agents first)"}

Answer the user's question based on the data above. If the data doesn't contain
enough information, say what's missing and suggest what the user should do
(e.g. "seed demo data", "start the SLO agent")."""

    # Try LLM first, fall back to rule-based response
    try:
        llm = get_provider()
        response = await llm.complete(
            system_prompt=CHAT_SYSTEM_PROMPT,
            user_message=user_prompt,
            max_tokens=1024,
            temperature=0.4,
        )
        reply = response.content
    except Exception as e:
        logger.warning("LLM unavailable for chat, using fallback: %s", e)
        reply = _fallback_response(request.message, context, sources)

    return {
        "data": ChatResponse(reply=reply, sources=sources, agent_id=agent_id).model_dump(),
        "error": None,
    }


def _fallback_response(message: str, context: str, sources: list[str]) -> str:
    """Generate a response without LLM using the gathered context."""
    msg_lower = message.lower()

    if not context:
        # The demo endpoints are off by default (DEMO_ENDPOINTS_ENABLED), so point at real ingest.
        return (
            "No telemetry yet. To get started:\n"
            "1. Point an OpenTelemetry exporter at the ingest service: "
            "`OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` with your ingest key "
            "(Settings → Connect your app), or run the demo traffic: "
            "`docker compose --profile demo up -d`\n"
            "2. Wait a minute for services to appear, then ask me again."
        )

    if "how" in msg_lower and any(kw in msg_lower for kw in {"doing", "status", "health"}):
        return f"Here's what I found:\n\n{context}"

    if any(kw in msg_lower for kw in _INCIDENT_KEYWORDS) and "incidents" in sources:
        return f"Here's the current incident status:\n\n{context}"

    if any(kw in msg_lower for kw in _SLO_KEYWORDS) and "slos" in sources:
        return f"Here's the SLO status:\n\n{context}"

    return f"Here's the relevant data I found:\n\n{context}"
