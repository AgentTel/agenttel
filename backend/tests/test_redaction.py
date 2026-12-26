"""What's stored of what a caller sent or a server answered (platform/redaction.py): secrets out, size capped."""

from __future__ import annotations

import json

import pytest

from agenttel_server.platform.redaction import (
    REDACTED,
    TOO_DEEP,
    capped,
    is_secret_key,
    redact,
    stored,
)


@pytest.mark.parametrize("key", [
    "token", "access_token", "accessToken", "refresh-token", "api_key", "apiKey", "API-KEY", "x-api-key", "key",
    "signing_key", "secret", "client_secret", "Password", "db_passwd", "passphrase", "Authorization", "auth",
    "X-Auth", "Cookie", "set-cookie", "credentials", "private_key", "aws_access_key_id", "session", "session_id",
    "pin", "otp", "jwt", "signature", "Bearer",
])
def test_keys_that_look_like_secrets(key):
    assert is_secret_key(key)


@pytest.mark.parametrize("key", [
    "env", "service", "monkey", "keyword", "author", "limit", "notes", "release", "keyboard", "count",
])
def test_keys_that_dont(key):
    assert not is_secret_key(key)


def test_nested_secrets_go_whatever_the_case_and_the_rest_stays():
    value = {
        "env": "prod",
        "Headers": {"Authorization": "Bearer abc", "Accept": "json"},
        "steps": [{"name": "a", "API_TOKEN": "t1"}, {"name": "b", "nested": {"Password": "p", "keep": 1}}],
        "token": None,
    }
    assert redact(value) == {
        "env": "prod",
        "Headers": {"Authorization": REDACTED, "Accept": "json"},
        "steps": [{"name": "a", "API_TOKEN": REDACTED}, {"name": "b", "nested": {"Password": REDACTED, "keep": 1}}],
        "token": None,
    }
    assert value["Headers"]["Authorization"] == "Bearer abc"  # the original is untouched


def test_a_login_in_text_goes_too():
    assert redact({"header": "Bearer eyJhbGciOi"}) == {"header": REDACTED}
    assert redact(["basic dXNlcjpwYXNz", "a plain note"]) == [REDACTED, "a plain note"]


def test_something_too_deep_is_cut_there():
    value: dict = {}
    inner = value
    for _ in range(50):
        inner["next"] = {}
        inner = inner["next"]
    assert TOO_DEEP in json.dumps(redact(value))


def test_what_fits_is_kept_whole_and_what_doesnt_is_cut():
    assert capped({"a": "b"}, 100) == {"a": "b"}
    big = {"notes": "é" * 1000}
    kept = capped(big, 64)
    assert kept["truncated"] is True and kept["bytes"] > 64 and len(kept["preview"].encode()) <= 64


def test_stored_redacts_before_it_cuts():
    kept = stored({"token": "SECRET" * 100, "notes": "n" * 10}, 40)
    assert "SECRET" not in json.dumps(kept)
