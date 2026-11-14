"""What a chart drill-down says about the raw spans behind a selection (platform/drill.py).

Times are UTC. A selection is whole buckets of a chart, [from, to); its rollup figures always
equal the bars, and these shapes say how much of them the stored spans can show.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args

from pydantic import BaseModel

# Where By time's bars start: on the epoch's grid (each a cell of the read), or at the selection's
# start (a drag over more than 60 buckets, regrouped, the last one shorter).
Anchored = Literal["epoch", "from"]

# Why a request list can't cover every request its bars count, in the order a panel words them.
LimitedBy = Literal[
    "expired",  # the whole selection is older than the spans still held
    "expired_before",  # part of it is
    "uncounted",  # the count ran out of time
    "capped",  # the count stopped at its cap
    "sampled",  # some stored span stands for more than one request
    "not_kept",  # none of the above, and fewer requests are stored than the bars count
]
LIMITED_BY: tuple[LimitedBy, ...] = get_args(LimitedBy)


class DrillTraces(BaseModel):
    """The raw spans a selection's request list reads, as of the request's own clock.

    ``held_from`` is the first minute the list reads: where raw retention leaves spans, plus a
    margin so a listed trace still opens, never before the first bucket the bars counted, and
    never more than a lookup's 7 days before the selection's end. ``kept_days`` is the install's
    raw retention, None while the store deletes no spans.
    """

    kept_days: int | None
    held_from: datetime
    expired: bool  # nothing of the selection is held
    partly_expired: bool  # held_from falls inside what the bars counted of it


class StoredSpans(BaseModel):
    """The stored spans a request list chooses from: rows (a retried batch's duplicate included)
    and their sampling weight. Both None when the count ran out of time."""

    spans: int | None
    weight: float | None
    capped: bool = False
