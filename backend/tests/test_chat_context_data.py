"""What the chat reads for an answer: the context the model gets.

    the Decisions page ── GET /api/approvals (pending) ──────────────┐ one decision each
                      └── GET /api/slos/proposals?status=pending ───┘
    the chat ──────────── "pending_approvals" + "slo_proposals", the same reads, one record each

A fresh install has only SLO proposals waiting, so "Any pending approvals?" read nothing while the
sidebar said 8 decisions. And Python 3.12 writes a str enum in an f-string by its name, so a
proposal read "SloType.AVAILABILITY target=0.999". Without a key the reply was this context too; it
is one sentence now (test_chat_answers.py). The model gets the context as one fenced JSON block
(test_telemetry_text_is_data.py).
"""

from __future__ import annotations

import enum
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.api import chat as chat_module
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.llm.prompting import fenced_json

# Words from every part of the context: services, SLOs, incidents, operations, agents, approvals.
EVERYTHING = "Any pending approvals? How are the SLO budgets, incidents, service latency and agents?"
DECISIONS_QUESTION = "Any pending approvals?"
# A suggested question with SLO words and no decision words: the SLO part lists the proposals itself.
SLOS_QUESTION = "Which SLOs are burning?"
# SLO words and decision words: the proposals are one list, pending and decided.
SLO_DECISIONS_QUESTION = "Which SLO proposals did I reject?"


class _Model:
    """An LLM that keeps the prompt it was sent."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, *, system_prompt: str, user_message: str, **_: object) -> SimpleNamespace:
        self.prompts.append(user_message)
        return SimpleNamespace(content="ok")


@pytest.fixture
def ask(monkeypatch, client: AsyncClient):
    """Sends a question and gives back what the chat read for it: the prompt the model was sent."""
    model = _Model()
    monkeypatch.setattr(chat_module, "get_provider", lambda: model)

    async def send(message: str, headers: dict[str, str] | None = None) -> str:
        resp = await client.post("/api/chat", json={"message": message}, headers=headers or {})
        assert resp.status_code == 200, resp.text
        return model.prompts[-1]

    return send


def _our_enums() -> list[type[enum.Enum]]:
    """Every enum the server defines (conftest imports the app, so they're all loaded)."""
    found: list[type[enum.Enum]] = []
    todo = list(enum.Enum.__subclasses__())
    while todo:
        cls = todo.pop()
        todo.extend(cls.__subclasses__())
        if cls.__module__.startswith("agenttel_server."):
            found.append(cls)
    return found


def _context(prompt: str) -> dict:
    """The context in a prompt: its one fenced JSON block, read back."""
    assert prompt.count("```") == 2, prompt
    return json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])


def _proposal(service: str, operation: str, slo_type: SloType = SloType.AVAILABILITY, status: str = "pending") -> SloProposal:
    target = 0.999 if slo_type == SloType.AVAILABILITY else 250.0
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=service, operation_name=operation, slo_type=slo_type,
        proposed_target=target, reasoning="baseline + headroom", observed_baseline=target, headroom_pct=0.0, status=status,
    )


def _record(p: SloProposal) -> dict:
    """A proposal as the context lists it."""
    return {
        "service": p.service_name, "operation": p.operation_name, "type": p.slo_type.value,
        "target": p.proposed_target, "status": p.status,
    }


def _request(description: str, status: ApprovalStatus = ApprovalStatus.PENDING) -> ApprovalRequest:
    return ApprovalRequest(
        id=str(ULID()), agent_id="error-budget-agent", action_id=str(uuid.uuid4()), action_type="freeze_deploys",
        description=description, reasoning="Because", risk_level="high", params={"service": "checkout"}, status=status,
    )


