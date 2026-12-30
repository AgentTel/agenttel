"""The shared explanation types (models/explanation.py): WordedBy, and Evidence, whose status (ok, inconclusive,
cant_check) follows from what was seen; no data is never a 0; and the frontend has the same values."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from agenttel_server.models.agent import AgentAction
from agenttel_server.models.explanation import (
    Evidence,
    EvidenceStatus,
    Fact,
    HowKnown,
    Missing,
    Unseen,
    WordedBy,
    share_of,
)

CLIENT_TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "api" / "client.ts"
QUESTION = "Should deploys to checkout freeze?"
LEFT = Fact(code="budget_left", words="Its budget has 4% left", how_known=HowKnown.WORKED_OUT, value=0.04)
NO_DEPLOYS = Unseen(code="deploys", words="No deploys were reported", why=Missing.NO_DATA)
STORE_DOWN = Unseen(code="burn", words="The telemetry store didn't answer", why=Missing.UNREADABLE)


@pytest.mark.parametrize(("items", "status"), [
    ((LEFT,), EvidenceStatus.OK),
    ((LEFT, NO_DEPLOYS), EvidenceStatus.INCONCLUSIVE),
    ((NO_DEPLOYS,), EvidenceStatus.INCONCLUSIVE),
    ((LEFT, NO_DEPLOYS, STORE_DOWN), EvidenceStatus.CANT_CHECK),
    ((STORE_DOWN,), EvidenceStatus.CANT_CHECK),
], ids=["all-seen", "some-no-data", "only-no-data", "one-unreadable", "only-unreadable"])
def test_its_status_follows_from_what_was_seen(items, status):
    assert Evidence.of(QUESTION, *items).status is status


def test_it_reads_back_as_it_was_written():
    evidence = Evidence.of(QUESTION, LEFT, NO_DEPLOYS)
    assert evidence.model_dump(mode="json") == {
        "question": QUESTION,
        "facts": [{"code": "budget_left", "words": "Its budget has 4% left", "how_known": "worked_out", "value": 0.04}],
        "unseen": [{"code": "deploys", "words": "No deploys were reported", "why": "no_data"}],
        "worded_by": "rules",
        "status": "inconclusive",
    }
    assert Evidence.model_validate(evidence.model_dump(mode="json")) == evidence
    assert evidence.unseen_codes() == ("deploys",)


def test_no_data_is_inconclusive_never_a_share_of_zero():
    nothing = share_of("bad_share", 0, 0, words="unused", no_data="No requests in the last hour")
    assert nothing == Unseen(code="bad_share", words="No requests in the last hour", why=Missing.NO_DATA)
    assert Evidence.of(QUESTION, nothing).status is EvidenceStatus.INCONCLUSIVE

    none_bad = share_of("bad_share", 0, 1_000, words="None of 1,000 requests failed", no_data="unused")
    assert none_bad == Fact(code="bad_share", words="None of 1,000 requests failed", how_known=HowKnown.WORKED_OUT,
                            value=0.0)
    assert Evidence.of(QUESTION, none_bad).status is EvidenceStatus.OK


def test_it_holds_something():
    with pytest.raises(ValidationError, match="at least one"):
        Evidence(question=QUESTION)


def test_each_code_is_named_once():
    with pytest.raises(ValidationError, match="each code once"):
        Evidence.of(QUESTION, LEFT, Unseen(code="budget_left", words="again", why=Missing.NO_DATA))


def test_it_has_a_question_and_words_for_each_item():
    with pytest.raises(ValidationError):
        Evidence.of("", LEFT)
    with pytest.raises(ValidationError):
        Unseen(code="x", words="", why=Missing.NO_DATA)
    with pytest.raises(ValidationError):
        Fact(code="", words="w", how_known=HowKnown.MEASURED)


def test_its_status_is_never_set_by_hand():
    dumped = Evidence.of(QUESTION, NO_DEPLOYS).model_dump(mode="json")
    assert Evidence.model_validate({**dumped, "status": "ok"}).status is EvidenceStatus.INCONCLUSIVE


def test_it_cannot_be_changed_once_made():
    evidence = Evidence.of(QUESTION, LEFT)
    with pytest.raises(ValidationError):
        evidence.question = "Something else"


def test_an_action_says_who_wrote_its_words_and_by_default_says_nothing():
    action = AgentAction(id="a", agent_id="slo-agent", action_type="propose_slo", description="d", tenant_id="t")
    assert action.worded_by is None
    assert AgentAction(id="a", agent_id="slo-agent", action_type="propose_slo", description="d", tenant_id="t",
                       worded_by="model").worded_by is WordedBy.MODEL


def test_the_frontend_types_have_the_same_values():
    ts = CLIENT_TS.read_text()

    def union(name: str) -> set[str]:
        match = re.search(rf"export type {name} = ([^\n]+)", ts)
        assert match, f"{name} is missing from api/client.ts"
        return set(re.findall(r"'([^']+)'", match.group(1)))

    assert union("WordedBy") == {v.value for v in WordedBy}
    assert union("HowKnown") == {v.value for v in HowKnown}
    assert union("Missing") == {v.value for v in Missing}
    assert union("EvidenceStatus") == {v.value for v in EvidenceStatus}
    assert "export interface Evidence" in ts
