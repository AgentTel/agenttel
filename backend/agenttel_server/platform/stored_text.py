"""Text as Postgres can hold it: the one cleaner for what is written there.

    text ──▶ storable_text ──▶ each NUL (U+0000) dropped
                              half a surrogate pair ──▶ U+FFFD
                              a whole pair held as two code points ──▶ its one character
    name ──▶ storable_name ──▶ storable_text, then cut to 256 characters as ingest cuts a
                              service or operation name (models.service.capped_name)

Postgres holds no NUL in text or jsonb, and UTF-8 can't encode half a surrogate pair, so asyncpg
can't send one: a write that carries either fails, and the whole row with it. Text reaches the
database from whoever sends telemetry (service and operation names keep a NUL at ingest), from an
agent and from a person. This cleans such text rather than refusing it: the request door,
``api/odd_input.py``, refuses it in a request, but a row that records what happened has to be
written. Text with nothing to clean is returned as given, not copied.

A whole pair held as two code points is one character written oddly (json reads a ``\\u`` escape
pair that way), so it is joined, not replaced. A name is cleaned before it's cut, so the cut falls
between characters and never inside a pair. A cleaned name can equal another name: ``a<NUL>b`` and
``ab`` are both stored as ``ab``.

Every writer and every agent plugin uses these two: a cleaner of its own fails
``tests/test_stored_text_guard.py``.
"""

from __future__ import annotations

import re

from agenttel_server.models.service import capped_name

# What storable_text changes: a NUL, or any surrogate code point (half a pair, or half of a whole one).
_TO_CLEAN = re.compile("[\\x00\\ud800-\\udfff]")
# Half a surrogate pair: a high one not followed by a low one, or a low one not after a high one.
_HALF_SURROGATE_PAIR = re.compile("[\\ud800-\\udbff](?![\\udc00-\\udfff])|(?<![\\ud800-\\udbff])[\\udc00-\\udfff]")


def storable_text(text: str) -> str:
    """``text`` as Postgres can hold it: each NUL dropped, half a surrogate pair as U+FFFD, and a whole pair
    held as two code points as its one character. Nothing else changes; text with nothing to clean is returned
    as given. What it returns encodes as UTF-8, holds no NUL and cleans to itself."""
    if _TO_CLEAN.search(text) is None:
        return text
    halves_replaced = _HALF_SURROGATE_PAIR.sub("\ufffd", text.replace("\x00", ""))
    # What is left of the surrogates is whole pairs: UTF-16 reads each as its one character.
    return halves_replaced.encode("utf-16", "surrogatepass").decode("utf-16")


def storable_name(name: str) -> str:
    """A service or operation name as Postgres can hold it and ingest keeps it: cleaned by storable_text, then
    cut to its first 256 characters (capped_name), between characters."""
    return capped_name(storable_text(name))
