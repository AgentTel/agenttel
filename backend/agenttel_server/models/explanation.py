"""Where an agent's words came from, and the evidence behind what it says.

    WordedBy ......... who wrote a card's or an action's words: the agent's rules (code), or the model
                       (a configured LLM). The decision is always the rules'; the model only words or ranks.
                       A failed or missing LLM call leaves the rules' words, so it reads rules.
    Evidence ......... what an agent checked to answer a question: each fact, measured or worked out, and
                       what it couldn't see and why. Its status follows from them, never set by hand:

        anything unreadable (a store or source failed) ──▶ cant_check
        else anything with no data (no requests, too few) ─▶ inconclusive
        else ──────────────────────────────────────────▶ ok

                       No data is never a 0: ``share_of`` gives an Unseen, not a share of 0, when it has
                       nothing to count. Nothing is decided on evidence that isn't ok.

Shared by every agent, so a person reads the same facts the same way on every card: the frontend shows who wrote
the words with one label (``frontend/src/ui/WordedBy.tsx``) and has the same types (``api/client.ts``).
"""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator


class WordedBy(str, Enum):
    """Who wrote the words a person reads. None, where a model has a field of this type: not said (a row written
    before it was kept), never a guess."""

    RULES = "rules"  # the agent's own code wrote them, also when an LLM call failed or wasn't made
    MODEL = "model"  # the configured LLM wrote them, from what the rules worked out


class HowKnown(str, Enum):
    """How a fact an agent checked is known."""

    MEASURED = "measured"  # read as it is: a count or reading from the telemetry store, the platform's own state
    WORKED_OUT = "worked_out"  # the agent worked it out from measured numbers (a share, a rate, a baseline)


class Missing(str, Enum):
    """Why something an agent needed wasn't seen."""

    NO_DATA = "no_data"  # looked for, and there's nothing (or too little) to go on: no requests in the window
    UNREADABLE = "unreadable"  # couldn't be read: a store or source failed, or isn't connected


class EvidenceStatus(str, Enum):
    OK = "ok"  # every fact it needed was seen
    INCONCLUSIVE = "inconclusive"  # it looked, and there's too little to go on
    CANT_CHECK = "cant_check"  # something it needed couldn't be read


class Fact(BaseModel):
    """One thing the agent looked at, and what it found."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(..., min_length=1, description="Stable name for it, for tests and the UI: snake_case")
    words: str = Field(..., min_length=1, description="What was checked and found, for a person")
    how_known: HowKnown
    value: float | None = None  # its number, when it has one


class Unseen(BaseModel):
    """One thing the agent needed and didn't see, and why not."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(..., min_length=1, description="Stable name for it, for tests and the UI: snake_case")
    words: str = Field(..., min_length=1, description="What wasn't seen and why, for a person")
    why: Missing


class Evidence(BaseModel):
    """What an agent checked to answer ``question``: its facts, what it didn't see, and the status they give."""

    model_config = ConfigDict(frozen=True)

    question: str = Field(..., min_length=1, description="What the agent was deciding, for a person")
    facts: tuple[Fact, ...] = ()
    unseen: tuple[Unseen, ...] = ()
    worded_by: WordedBy = WordedBy.RULES

    @model_validator(mode="after")
    def _codes_once(self) -> Evidence:
        codes = [item.code for item in (*self.facts, *self.unseen)]
        if len(codes) != len(set(codes)):
            raise ValueError(f"each code once, as a fact or as unseen: {codes}")
        if not codes:
            raise ValueError("evidence holds at least one fact or one thing unseen")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def status(self) -> EvidenceStatus:
        whys = {item.why for item in self.unseen}
        if Missing.UNREADABLE in whys:
            return EvidenceStatus.CANT_CHECK
        if Missing.NO_DATA in whys:
            return EvidenceStatus.INCONCLUSIVE
        return EvidenceStatus.OK

    @classmethod
    def of(cls, question: str, *items: Fact | Unseen, worded_by: WordedBy = WordedBy.RULES) -> Evidence:
        """Evidence from facts and things unseen, in any order, as ``share_of`` and its kin return them."""
        return cls(
            question=question,
            facts=tuple(i for i in items if isinstance(i, Fact)),
            unseen=tuple(i for i in items if isinstance(i, Unseen)),
            worded_by=worded_by,
        )

    def unseen_codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.unseen)


def share_of(code: str, part: float, whole: float, *, words: str, no_data: str) -> Fact | Unseen:
    """``part`` of ``whole`` (bad requests of all of them, say) as a fact worked out, or, with nothing to count, an
    Unseen with ``no_data`` as its words: never a share of 0 that reads as "none failed"."""
    if whole <= 0:
        return Unseen(code=code, words=no_data, why=Missing.NO_DATA)
    return Fact(code=code, words=words, how_known=HowKnown.WORKED_OUT, value=part / whole)