async def _decisions_page_count(client: AsyncClient, headers: dict[str, str] | None = None) -> int:
    """The number on the sidebar's Decisions item, read as useDecisionQueue.ts reads it."""
    approvals = (await client.get("/api/approvals", headers=headers or {})).json()["data"]
    proposals = (await client.get("/api/slos/proposals?status=pending&limit=200", headers=headers or {})).json()["data"]
    return len([a for a in approvals if a["status"] in ("pending", "pending_approval")]) + len(
        [p for p in proposals if p["status"] == "pending"]
    )


async def test_no_enum_reads_as_its_class_and_member_name(ask, all_agents):
    await storage.save_service(Service(name="checkout", tier="critical"))
    await storage.save_operation(Operation(
        name="POST /pay", service_name="checkout", latency_p50_ms=45.0, latency_p99_ms=180.0, error_rate=0.002, throughput_rpm=120.0,
    ))
    slo = SloDefinition(id=str(ULID()), name="Pay", service_name="checkout", operation_name="POST /pay", slo_type=SloType.AVAILABILITY, target=0.999)
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.9, burn_rate=0.5))
    await storage.save_slo_proposal(_proposal("checkout", "POST /pay"))
    await storage.save_slo_proposal(_proposal("checkout", "POST /pay", SloType.LATENCY))
    await storage.save_incident(Incident(
        id=str(ULID()), title="Checkout slow", severity=Severity.HIGH, service_name="checkout",
        detected_at=datetime.now(timezone.utc), detected_by="error-budget-agent",
    ))
    await storage.save_approval(_request("Freeze deploys to checkout"))

    everything, slos_only = await ask(EVERYTHING), await ask(SLOS_QUESTION)

    assert list(_context(everything)) == [  # every part of it is read here
        "services", "slos", "slo_proposals", "incidents", "operations", "agents", "pending_approvals",
    ]
    assert list(_context(everything)["operations"]) == ["checkout"]
    assert "pending_approvals" not in _context(slos_only)  # its proposals come from the SLO part's own list
    for prompt in (everything, slos_only):
        written = [f"{cls.__name__}." for cls in _our_enums() if f"{cls.__name__}." in prompt]
        assert written == [], prompt
        assert "SloType." not in prompt
        assert _context(prompt)["slo_proposals"] == [
            {"service": "checkout", "operation": "POST /pay", "type": "latency", "target": 250.0, "status": "pending"},
            {"service": "checkout", "operation": "POST /pay", "type": "availability", "target": 0.999, "status": "pending"},
        ]


async def test_the_approvals_context_counts_what_the_decisions_page_counts(ask, client: AsyncClient):
    # A fresh install: proposals for 4 operations waiting, more than the 5 lines the context used to keep.
    waiting = [
        _proposal("storefront", "GET /products"), _proposal("storefront", "GET /products", SloType.LATENCY),
        _proposal("storefront", "POST /cart"), _proposal("storefront", "POST /cart", SloType.LATENCY),
        _proposal("checkout", "POST /checkout"), _proposal("checkout", "POST /checkout", SloType.LATENCY),
        _proposal("accounts", "GET /me"),
    ]
    for p in waiting:
        await storage.save_slo_proposal(p)
    # Decided or put off: not on the Decisions page.
    for status, operation in (("approved", "GET /accepted"), ("snoozed", "GET /snoozed"), ("rejected", "GET /dismissed")):
        await storage.save_slo_proposal(_proposal("accounts", operation, status=status))
    # Agent requests too: more than the 5 lines the context used to keep of them.
    asked = [f"Freeze deploys to service {i}" for i in range(7)]
    for description in asked:
        await storage.save_approval(_request(description))
    await storage.save_approval(_request("An approved freeze", ApprovalStatus.APPROVED))

    page = await _decisions_page_count(client)
    prompt = await ask(DECISIONS_QUESTION)

    assert page == 14
    context = _context(prompt)
    requests, proposals = context.get("pending_approvals", []), context.get("slo_proposals", [])
    assert len(requests) + len(proposals) == page
    assert sorted(requests, key=lambda r: r["description"]) == [
        {"risk": "high", "action": "freeze_deploys", "description": d, "agent": "error-budget-agent"} for d in sorted(asked)
    ]
    assert len(proposals) == len(waiting)
    for p in waiting:
        assert _record(p) in proposals
    for operation in ("GET /accepted", "GET /snoozed", "GET /dismissed"):
        assert operation not in prompt
    assert "An approved freeze" not in prompt


