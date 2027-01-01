"""storable_text and storable_name: text as Postgres can hold it (platform/stored_text.py)."""

from __future__ import annotations

from itertools import product

import pytest

from agenttel_server.models.service import capped_name
from agenttel_server.platform.stored_text import storable_name, storable_text


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("a\x00b", "ab"),
        ("a\x00\x00b\x00c", "abc"),
        ("\x00abc", "abc"),
        ("abc\x00", "abc"),
        ("\x00", ""),
        ("\x00\x00\x00", ""),
    ],
    ids=repr,
)
def test_a_nul_is_dropped(text, stored):
    assert storable_text(text) == stored


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("a\ud83db", "a\ufffdb"),  # a high one alone
        ("a\ude00b", "a\ufffdb"),  # a low one alone
        ("\ude00\ud83d", "\ufffd\ufffd"),  # a low then a high: not a pair
        ("end \ud83d", "end \ufffd"),  # a high at the end
        ("\udc00", "\ufffd"),
        ("\ud800\ud800\udc00", "\ufffd\U00010000"),  # a high alone, then a whole pair
        ("\ud83d\ude00\ude00", "\U0001f600\ufffd"),  # a low after a whole pair
        ("\ud83d\ud83d\ude00\ude00", "\ufffd\U0001f600\ufffd"),
        ("\ud83d\x00", "\ufffd"),
        ("\x00\ude00\ud83d\x00", "\ufffd\ufffd"),
        ("\ufffd\ud800", "\ufffd\ufffd"),  # a replacement character already there stays
    ],
    ids=repr,
)
def test_half_a_surrogate_pair_becomes_the_replacement_character(text, stored):
    assert storable_text(text) == stored


@pytest.mark.parametrize(
    ("text", "stored"),
    [
        ("\ud83d\ude00", "\U0001f600"),
        ("a \ud83d\ude00 b", "a \U0001f600 b"),
        ("\ud83d\x00\ude00", "\U0001f600"),  # NULs go first, then pairs
        ("\ud83d\ude00\ud83d\ude00", "\U0001f600\U0001f600"),
        ("\U0001f600\ud83d\ude00", "\U0001f600\U0001f600"),
        ("\ufeff\ud83d\ude00", "\ufeff\U0001f600"),  # a leading U+FEFF isn't taken for a byte order mark
        ("\ufeff\x00", "\ufeff"),
    ],
    ids=repr,
)
def test_a_whole_pair_held_as_two_code_points_is_its_character(text, stored):
    assert storable_text(text) == stored


@pytest.mark.parametrize(
    "text", ["", "plain ascii", "é", "日本語のテキスト", "\U0001f600", "\n\t\x7f", "\ufffd"], ids=repr,
)
def test_text_with_nothing_to_clean_is_returned_as_given(text):
    copy = "".join(list(text))  # the same text, but not the literal object the test holds
    assert storable_text(copy) is copy


def test_what_it_returns_encodes_as_utf_8_holds_no_nul_and_cleans_to_itself():
    alphabet = ("a", "\x00", "\ud83d", "\ude00", "\udc00", "é")
    checked = 0
    for length in range(4):
        for letters in product(alphabet, repeat=length):
            text = "".join(letters)
            stored = storable_text(text)
            stored.encode("utf-8")  # raises on half a pair
            assert "\x00" not in stored, repr(text)
            assert storable_text(stored) == stored, repr(text)
            checked += 1
    assert checked == 1 + 6 + 36 + 216


def test_a_long_name_is_cut_as_ingest_cuts_it():
    assert storable_name("a" * 300) == "a" * 256
    assert storable_name("a" * 300) == capped_name("a" * 300)
    assert storable_name("\x00" * 10 + "a" * 256) == "a" * 256  # NULs go before the cut
    assert storable_name("a" * 255 + "\ud83d\ude00") == "a" * 255 + "\U0001f600"  # the whole character kept
    assert storable_name("a" * 256 + "\ud83d\ude00") == "a" * 256
    assert storable_name("checkout\x00") == "checkout"
    assert storable_name("") == ""
