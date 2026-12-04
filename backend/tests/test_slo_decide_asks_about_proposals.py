"""The SLO agent asks the LLM which proposals to submit only when it has proposals, and only once.

Its answer only picks proposals: burn alerts, re-checks, target advice and the report come from the
analysis. So with budgets and nothing to propose it isn't asked, however many cycles run. A proposal
it was asked about isn't asked about again while it stays the same, from a cached analysis or the
hourly look; one it turned down isn't proposed to it again by reason()'s own question either.

    proposals left after what's held ──▶ none: no call
                                     ──▶ some: one call about those with no kept answer
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.schemas import SloDecideResponse
from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT, SLO_DECISION_PROMPT
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo import reads
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic


class Model:
    """Answers the SLO agent's two questions and counts them: proposals as the agent's own heuristics
    would make them, so a heuristic look later proposes the same; and ``submit`` for which to submit,
    or ``reply`` as it is."""

    def __init__(self, agent: SloAgent, submit: list[int] | None = None, reply: str | None = None) -> None:
        self.agent, self.submit, self.reply = agent, submit or [], reply
        self.asked: list[tuple[str, dict]] = []

    async def analyze(self, *, system_prompt, data, question, max_tokens=2048):
        self.asked.append((question, data))
        if question == SLO_BUDGET_ANALYSIS_PROMPT:
            content = json.dumps(self.agent._heuristic_proposals(data["operations"]))
        elif question == SLO_DECISION_PROMPT:
            content = self.reply if self.reply is not None else json.dumps({"submit_proposals": self.submit})
        else:
            raise AssertionError(f"not a question the SLO agent asks: {question[:60]}")
        return LLMResponse(content=content, model="test", usage={"input_tokens": 1, "output_tokens": 1})

    def questions(self, question: str) -> int:
        return sum(1 for asked, _ in self.asked if asked == question)


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setattr(reads, "_baseline_cache", {})
    agent = SloAgent()
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")  # safe actions still run
    return agent


def _ask(monkeypatch, model: Model) -> Model:
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    return model


def _proposal(slo_type: str = "availability", target: float = 0.995, service: str = SERVICE) -> dict:
    return {
        "service": service, "operation": OPERATION, "type": slo_type, "target": target, "baseline": 0.999,
        "headroom_pct": 10.0, "reasoning": "r", "confidence": 0.8, "provisional": False, "risk": "safe",
    }


def _proposed(actions) -> list[tuple[str, float]]:
    return [(a.params["slo_type"], a.params["target"]) for a in actions if a.action_type == "propose_slo"]


# --- No proposals: no question ---------------------------------------------------------------------


async def test_budgets_with_data_and_nothing_to_propose_never_ask_the_llm(monkeypatch, agent, memory_telemetry_store):
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    await save_slo(SloType.LATENCY, 300.0)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=5)
    model = _ask(monkeypatch, Model(agent))

    for _ in range(4):
        agent._last_fingerprint_by_tenant.clear()  # telemetry moves between runs, as it does live
        await agent.run_cycle()

    assert len(agent._last_analysis_by_tenant[get_tenant_id()]["budgets"]) == 2  # budgets with data, every cycle
    assert model.asked == []


async def test_a_cached_analysis_with_only_budgets_asks_nothing(monkeypatch, agent):
    model = _ask(monkeypatch, Model(agent))
    analysis = {"proposals": [], "budgets": [{"slo_id": "s1", "service": SERVICE, "budget_remaining": 0.5, "burn_alerts": []}]}

    for _ in range(3):
        await agent.decide(analysis)

    assert model.asked == []


# --- Proposals: one question, its answer honoured -------------------------------------------------


async def test_proposals_get_one_question_and_its_answer_picks_what_is_submitted(monkeypatch, agent):
    on_it = await save_slo(SloType.AVAILABILITY, 0.99, operation="GET /cart")
    await save_slo(SloType.AVAILABILITY, 0.99, service="elsewhere", operation="GET /x")
    model = _ask(monkeypatch, Model(agent, submit=[1]))

    actions = await agent.decide({"proposals": [_proposal(), _proposal("latency", 300.0)], "budgets": []})

    assert _proposed(actions) == [("latency", 300.0)]
    [(question, data)] = model.asked
    assert question == SLO_DECISION_PROMPT
    assert set(data) == {"proposals", "existing_slos"}  # no budgets: nothing in the answer reads them
    assert [p["type"] for p in data["proposals"]] == ["availability", "latency"]
    # The SLOs its duplicate and consistency checks need: those on the same service.
    assert data["existing_slos"] == [{
        "service": SERVICE, "operation": "GET /cart", "type": "availability", "target": 0.99, "objective": on_it.objective,
    }]


@pytest.mark.parametrize("reply", [
    "Sure! I would submit the first one.",
    "[0]",  # an array: the prompt asks for an object
    "{}",  # an object with no answer in it
    '{"skip_proposals": [{"index": 0, "reason": "no"}], "budget_alerts": []}',  # the old fields alone
])
async def test_an_unreadable_answer_submits_every_proposal_and_keeps_nothing(monkeypatch, agent, reply):
    model = _ask(monkeypatch, Model(agent, reply=reply))
    analysis = {"proposals": [_proposal(), _proposal("latency", 300.0)], "budgets": []}

    first = await agent.decide(analysis)
    again = await agent.decide(analysis)

    assert _proposed(first) == _proposed(again) == [("availability", 0.995), ("latency", 300.0)]
    assert model.questions(SLO_DECISION_PROMPT) == 2  # no answer to keep: asked again
    assert not agent._looked_at_before({"service": SERVICE, "operation": OPERATION}, "availability")


# --- An answer is kept while the proposal stays the same ------------------------------------------


async def test_a_proposal_answered_once_isnt_asked_about_again_until_it_changes(monkeypatch, agent):
    model = _ask(monkeypatch, Model(agent, submit=[1]))
    turned_down, submitted = _proposal(), _proposal("latency", 300.0)

    first = await agent.decide({"proposals": [turned_down, submitted], "budgets": []})
    # A cached analysis brings the same two back: the answer stands, either way, with no question.
    again = await agent.decide({"proposals": [turned_down, submitted], "budgets": []})
    assert _proposed(first) == _proposed(again) == [("latency", 300.0)]
    assert model.questions(SLO_DECISION_PROMPT) == 1

    # The words and the hours behind it change from look to look: still the same proposal.
    reworded = {**turned_down, "reasoning": "other words", "data_hours": 30.0}
    assert _proposed(await agent.decide({"proposals": [reworded], "budgets": []})) == []
    assert model.questions(SLO_DECISION_PROMPT) == 1

    # A new target, a first full day or a new risk is a new question, about that one only.
    model.submit = [0]
    for changed in ({**turned_down, "target": 0.99}, {**turned_down, "provisional": True}, {**turned_down, "risk": "risky"}):
        asked = model.questions(SLO_DECISION_PROMPT)
        assert _proposed(await agent.decide({"proposals": [changed, submitted], "budgets": []})) == [
            ("availability", changed["target"]), ("latency", 300.0),
        ]
        assert model.questions(SLO_DECISION_PROMPT) == asked + 1
        assert [p["target"] for p in model.asked[-1][1]["proposals"]] == [changed["target"]]
        model.submit = []
        await agent.decide({"proposals": [turned_down], "budgets": []})  # turned down again at the first
        model.submit = [0]


async def test_the_answer_reads_its_indexes_in_the_list_it_was_asked_about(monkeypatch, agent):
    model = _ask(monkeypatch, Model(agent, submit=[]))
    turned_down, new = _proposal(), _proposal("latency", 300.0)
    await agent.decide({"proposals": [turned_down], "budgets": []})

    # Only the new one is asked about, as index 0, where it is second in the agent's own list.
    model.submit = [0]
    actions = await agent.decide({"proposals": [turned_down, new], "budgets": []})

    assert [p["type"] for p in model.asked[-1][1]["proposals"]] == ["latency"]
    assert _proposed(actions) == [("latency", 300.0)]


async def test_an_index_past_the_proposals_asked_about_is_ignored(monkeypatch, agent):
    model = _ask(monkeypatch, Model(agent, submit=[1, 2, 7]))
    turned_down, submitted = _proposal(), _proposal("latency", 300.0)

    actions = await agent.decide({"proposals": [turned_down, submitted], "budgets": []})

    assert _proposed(actions) == [("latency", 300.0)]
    # The answer was read, so it is kept: the same two again ask nothing.
    assert _proposed(await agent.decide({"proposals": [turned_down, submitted], "budgets": []})) == [("latency", 300.0)]
    assert model.questions(SLO_DECISION_PROMPT) == 1


async def test_a_proposal_turned_down_counts_as_one_the_llm_proposed_nothing_for(monkeypatch, agent):
    _ask(monkeypatch, Model(agent, submit=[1]))
    entry = {"service": SERVICE, "operation": OPERATION}

    await agent.decide({"proposals": [_proposal(), _proposal("latency", 300.0)], "budgets": []})

    assert agent._looked_at_before(entry, "availability")  # reason() leaves it to the hourly heuristic look
    assert not agent._looked_at_before(entry, "latency")


# --- Over cycles: a proposal turned down costs one question ---------------------------------------


async def _operation_to_propose() -> None:
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier="critical", first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=OPERATION, service_name=SERVICE, last_seen=now))
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.002, "baseline_error_rate": 0.002, "latency_p99_ms": 180.0, "baseline_latency_p99_ms": 180.0,
        "throughput_rpm": 500.0, "latency_p50_ms": 45.0,
    })


async def test_proposals_the_llm_turns_down_arent_asked_about_again_cycle_after_cycle(monkeypatch, agent):
    await _operation_to_propose()
    model = _ask(monkeypatch, Model(agent, submit=[]))
    per_cycle: list[tuple[int, int]] = []

    for cycle in range(5):
        if cycle >= 2:
            agent._last_fingerprint_by_tenant.clear()  # telemetry moves: reason() runs again
        before = (model.questions(SLO_BUDGET_ANALYSIS_PROMPT), model.questions(SLO_DECISION_PROMPT))
        await agent.run_cycle()
        after = (model.questions(SLO_BUDGET_ANALYSIS_PROMPT), model.questions(SLO_DECISION_PROMPT))
        per_cycle.append((after[0] - before[0], after[1] - before[1]))

    first_decision = next(data for question, data in model.asked if question == SLO_DECISION_PROMPT)
    assert sorted(p["type"] for p in first_decision["proposals"]) == ["availability", "latency"]
    # One look and one question, then none: the same proposals from a cached analysis, then from
    # the hourly heuristic look (the same targets), then no look until the hour is up.
    assert per_cycle == [(1, 1), (0, 0), (0, 0), (0, 0), (0, 0)]
    assert await storage.list_slo_proposals("pending") == []


# --- The question itself -------------------------------------------------------------------------


def test_the_decision_prompt_asks_only_which_proposals_to_submit():
    # Never .format()ed: what's written is what the model is sent.
    assert "{{" not in SLO_DECISION_PROMPT and "}}" not in SLO_DECISION_PROMPT
    for gone in ("skip_proposals", "budget_alerts", "Decision 2", "budgets", "omposite"):
        assert gone not in SLO_DECISION_PROMPT
    assert "existing_slos" in SLO_DECISION_PROMPT  # says what the SLOs it's sent are for
    [example] = re.findall(r"\{.*\}", SLO_DECISION_PROMPT)
    assert SloDecideResponse.model_validate_json(example).submit_proposals == [0, 2]
    assert set(SloDecideResponse.model_fields) == {"submit_proposals"}