async def test_asked_about_slos_and_decisions_the_proposals_are_listed_once(ask, client: AsyncClient):
    # More waiting than the SLO part's latest 5, and the two newest already decided.
    waiting = [_proposal("checkout", f"GET /waiting/{i}") for i in range(7)]
    for p in waiting:
        await storage.save_slo_proposal(p)
    approved = _proposal("checkout", "GET /accepted", status="approved")
    rejected = _proposal("checkout", "GET /dismissed", status="rejected")
    await storage.save_slo_proposal(approved)
    await storage.save_slo_proposal(rejected)

    page = await _decisions_page_count(client)
    for question in (SLO_DECISIONS_QUESTION, "Which SLO proposals are pending?"):
        listed = _context(await ask(question))["slo_proposals"]  # one list

        # Every pending one, newest first, then the decided ones among the latest 5, newest first.
        assert listed == [_record(p) for p in (*reversed(waiting), rejected, approved)]
        assert len([p for p in listed if p["status"] == "pending"]) == page == 7


async def test_another_tenants_decisions_never_reach_the_chat(ask, client: AsyncClient, as_role):
    # Signed in: the tenant is the one in the token. An operator, as the model answers only operators and admins.
    viewer = await as_role(Role.OPERATOR)
    ours = get_tenant_id()
    await storage.save_slo_proposal(_proposal("ours", "GET /mine"))
    theirs = f"test_{uuid.uuid4().hex[:12]}"
    set_tenant_id(theirs)
    try:
        for operation in ("GET /theirs", "POST /theirs"):
            await storage.save_slo_proposal(_proposal("their-service", operation))
        await storage.save_slo_proposal(_proposal("their-service", "GET /theirs-rejected", status="rejected"))
        await storage.save_approval(_request("Their freeze"))
    finally:
        set_tenant_id(ours)

    page = await _decisions_page_count(client, viewer)
    assert page == 1
    for question in (DECISIONS_QUESTION, SLO_DECISIONS_QUESTION):
        prompt = await ask(question, viewer)

        assert _context(prompt)["slo_proposals"] == [
            {"service": "ours", "operation": "GET /mine", "type": "availability", "target": 0.999, "status": "pending"},
        ]
        assert "pending_approvals" not in _context(prompt)
        for theirs_text in ("their-service", "/theirs", "Their freeze"):
            assert theirs_text not in prompt


async def test_an_operations_error_rate_is_written_as_a_percent(ask):
    """error_rate is a fraction: 0.002 of requests failing is 0.200 %, which the context wrote as 0.002 %.
    The prompt is the question, the context as fenced JSON, then how to answer."""
    await storage.save_service(Service(name="checkout", tier="critical"))
    await storage.save_operation(Operation(
        name="POST /pay", service_name="checkout", latency_p50_ms=45.0, latency_p99_ms=180.0, error_rate=0.002, throughput_rpm=120.0,
    ))
    question = "How is the latency of checkout?"

    prompt = await ask(question)

    context, _, _ = await chat_module._gather_context(question)
    assert prompt == (
        f"User question: {question}\n\nCurrent platform data:\n{fenced_json(context)}\n\n"
        "Answer the user's question based on the data above. If the data doesn't contain\n"
        "enough information, say what's missing and suggest what the user should do\n"
        '(e.g. "seed demo data", "start the SLO agent").'
    )
    assert context["operations"]["checkout"] == [
        {"name": "POST /pay", "p50": "45ms", "p99": "180ms", "error_rate": "0.200%", "rpm": "120"},
    ]
