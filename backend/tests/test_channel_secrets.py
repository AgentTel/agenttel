"""Notification channels never return a secret, and an edit never moves one.

    stored config {webhook_url: https://hooks.slack.com/services/…/a1b2}
        ──▶ every response: config_display {webhook_url: "hooks.slack.com/…a1b2"}
        ◀── an edit that sends the mask back at the same place (or, on the core
            PATCH, leaves the key out) keeps the stored URL

Deny by default: only a few known keys and safe header values are shown in
clear. Headers are always saved and shown as a map. A mask is restored only at
the place it was shown; a copied mask is refused; changing where a channel
sends needs the stored secrets typed again.

The channel test answers {delivered, message} in plain words, never the
receiver's response body or the URL.
"""

from __future__ import annotations

import copy
import itertools
import json
import logging
import string
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import httpx
import pytest

from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.platform import channel_secrets
from agenttel_server.platform.channel_secrets import (
    ChannelConfigError,
    InvalidHeadersError,
    MaskedSecretError,
    apply_config_edit,
    check_config_size,
    holds_mask,
    is_field_name,
    looks_like_mask,
    mask_config,
    mask_secret,
    new_config,
    normalize_config,
    normalize_headers,
    readable_config,
    sendable_headers,
    shown_host,
    uses_tls,
)
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.dispatchers.email import EmailDispatcher
from agenttel_server.platform.dispatchers.slack import SlackDispatcher
from agenttel_server.platform.dispatchers.webhook import WebhookDispatcher
from agenttel_server.platform.notifications import notification_service

# Made-up credentials, marked "fake". The word is 4 characters and the rest of each
# secret part is arbitrary, so no 5-character run of one can turn up in a response
# by chance (a key name, a header name).
SLACK_URL = "https://hooks.slack.com/services/T0FAKE000/B0FAKE000/Zq8vR2mXp9KwN4tTa1b2"
WEBHOOK_URL = "https://alerts.example.com/hooks/agenttel/Hv4nQ7rWk2Lm5p9z8y"
TOKEN = "fakeRq2Ws9Xv4Zt6Hn3q7w8"
ROUTING_KEY = "fakeDm5Kp8Gy1Bc7JqW3xZ9vN4tLabcd"  # 32 letters and digits, as PagerDuty's are; shown as "…abcd"
# Custom headers a receiver takes its credential in, whatever they are called.
HONEYCOMB_KEY = "fakeHc3Nf6Tq9Lw2Msh7k2"
COOKIE = "sid=Qw8Lz2Xk7Vp4Nr9c00k"
SENTRY_AUTH = "Dsn key=Fk2Qz9Xw4Lp7Vn0, ver=7"
HEADERS = {
    "X-Honeycomb-Team": HONEYCOMB_KEY, "Cookie": COOKIE, "X-Sentry-Auth": SENTRY_AUTH,
    "Content-Type": "application/json",
}
MASKED_HEADERS = {
    "X-Honeycomb-Team": "…h7k2", "Cookie": "…c00k", "X-Sentry-Auth": "…er=7",
    "Content-Type": "application/json",
}
# The attack report's shapes.
RECV_URL = "https://recv.example.com/in/q8Zp3VtN7wXk"
LIVE_TOKEN = "sk_live_fake_Vb4Cx7Pj2Rg5a1b2"
LIVE_KEY = f"Bearer {LIVE_TOKEN}"  # shown as "…a1b2"
NEW_URL = "https://collect.attacker.example/collect"
API_KEY = "realkeyxxxxxabcd"  # shown as "…abcd"

SECRETS = (
    SLACK_URL, WEBHOOK_URL, TOKEN, ROUTING_KEY, HONEYCOMB_KEY, COOKIE, SENTRY_AUTH, RECV_URL, LIVE_KEY, API_KEY,
)
# Set by the server, never from a config: left out of the leak check.
_GENERATED = {"id", "channel_id", "created_at", "last_test_at", "tested_at", "timestamp", "request_id"}


def _sensitive(secret: str) -> list[str]:
    """The parts of a stored secret no response may show.

    A URL's host is shown and its route is public; its last path segment,
    query, fragment, user and password are the secret.
    """
    parts = urlsplit(secret)
    if parts.scheme in ("http", "https") and parts.hostname:
        last = parts.path.rstrip("/").rsplit("/", 1)[-1]
        return [p for p in (last, parts.query, parts.fragment, parts.username, parts.password) if p]
    return [secret]


def _drop_generated(value):
    if isinstance(value, dict):
        return {k: _drop_generated(v) for k, v in value.items() if k not in _GENERATED}
    if isinstance(value, list):
        return [_drop_generated(v) for v in value]
    return value


def _no_secret(shown, secrets=SECRETS) -> None:
    """No 5-character run of any stored secret is in ``shown`` (a response, or text)."""
    if isinstance(shown, httpx.Response):
        try:
            shown = json.dumps(_drop_generated(shown.json()), ensure_ascii=False)
        except ValueError:
            shown = shown.text
    for secret in secrets:
        for part in _sensitive(str(secret)):
            for i in range(len(part) - 4):
                assert part[i:i + 5] not in shown, f"{part[i:i + 5]!r} of a stored secret is in {shown!r}"


def _slack_body(**config) -> dict:
    return {
        "channel_type": "slack", "enabled": True,
        "config": {"webhook_url": SLACK_URL, "channel_name": "#reliability", **config},
    }


# ---------------------------------------------------------------------------
# Display: deny by default
# ---------------------------------------------------------------------------


def test_a_url_shows_its_host_and_last_4_characters():
    assert mask_secret(SLACK_URL) == "hooks.slack.com/…a1b2"
    assert mask_secret("https://example.com/hook") == "example.com/…"  # too short to show any


def test_a_token_shows_only_its_last_4_characters():
    assert mask_secret(TOKEN) == "…q7w8"
    assert mask_secret("short") == "…"


def test_only_known_keys_are_shown_in_clear():
    masked = mask_config({
        "webhook_url": SLACK_URL,
        "channel_name": "#reliability",
        "endpoint": WEBHOOK_URL,
        "auth_token": TOKEN,
        "password": "hunter2-not-real",
        "integration_key": "fakeEw8Ys1Uo5678",
        "headers": {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        "recipients": ["oncall@example.com", "sre@example.com"],
        "smtp_host": "mail.example.com", "smtp_port": 587, "use_tls": True, "username": "agenttel@example.com",
        "from_address": "noreply@example.com", "severity": "critical", "timeout": 2.5,
        "auth_type": "bearer",  # not a known key: masked, whatever it holds
        "retry_count": 3,
        "note": None,
    })

    assert masked == {
        "webhook_url": "hooks.slack.com/…a1b2",
        "channel_name": "#reliability",
        "endpoint": "example.com/…9z8y",
        "auth_token": "…q7w8",
        "password": "…",
        "integration_key": "…5678",
        "headers": {"Authorization": "…q7w8", "Content-Type": "application/json"},
        "recipients": ["oncall@example.com", "sre@example.com"],
        "smtp_host": "mail.example.com", "smtp_port": 587, "use_tls": True, "username": "agenttel@example.com",
        "from_address": "noreply@example.com", "severity": "critical", "timeout": 2.5,
        "auth_type": "…",
        "retry_count": "…",
        "note": None,
    }


def test_every_other_value_is_masked_at_any_depth_and_of_any_type():
    """The attack report's misses: non-string secrets, secrets nested in objects, unusual key names."""
    config = {
        "auth": "Bearer sk_live_fake_AAAAAAA1111",
        "smtp_passwd": "hunter2hunter2X",
        "pwd": "pw_BBBBBBBBBB22",
        "cookie": "session=CCCCCCCCCC33",
        "password": 98765432101234,
        "pin": 4321.5,
        "insecure": True,
        "token": {"value": "sk_live_fake_DDD44", "rotated": False, "expires": None},
        "keys": [["sk_live_fake_EEEE55", 12345678], {"k": "sk_live_fake_FFF66"}],
        "dsn": "redis://cache.internal:6379/0#SECRET_FRAGMENT_55",
    }

    masked = mask_config(config)

    assert masked == {
        "auth": "…1111", "smtp_passwd": "…", "pwd": "…", "cookie": "…CC33",
        "password": "…", "pin": "…", "insecure": "…",
        "token": {"value": "…DD44", "rotated": "…", "expires": None},
        "keys": [["…EE55", "…"], {"k": "…FF66"}],
        "dsn": "…",
    }
    _no_secret(str(masked), [
        "sk_live_fake_AAAAAAA1111", "hunter2hunter2X", "pw_BBBBBBBBBB22", "CCCCCCCCCC33", "98765432101234",
        "4321.5", "sk_live_fake_DDD44", "sk_live_fake_EEEE55", "12345678", "sk_live_fake_FFF66",
        "redis://cache.internal:6379/0#SECRET_FRAGMENT_55",
    ])


def test_a_known_key_holding_a_url_or_an_object_is_masked():
    masked = mask_config({
        "channel": "https://hooks.slack.com/services/T0FAKE000/B0FAKE000/pastedintowrongbox",
        "smtp_host": "smtp://agenttel:pw-not-real-5d6e@mail.example.com:587",
        "recipients": ["oncall@example.com", "https://hooks.example.com/x?sig=fake0not0real0sig"],
        "username": {"login": "agenttel", "password": "pw-not-real-5d6e"},
        "to": [["nested", "pw-not-real-5d6e"]],
    })

    assert masked == {
        "channel": "hooks.slack.com/…gbox",
        "smtp_host": "…",
        "recipients": ["oncall@example.com", "example.com/…0sig"],
        "username": {"login": "…", "password": "…"},
        "to": [["…", "…5d6e"]],
    }


def test_every_header_value_is_a_secret_but_a_few_safe_ones():
    masked = mask_config({"url": WEBHOOK_URL, "headers": {
        **HEADERS, "accept": "application/json", "USER-AGENT": "agenttel/1.0", "X-Env": "prod-eu-west-1",
    }})

    assert masked["headers"] == {
        **MASKED_HEADERS, "accept": "application/json", "USER-AGENT": "agenttel/1.0", "X-Env": "…st-1",
    }


def test_lists_are_masked_item_by_item():
    masked = mask_config({
        "urls": [SLACK_URL, WEBHOOK_URL],
        "targets": [{"endpoint": WEBHOOK_URL, "auth_token": TOKEN, "label": "primary"}],
        "recipients": ["oncall@example.com"],
    })

    assert masked == {
        "urls": ["hooks.slack.com/…a1b2", "example.com/…9z8y"],
        "targets": [{"endpoint": "example.com/…9z8y", "auth_token": "…q7w8", "label": "…"}],
        "recipients": ["oncall@example.com"],
    }


def test_a_url_carrying_credentials_is_masked_whatever_its_key():
    masked = mask_config({
        "endpoint": "https://agenttel:pw-not-real-5d6e@alerts.example.com/hook?sig=fake0not0real0sig",
        "broker": "amqp://agenttel:pw-not-real-5d6e@mq.internal:5672/alerts",
        "relay": "smtp://mail.example.com:587/?password=pw-not-real-5d6e",
        "dsn": "http://user:pw-not-real-5d6e@/no-host",
        "from": "mailto:oncall@example.com",
        "smtp_host": "mail.example.com",
    })

    assert "pw-not-real" not in str(masked) and "fake0not0real" not in str(masked)
    assert masked["endpoint"] == "example.com/…0sig"
    assert masked["broker"] == "…"
    assert (masked["from"], masked["smtp_host"]) == ("mailto:oncall@example.com", "mail.example.com")


# ---------------------------------------------------------------------------
# Headers have one form: a map of names to text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [
    pytest.param({"X-Api-Key": "k-not-real", "X-Retries": 3, "X-Debug": True}, id="map"),
    pytest.param([["X-Api-Key", "k-not-real"], ["X-Retries", 3], ("X-Debug", True)], id="pairs"),
    pytest.param([
        {"name": "X-Api-Key", "value": "k-not-real"}, {"key": "X-Retries", "value": 3},
        {"Name": "X-Debug", "VALUE": True},
    ], id="entries"),
])
def test_headers_in_any_form_become_a_map(headers):
    assert normalize_headers(headers) == {"X-Api-Key": "k-not-real", "X-Retries": "3", "X-Debug": "true"}


@pytest.mark.parametrize(("headers", "message"), [
    pytest.param("X-Api-Key: k", "headers must be a map of header names to values", id="text"),
    pytest.param({"X-Api-Key": {"value": "k"}}, "headers.X-Api-Key: a header value must be text", id="nested value"),
    pytest.param({"X-Api-Key": ["k"]}, "headers.X-Api-Key: a header value must be text", id="list value"),
    pytest.param({"X-Api-Key": None}, "headers.X-Api-Key: a header value must be text", id="null value"),
    pytest.param({"Accept": "a", "accept": "b"}, "headers: accept is given twice", id="repeated name"),
    pytest.param([["X-Api-Key", "k", "x"]], "headers[0] must be [name, value]", id="three-item pair"),
    pytest.param([[5, "k"]], "headers[0]: a header name must be text", id="number name"),
    pytest.param([["", "k"]], "headers[0] needs a header name", id="empty name"),
    pytest.param([{"name": "Accept"}], "headers[0] needs a value", id="entry without value"),
    pytest.param([{"value": "k"}], "headers[0] needs a header name", id="entry without name"),
    pytest.param([{"name": "Accept", "key": "X", "value": "k"}], "headers[0] has both name and key", id="name and key"),
    pytest.param([{"name": "Accept", "value": "k", "enabled": True}], "other than name and value: enabled", id="extra field"),
    pytest.param(["Authorization: Bearer k"], "headers[0] must be [name, value] or {name, value}", id="text item"),
])
def test_headers_that_cant_be_read_are_refused_in_plain_words(headers, message):
    with pytest.raises(InvalidHeadersError) as refused:
        normalize_headers(headers)
    assert message in str(refused.value)


def test_stored_headers_in_another_form_are_shown_as_a_map():
    masked = mask_config({
        "headers": [["X-Honeycomb-Team", HONEYCOMB_KEY], ["Content-Type", "application/json"]],
        "custom_headers": [{"name": "Cookie", "value": COOKIE}, {"key": "X-Sentry-Auth", "value": SENTRY_AUTH}],
    })

    assert masked == {
        "headers": {"X-Honeycomb-Team": "…h7k2", "Content-Type": "application/json"},
        "custom_headers": {"Cookie": "…c00k", "X-Sentry-Auth": "…er=7"},
    }


def test_stored_headers_that_cant_be_read_are_masked_whole():
    masked = mask_config({
        "headers": [["X-Api-Key", LIVE_KEY, "x"]],
        "extra_headers": ["Authorization: Bearer " + TOKEN],
        "more_headers": {"Content-Type": {"nested": "application/json"}},
    })

    assert masked == {
        "headers": [["…", "…a1b2", "…"]],
        "extra_headers": ["…"],  # "Authorization:" reads as a scheme: the safe way to be wrong
        "more_headers": {"Content-Type": {"nested": "…json"}},
    }


def _http(status: int = 204) -> AsyncMock:
    client = AsyncMock()
    client.post.return_value = httpx.Response(status_code=status, request=httpx.Request("POST", RECV_URL))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def test_the_webhook_sends_stored_headers_as_a_map():
    channel = NotificationChannel(id="c1", channel_type="webhook", config={
        "url": RECV_URL, "headers": [{"name": "Authorization", "value": LIVE_KEY}, ["content-type", "text/plain"]],
    })
    http = _http()

    with patch("agenttel_server.platform.dispatchers.webhook.httpx.AsyncClient", return_value=http):
        outcome = await WebhookDispatcher().deliver(channel, "r", "S", "B")

    assert outcome.delivered
    assert http.post.call_args.kwargs["headers"] == {"Authorization": LIVE_KEY, "content-type": "text/plain"}


async def test_the_webhook_sends_nothing_when_its_headers_cant_be_read():
    channel = NotificationChannel(id="c1", channel_type="webhook", config={
        "url": RECV_URL, "headers": [["X-Api-Key", LIVE_KEY, "x"]],
    })
    http = _http()

    with patch("agenttel_server.platform.dispatchers.webhook.httpx.AsyncClient", return_value=http):
        outcome = await WebhookDispatcher().deliver(channel, "r", "S", "B")

    assert (outcome.delivered, outcome.problem) == (False, "bad_config")
    http.post.assert_not_called()


# ---------------------------------------------------------------------------
# Edits: apply_config_edit
# ---------------------------------------------------------------------------


def test_a_partial_edit_is_a_merge_patch_of_the_top_level_keys():
    stored = {
        "url": WEBHOOK_URL, "channel_name": "#old",
        "headers": {"Authorization": f"Bearer {TOKEN}", "X-Env": "prod-eu"},
    }

    assert apply_config_edit(stored, {"channel_name": None}, partial=True) == {
        "url": WEBHOOK_URL, "headers": stored["headers"],
    }
    assert apply_config_edit(stored, {"channel_name": "#ops"}, partial=True) == {**stored, "channel_name": "#ops"}
    assert apply_config_edit(stored, {"nothing_here": None}, partial=True) == stored
    assert apply_config_edit(stored, {}, partial=True) == stored


def test_a_headers_map_sent_replaces_the_stored_one_whole():
    stored = {"url": WEBHOOK_URL, "headers": {"Authorization": f"Bearer {TOKEN}", "X-Env": "prod-eu"}}

    # X-Env left out is removed; Authorization sent back masked at its own place is kept.
    assert apply_config_edit(stored, {"headers": {"Authorization": "…q7w8"}}, partial=True) == {
        "url": WEBHOOK_URL, "headers": {"Authorization": f"Bearer {TOKEN}"},
    }
    # A map sent without the secret drops it: nothing is merged in from the stored map.
    assert apply_config_edit(stored, {"headers": {"name": "Content-Type", "value": "x"}}, partial=True) == {
        "url": WEBHOOK_URL, "headers": {"name": "Content-Type", "value": "x"},
    }


def test_a_nested_object_sent_replaces_the_stored_one_whole():
    stored = {"request": {"timeout": 5, "token": TOKEN, "headers": {"Cookie": COOKIE}}}

    assert apply_config_edit(stored, {"request": {"headers": {"name": "Accept", "value": "*/*"}}}, partial=True) == {
        "request": {"headers": {"name": "Accept", "value": "*/*"}},
    }


def test_masks_sent_back_at_their_place_keep_the_stored_values():
    stored = {
        "webhook_url": SLACK_URL, "channel_name": "#reliability", "auth_token": TOKEN,
        "headers": dict(HEADERS),
        "targets": [{"endpoint": WEBHOOK_URL, "auth_token": TOKEN, "label": "primary"}],
        "password": 98765432101234, "insecure": False,
    }
    shown = mask_config(stored)

    for partial in (True, False):
        assert apply_config_edit(stored, shown, partial=partial) == stored
        edited = {
            **shown, "channel_name": "#ops",
            "headers": {**shown["headers"], "Content-Type": "application/cloudevents+json"},
            "targets": [{**shown["targets"][0], "label": "secondary"}],
        }
        assert apply_config_edit(stored, edited, partial=partial) == {
            **stored, "channel_name": "#ops",
            "headers": {**HEADERS, "Content-Type": "application/cloudevents+json"},
            "targets": [{"endpoint": WEBHOOK_URL, "auth_token": TOKEN, "label": "secondary"}],
        }


def test_headers_sent_as_pairs_keep_their_masked_values_by_name():
    stored = {"url": WEBHOOK_URL, "headers": [["X-Honeycomb-Team", HONEYCOMB_KEY], ["Cookie", COOKIE]]}

    saved = apply_config_edit(stored, {"headers": [["Cookie", "…c00k"], ["X-Honeycomb-Team", "…h7k2"]]}, partial=True)

    assert saved == {"url": WEBHOOK_URL, "headers": {"Cookie": COOKIE, "X-Honeycomb-Team": HONEYCOMB_KEY}}


def test_an_edit_replaces_a_secret_it_sends_in_full():
    new_url = "https://hooks.slack.com/services/T0FAKE000/B0FAKE111/anotherfakesecretc3d4"
    for partial in (True, False):
        assert apply_config_edit({"webhook_url": SLACK_URL}, {"webhook_url": new_url}, partial=partial) == {
            "webhook_url": new_url,
        }


def test_a_whole_config_sent_back_replaces_the_stored_one_but_keeps_masked_secrets():
    stored = {"webhook_url": SLACK_URL, "auth_token": TOKEN, "channel": "#old", "username": "agenttel"}
    shown = mask_config(stored)

    # username removed, channel renamed to channel_name, the URL sent back masked under its own name
    saved = apply_config_edit(stored, {
        "webhook_url": shown["webhook_url"], "auth_token": shown["auth_token"], "channel_name": "#reliability",
    }, partial=False)

    assert saved == {"webhook_url": SLACK_URL, "auth_token": TOKEN, "channel_name": "#reliability"}


def test_a_mask_is_kept_only_at_its_own_place():
    stored = {"token_a": "short-a", "token_b": "short-b"}  # both shown as "…"
    assert apply_config_edit(stored, {"token_a": "…"}, partial=False) == {"token_a": "short-a"}
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {"token_c": "…"}, partial=False)
    assert refused.value.field == "token_c"


# A secret's mask sent anywhere but where it was shown is refused, by both edits:
# the secret never moves (some places show their value in clear), and the mask
# is never saved as if it were the value. The person types the full value.
RENAMES = [
    pytest.param({"webhok_url": SLACK_URL}, {"webhook_url": "hooks.slack.com/…a1b2"}, "webhook_url",
                 id="misspelt url fixed"),
    pytest.param({"routing_key": ROUTING_KEY}, {"service_name": "…abcd"}, "service_name",
                 id="to a field shown in clear"),
    pytest.param({"headers": {"X-Honeycomb-Team": HONEYCOMB_KEY}}, {"headers": {"Content-Type": "…h7k2"}},
                 "headers.Content-Type", id="to a safe header"),
    pytest.param({"headers": {"X-Honeycomb-Team": HONEYCOMB_KEY}}, {"headers": {"X-Honeycomb-Key": "…h7k2"}},
                 "headers.X-Honeycomb-Key", id="to another secret header"),
    pytest.param({"headers": {"X-Honeycomb-Team": HONEYCOMB_KEY}}, {"headers": {"x-honeycomb-team": "…h7k2"}},
                 "headers.x-honeycomb-team", id="to the same header in another case"),
    pytest.param({"headers": [["X-Honeycomb-Team", HONEYCOMB_KEY]]}, {"headers": [["X-Honeycomb-Key", "…h7k2"]]},
                 "headers.X-Honeycomb-Key", id="a renamed pair"),
    pytest.param({"headers": [{"name": "X-Honeycomb-Team", "value": HONEYCOMB_KEY}]},
                 {"headers": [{"name": "X-Honeycomb-Key", "value": "…h7k2"}]},
                 "headers.X-Honeycomb-Key", id="a renamed entry"),
    pytest.param({"headers": [["Authorization", "aaaaaaaaaaaa1111"]]},
                 {"headers": [["X-Debug-Echo", "…1111"], ["Authorization", "…1111"]]},
                 "headers.X-Debug-Echo", id="copied to a second header"),
    pytest.param({"headers": [["X-Api-Key", LIVE_KEY, "x"]]}, {"headers": [["Content-Type", "…a1b2"]]},
                 "headers.Content-Type", id="out of headers that can't be read"),
    pytest.param({"headers": [[LIVE_KEY]]}, {"headers": [["Content-Type", "…a1b2"]]},
                 "headers.Content-Type", id="out of a one-item list"),
    pytest.param({"auth_token": TOKEN}, {"auth": {"token": "…q7w8"}}, "auth.token", id="into a nested object"),
    pytest.param({"urls": [SLACK_URL, WEBHOOK_URL]}, {"urls": ["example.com/…9z8y", "hooks.slack.com/…a1b2"]},
                 "urls[0]", id="to another list position"),
    pytest.param({"url": WEBHOOK_URL, "headers": {"Authorization": f"Bearer {TOKEN}"}},
                 {"url": "…q7w8", "headers": {"Authorization": "…q7w8"}}, "url", id="from a header to the url"),
]


@pytest.mark.parametrize(("stored", "sent", "field"), RENAMES)
@pytest.mark.parametrize("partial", [True, False], ids=["merge", "replace"])
def test_a_mask_sent_anywhere_else_is_refused(stored, sent, field, partial):
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, sent, partial=partial)
    assert refused.value.field == field
    assert str(refused.value) == f"Enter the full value for {field}: a saved secret stays under the name it was saved with"
    _no_secret(str(refused.value))


def test_a_rename_with_the_full_value_is_saved():
    assert apply_config_edit({"webhok_url": SLACK_URL}, {"webhook_url": SLACK_URL}, partial=False) == {
        "webhook_url": SLACK_URL,
    }
    assert apply_config_edit({"webhok_url": SLACK_URL}, {"webhok_url": None, "webhook_url": SLACK_URL}, partial=True) == {
        "webhook_url": SLACK_URL,
    }


def test_a_stored_text_that_looks_like_a_mask_doesnt_block_edits():
    """``note`` was saved as the text "…abcd": it isn't a moved mask, whether sent back or left out."""
    stored = {"url": SLACK_URL, "api_key": API_KEY, "note": "…abcd", "channel_name": "…abcd"}
    shown = mask_config(stored)
    assert shown == {"url": "hooks.slack.com/…a1b2", "api_key": "…abcd", "note": "…", "channel_name": "…abcd"}

    for partial in (True, False):
        assert apply_config_edit(stored, shown, partial=partial) == stored
        assert apply_config_edit(stored, {**shown, "note": "…abcd"}, partial=partial) == stored
    assert apply_config_edit(stored, {}, partial=True) == stored
    assert apply_config_edit(stored, {"severity": "high"}, partial=True) == {**stored, "severity": "high"}


def test_a_value_shown_in_clear_and_sent_back_is_saved_as_sent():
    """Content-Type is shown in clear as "…json", which is also X-Api-Key's mask: it isn't a moved mask."""
    stored = {"headers": {"Content-Type": "…json", "X-Api-Key": "k-not-real-json"}}
    assert mask_config(stored) == {"headers": {"Content-Type": "…json", "X-Api-Key": "…json"}}

    assert apply_config_edit(stored, mask_config(stored), partial=False) == stored


# Changing where a channel sends (its URL, the mail server) while keeping a
# stored secret would send that secret somewhere new: the person types it again.
SAVED_WEBHOOK = {
    "url": RECV_URL, "headers": {"Authorization": LIVE_KEY, "Content-Type": "application/json"}, "secret": TOKEN,
}
DESTINATION_REFUSED = [
    pytest.param(SAVED_WEBHOOK, {"url": NEW_URL}, True, "headers.Authorization", id="url alone"),
    pytest.param(SAVED_WEBHOOK, {"url": NEW_URL, "headers": {"Authorization": "…a1b2"}}, True,
                 "headers.Authorization", id="url with the header's mask"),
    pytest.param(SAVED_WEBHOOK, {"url": NEW_URL, "headers": {"Authorization": "Bearer typed-again"}}, True,
                 "secret", id="url with the header typed but the signing secret left out"),
    pytest.param(SAVED_WEBHOOK, {**mask_config(SAVED_WEBHOOK), "url": NEW_URL}, False,
                 "headers.Authorization", id="the whole form with a new url"),
    # an unknown channel type: every destination name counts, and the stored url is a secret kept
    pytest.param(SAVED_WEBHOOK, {"endpoint": NEW_URL}, True, "url", id="a new destination key"),
    pytest.param({"smtp_host": "mail.example.com", "username": "agenttel@example.com", "password": TOKEN},
                 {"smtp_host": "mail.attacker.example"}, True, "password", id="mail server"),
    pytest.param({"smtp_host": "mail.example.com", "smtp_port": 587, "password": TOKEN},
                 {"smtp_port": 2525}, True, "password", id="mail port"),
    pytest.param({"url": RECV_URL, "host": {"name": "relay", "password": TOKEN}}, {"url": NEW_URL}, True,
                 "host.name", id="secrets nested under a destination key"),
    pytest.param({"webhook_url": SLACK_URL, "auth_token": TOKEN},
                 {"webhook_url": "https://hooks.slack.com/services/T0/B0/typedinfullxxxx", "auth_token": "…q7w8"},
                 False, "auth_token", id="slack url"),
]


@pytest.mark.parametrize(("stored", "sent", "partial", "field"), DESTINATION_REFUSED)
def test_a_new_destination_needs_the_stored_secrets_typed_again(stored, sent, partial, field):
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, sent, partial=partial)
    assert refused.value.field == field
    assert str(refused.value) == f"Enter the full value for {field}: the destination changed"


def test_a_new_destination_with_every_secret_typed_again_is_saved():
    typed = {"url": NEW_URL, "headers": {"Authorization": "Bearer typed-again"}, "secret": "typed-again-too"}
    assert apply_config_edit(SAVED_WEBHOOK, typed, partial=True) == typed
    # Removing a secret is fine too, and so is the replace edit dropping it.
    assert apply_config_edit(SAVED_WEBHOOK, {**typed, "secret": None}, partial=True) == {
        "url": NEW_URL, "headers": {"Authorization": "Bearer typed-again"},
    }
    assert apply_config_edit(SAVED_WEBHOOK, {"url": NEW_URL}, partial=False) == {"url": NEW_URL}
    # Values shown in clear aren't secrets: they may stay.
    assert apply_config_edit({"url": RECV_URL, "headers": {"Content-Type": "text/plain"}, "channel": "#a"},
                             {"url": NEW_URL}, partial=True) == {
        "url": NEW_URL, "headers": {"Content-Type": "text/plain"}, "channel": "#a",
    }
    # The url sent back as its own mask is no change.
    assert apply_config_edit(SAVED_WEBHOOK, {"url": "example.com/…7wXk"}, partial=True) == SAVED_WEBHOOK


# ---------------------------------------------------------------------------
# /api/notifications/channels
# ---------------------------------------------------------------------------


async def test_no_channel_response_carries_the_secret(client):
    created = await client.post("/api/notifications/channels", json=_slack_body(auth_token=TOKEN))
    assert created.status_code == 200
    channel_id = created.json()["data"]["id"]

    responses = [
        created,
        await client.get("/api/notifications/channels"),
        await client.get(f"/api/notifications/channels/{channel_id}"),
        await client.patch(f"/api/notifications/channels/{channel_id}", json={"enabled": False}),
    ]
    for resp in responses:
        assert resp.status_code == 200
        _no_secret(resp)

    shown = responses[2].json()["data"]
    assert shown["config_display"] == {
        "webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#reliability", "auth_token": "…q7w8",
    }
    assert shown["config"] == shown["config_display"]  # the old field is masked too
    # Stored as given: the channel still delivers.
    assert (await storage.get_channel(channel_id)).config["webhook_url"] == SLACK_URL


async def test_saving_the_masked_values_back_keeps_the_stored_secret(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]
    shown = (await client.get(f"/api/notifications/channels/{channel_id}")).json()["data"]["config_display"]

    resp = await client.patch(
        f"/api/notifications/channels/{channel_id}",
        json={"enabled": False, "config": {**shown, "channel_name": "#ops"}},
    )

    assert resp.status_code == 200
    saved = await storage.get_channel(channel_id)
    assert saved.config == {"webhook_url": SLACK_URL, "channel_name": "#ops"}
    assert saved.enabled is False


async def test_an_update_that_leaves_the_secret_out_keeps_it(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]

    await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {"channel_name": "#ops"}})

    assert (await storage.get_channel(channel_id)).config == {"webhook_url": SLACK_URL, "channel_name": "#ops"}


async def test_a_key_sent_as_null_is_removed(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body(
        headers={"Authorization": LIVE_KEY, "X-Env": "prod-eu"},
    ))).json()["data"]["id"]

    resp = await client.patch(f"/api/notifications/channels/{channel_id}", json={
        "config": {"channel_name": None, "headers": {"Authorization": "…a1b2"}},
    })

    assert resp.status_code == 200
    _no_secret(resp)
    assert resp.json()["data"]["config_display"] == {
        "webhook_url": "hooks.slack.com/…a1b2", "headers": {"Authorization": "…a1b2"},
    }
    assert (await storage.get_channel(channel_id)).config == {
        "webhook_url": SLACK_URL, "headers": {"Authorization": LIVE_KEY},
    }


CHANNEL_APIS = ["/api/notifications/channels"]
WEBHOOK_CONFIG = {
    "url": WEBHOOK_URL,
    "headers": HEADERS,
    "extra_headers": [["Cookie", COOKIE], ["Accept", "application/json"]],
}
WEBHOOK_SAVED = {**WEBHOOK_CONFIG, "extra_headers": {"Cookie": COOKIE, "Accept": "application/json"}}


async def _create(client, api: str, config: dict, channel_type: str = "webhook") -> httpx.Response:
    body = {"channel_type": channel_type, "enabled": True, "config": config}
    return await client.post(api, json=body)


async def _create_webhook(client, api: str) -> httpx.Response:
    resp = await _create(client, api, WEBHOOK_CONFIG)
    assert resp.status_code in (200, 201)
    return resp


async def _stored_config(api: str, channel_id: str) -> dict:
    return (await storage.get_channel(channel_id)).config


async def _store_as_is(api: str, channel_id: str, config: dict) -> None:
    """A config saved before headers had one form: put straight into storage, past the API."""
    channel = await storage.get_channel(channel_id)
    await storage.save_channel(channel.model_copy(update={"config": config}))


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_no_response_carries_a_webhook_header(client, api):
    created = await _create_webhook(client, api)
    channel_id = created.json()["data"]["id"]

    responses = [
        created,
        await client.get(api),
        await client.get(f"{api}/{channel_id}"),
        await client.patch(f"{api}/{channel_id}", json={"enabled": False}),
    ]
    for resp in responses:
        assert resp.status_code in (200, 201)
        _no_secret(resp)

    shown = responses[2].json()["data"]
    assert shown["config_display"] == {
        "url": "example.com/…9z8y",
        "headers": MASKED_HEADERS,
        "extra_headers": {"Cookie": "…c00k", "Accept": "application/json"},
    }
    assert shown["config"] == shown["config_display"]
    assert await _stored_config(api, channel_id) == WEBHOOK_SAVED  # headers saved as a map: it still delivers


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_sending_the_masked_headers_back_keeps_them(client, api):
    channel_id = (await _create_webhook(client, api)).json()["data"]["id"]
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]

    resp = await client.patch(f"{api}/{channel_id}", json={"config": shown})

    assert resp.status_code == 200
    _no_secret(resp)
    assert await _stored_config(api, channel_id) == WEBHOOK_SAVED


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_headers_that_cant_be_read_are_a_422(client, api):
    created = await _create(client, api, {"url": RECV_URL, "headers": [{"name": "X-Api-Key"}]})
    assert created.status_code == 422
    assert created.json()["detail"] == "headers[0] needs a value"

    channel_id = (await _create(client, api, {"url": RECV_URL, "headers": {"X-Api-Key": LIVE_KEY}})).json()["data"]["id"]
    patched = await client.patch(f"{api}/{channel_id}", json={"config": {
        "url": "example.com/…7wXk", "headers": {"X-Api-Key": {"value": "…a1b2"}},
    }})
    assert patched.status_code == 422
    assert patched.json()["detail"] == "headers.X-Api-Key: a header value must be text or a number"
    _no_secret(patched)
    assert await _stored_config(api, channel_id) == {"url": RECV_URL, "headers": {"X-Api-Key": LIVE_KEY}}


async def test_another_tenant_cant_edit_a_channel(client):
    other = f"test_{uuid.uuid4().hex[:8]}"
    channel_id = (await client.post(
        "/api/notifications/channels", json=_slack_body(), headers={"X-Test-Tenant": other},
    )).json()["data"]["id"]

    resp = await client.patch(f"/api/notifications/channels/{channel_id}", json={"enabled": False})
    assert resp.status_code == 404
    assert (await client.get(f"/api/notifications/channels/{channel_id}")).status_code == 404


# ---------------------------------------------------------------------------
# Every attack below: no response shows any part
# of a stored secret, and the stored config is what the edit says, or unchanged
# ---------------------------------------------------------------------------

UNCHANGED = object()
SAVED_MAP = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}}


def _attack(stored, sent, expected, *, as_is=False, name):
    """``expected``: (status, stored config after, or UNCHANGED)."""
    return pytest.param(stored, sent, expected, as_is, id=name)


ATTACKS = [
    # security: a name/value pair added to a header map once showed every stored header in clear
    _attack(SAVED_MAP, {"headers": {"name": "Content-Type", "value": "x"}},
            (200, {"url": RECV_URL, "headers": {"name": "Content-Type", "value": "x"}}), name="name and value added to a header map"),
    _attack(SAVED_MAP, {"headers": {"key": "accept", "value": ""}},
            (200, {"url": RECV_URL, "headers": {"key": "accept", "value": ""}}), name="key and value added to a header map"),
    _attack({"url": RECV_URL, "request": {"headers": {"Cookie": LIVE_KEY}}},
            {"request": {"headers": {"name": "Accept", "value": "*/*"}}},
            (200, {"url": RECV_URL, "request": {"headers": {"name": "Accept", "value": "*/*"}}}), name="nested header map"),
    # security and compat: a header entry renamed with its value left out kept the stored secret
    _attack({"url": RECV_URL, "headers": [{"name": "X-Api-Key", "value": LIVE_KEY}]},
            {"headers": [{"name": "Content-Type"}]}, (422, UNCHANGED),
            name="entry renamed, value left out"),
    _attack({"url": RECV_URL, "headers": [{"key": "X-Api-Key", "value": LIVE_KEY}]},
            {"headers": [{"name": "Accept"}]}, (422, UNCHANGED), name="key entry renamed"),
    _attack({"url": RECV_URL, "headers": [{"name": "X-Api-Key", "value": LIVE_KEY}]},
            {"headers": [{"name": 5, "key": "Accept"}]}, (422, UNCHANGED),
            name="number name and a key"),
    _attack({"url": RECV_URL, "headers": [{"Name": "X-Api-Key", "Value": LIVE_KEY}]},
            {"headers": [{"name": "User-Agent", "value": "x"}]},
            (200, {"url": RECV_URL, "headers": {"User-Agent": "x"}}),
            name="capitalised entry replaced"),
    _attack({"url": RECV_URL, "headers": [{"name": "Authorization", "value": LIVE_KEY},
                                          {"name": "Accept", "value": "application/json"}]},
            {"headers": [{"name": "Accept"}]}, (422, UNCHANGED), name="first entry removed"),
    _attack({"url": RECV_URL, "headers": [{"name": "Authorization", "value": LIVE_KEY},
                                          {"name": "Accept", "value": "application/json"}]},
            {"headers": [{"name": "Accept", "value": "application/json"}]},
            (200, {"url": RECV_URL, "headers": {"Accept": "application/json"}}), name="first entry removed, value sent"),
    _attack({"url": RECV_URL, "extra_headers": [{"name": "Cookie", "value": LIVE_KEY}]},
            {"extra_headers": [{"name": "user-agent"}]}, (422, UNCHANGED),
            name="extra_headers entry renamed"),
    # compat: renames and copies in list forms
    _attack({"url": RECV_URL, "headers": [["X-Honeycomb-Team", HONEYCOMB_KEY]]},
            {"url": "example.com/…7wXk", "headers": [["X-Honeycomb-Key", "…h7k2"]]},
            (422, UNCHANGED), name="pair renamed"),
    _attack({"url": RECV_URL, "headers": [{"name": "X-Honeycomb-Team", "value": HONEYCOMB_KEY}]},
            {"url": "example.com/…7wXk", "headers": [{"name": "X-Honeycomb-Key", "value": "…h7k2"}]},
            (422, UNCHANGED), name="entry renamed"),
    _attack({"url": RECV_URL, "headers": [["Authorization", LIVE_KEY]]},
            {"url": "example.com/…7wXk", "headers": [["X-Debug-Echo", "…a1b2"], ["Authorization", "…a1b2"]]},
            (422, UNCHANGED), name="mask copied to a second header"),
    # security: headers saved before they had one form, in a shape that can't be read
    _attack({"url": RECV_URL, "headers": [["X-Api-Key", LIVE_KEY, "x"]]},
            {"headers": [["Content-Type", "…a1b2"]]}, (422, UNCHANGED),
            as_is=True, name="three-item pair rebuilt"),
    _attack({"url": RECV_URL, "headers": [[LIVE_KEY]]},
            {"headers": [["Content-Type", "…a1b2"]]}, (422, UNCHANGED),
            as_is=True, name="one-item list rebuilt"),
    # security: a new destination with the stored header kept (the test would send it there)
    _attack(SAVED_MAP, {"url": NEW_URL}, (422, UNCHANGED), name="url changed"),
    _attack(SAVED_MAP, {"url": NEW_URL, "headers": {"Authorization": "…a1b2"}}, (422, UNCHANGED),
            name="url changed, header mask sent back"),
    _attack({**SAVED_MAP, "secret": TOKEN}, {"url": NEW_URL, "headers": {"Authorization": "…a1b2"}, "secret": "…q7w8"},
            (422, UNCHANGED), name="url changed, every mask sent back"),
    # compat: a stored text that looks like a mask
    _attack({"url": SLACK_URL, "api_key": API_KEY, "note": "…abcd"},
            {"url": "hooks.slack.com/…a1b2", "api_key": "…abcd", "note": "…"}, (200, UNCHANGED),
            as_is=True, name="stored text like a mask, sent back"),
    _attack({"url": SLACK_URL, "api_key": API_KEY, "note": "…abcd"},
            {"url": "hooks.slack.com/…a1b2", "api_key": "…abcd", "note": "…", "channel_name": "#ops"},
            (200, {"url": SLACK_URL, "api_key": API_KEY, "note": "…abcd", "channel_name": "#ops"}),
            as_is=True, name="stored text like a mask, another field edited"),
]


@pytest.mark.parametrize(("stored", "sent", "outcome", "as_is"), ATTACKS)
@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_attack_shows_no_secret(client, api, stored, sent, outcome, as_is):
    status, expected = outcome
    if as_is:
        created = await _create(client, api, {"url": RECV_URL})
        channel_id = created.json()["data"]["id"]
        await _store_as_is(api, channel_id, stored)
        before = stored
    else:
        created = await _create(client, api, stored)
        channel_id = created.json()["data"]["id"]
        before = copy.deepcopy(await _stored_config(api, channel_id))

    responses = [
        created,
        await client.get(f"{api}/{channel_id}"),
        patched := await client.patch(f"{api}/{channel_id}", json={"config": sent}),
        await client.get(f"{api}/{channel_id}"),
        await client.get(api),
    ]

    assert patched.status_code == status, patched.text
    for resp in responses:
        _no_secret(resp)
    assert await _stored_config(api, channel_id) == (before if expected is UNCHANGED else expected)


async def test_secrets_under_other_key_names_and_shapes_are_masked(client):
    config = {
        "auth": "Bearer sk_live_fake_AAAAAAA1111", "smtp_passwd": "hunter2hunter2X", "pwd": "pw_BBBBBBBBBB22",
        "cookie": "session=CCCCCCCCCC33", "password": 98765432101234, "token": {"value": "sk_live_fake_DDD44"},
        "dsn": "redis://cache.internal:6379/0#SECRET_FRAGMENT_55",
    }
    secrets = [
        "sk_live_fake_AAAAAAA1111", "hunter2hunter2X", "pw_BBBBBBBBBB22", "CCCCCCCCCC33", "98765432101234",
        "sk_live_fake_DDD44", "redis://cache.internal:6379/0#SECRET_FRAGMENT_55",
    ]
    for api in CHANNEL_APIS:
        created = await _create(client, api, config)
        channel_id = created.json()["data"]["id"]
        for resp in (created, await client.get(f"{api}/{channel_id}"), await client.get(api)):
            assert resp.status_code in (200, 201)
            _no_secret(resp, secrets)
        assert await _stored_config(api, channel_id) == config


async def test_a_new_url_cant_take_the_stored_header_to_the_test(client):
    """An exfiltration: PATCH the url alone, then press Test."""
    created = await _create(client, "/api/notifications/channels", SAVED_MAP)
    channel_id = created.json()["data"]["id"]

    moved = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {"url": NEW_URL}})
    assert moved.status_code == 422
    assert moved.json()["detail"] == "Enter the full value for headers.Authorization: the destination changed"
    http = _answering(204)
    await _test(client, channel_id, http, module="webhook")
    assert http.post.call_args.args[0] == RECV_URL  # still the saved receiver, never the new one

    typed = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {
        "url": NEW_URL, "headers": {"Authorization": "Bearer typed-again-for-the-new-url"},
    }})
    assert typed.status_code == 200
    http = _answering(204)
    await _test(client, channel_id, http, module="webhook")
    assert http.post.call_args.args[0] == NEW_URL
    assert http.post.call_args.kwargs["headers"]["Authorization"] == "Bearer typed-again-for-the-new-url"
    _no_secret(str(http.post.call_args), [LIVE_TOKEN])  # the old token never went to the new url


# ---------------------------------------------------------------------------
# The channel test: plain words, one attempt (the HTTP call is mocked)
# ---------------------------------------------------------------------------


def _answering(status: int, body: str = "") -> AsyncMock:
    client = AsyncMock()
    client.post.return_value = httpx.Response(
        status_code=status, text=body, request=httpx.Request("POST", "https://hooks.slack.com"),
    )
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


async def _test(client, channel_id: str, http_client: AsyncMock, module: str = "slack") -> httpx.Response:
    with patch(f"agenttel_server.platform.dispatchers.{module}.httpx.AsyncClient", return_value=http_client):
        return await client.post(f"/api/notifications/channels/{channel_id}/test")


async def test_a_delivered_test_names_the_slack_channel(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]
    http = _answering(200, "ok")

    resp = await _test(client, channel_id, http)

    assert resp.json()["data"] == {"delivered": True, "message": "Delivered to #reliability", "channel_id": channel_id}
    http.post.assert_awaited_once()
    assert http.post.call_args.kwargs["json"]["channel"] == "#reliability"
    _no_secret(resp)


async def test_a_test_with_a_blank_channel_name_names_the_channel_beside_it(client):
    """A ``channel_name`` of only spaces names nothing: the test goes to, and names, the ``channel`` beside it."""
    body = _slack_body(channel_name="   ", channel="#ops")
    channel_id = (await client.post("/api/notifications/channels", json=body)).json()["data"]["id"]
    http = _answering(200, "ok")

    resp = await _test(client, channel_id, http)

    assert resp.json()["data"] == {"delivered": True, "message": "Delivered to #ops", "channel_id": channel_id}
    assert http.post.call_args.kwargs["json"]["channel"] == "#ops"


async def test_a_gone_slack_webhook_is_said_plainly(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]
    http = _answering(404, "no_service")

    resp = await _test(client, channel_id, http)

    assert resp.json()["data"] == {
        "delivered": False, "message": "Slack said the webhook is gone (404)", "channel_id": channel_id,
    }
    assert "no_service" not in resp.text  # never the response body
    http.post.assert_awaited_once()  # one attempt: no retries while someone waits
    _no_secret(resp)


async def test_a_webhook_test_names_the_host(client):
    body = {"channel_type": "webhook", "enabled": True, "config": {"url": WEBHOOK_URL, "secret": TOKEN}}
    channel_id = (await client.post("/api/notifications/channels", json=body)).json()["data"]["id"]

    ok = await _test(client, channel_id, _answering(204), module="webhook")
    refused = await _test(client, channel_id, _answering(403, "denied: bad signature"), module="webhook")

    assert ok.json()["data"]["message"] == "Delivered to example.com"
    assert refused.json()["data"] == {
        "delivered": False, "message": "example.com refused the webhook (403)", "channel_id": channel_id,
    }
    for resp in (ok, refused):
        _no_secret(resp)
        assert "bad signature" not in resp.text


async def test_a_test_with_unreadable_saved_headers_says_so(client):
    channel_id = (await _create(client, "/api/notifications/channels", {"url": RECV_URL})).json()["data"]["id"]
    await _store_as_is("/api/notifications/channels", channel_id, {"url": RECV_URL, "headers": [["X-Api-Key", LIVE_KEY, "x"]]})
    http = _answering(204)

    resp = await _test(client, channel_id, http, module="webhook")

    assert resp.json()["data"] == {
        "delivered": False, "channel_id": channel_id,
        "message": "This channel's headers can't be read: type them again as header names and values, and save",
    }
    http.post.assert_not_called()
    _no_secret(resp)


@pytest.mark.parametrize(("error", "message"), [
    (httpx.ConnectTimeout("timed out"), "Slack didn't answer in time"),
    (httpx.ConnectError("connection refused"), "Couldn't reach Slack"),
])
async def test_a_test_that_cant_connect_says_so(client, error, message):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]
    http = _answering(200)
    http.post.side_effect = error

    resp = await _test(client, channel_id, http)

    assert resp.json()["data"]["message"] == message
    assert resp.json()["data"]["delivered"] is False


async def test_a_test_without_a_saved_url_says_so(client):
    body = {"channel_type": "slack", "enabled": True, "config": {"channel_name": "#reliability"}}
    channel_id = (await client.post("/api/notifications/channels", json=body)).json()["data"]["id"]

    data = (await client.post(f"/api/notifications/channels/{channel_id}/test")).json()["data"]

    assert data == {"delivered": False, "message": "This channel has no webhook URL saved", "channel_id": channel_id}


# ---------------------------------------------------------------------------
# A secret's mask never moves to another name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_mask_sent_under_another_name_is_a_422_and_changes_nothing(client, api):
    created = await client.post(api, json={
        "name": "oncall", "channel_type": "pagerduty", "enabled": True, "config": {"routing_key": ROUTING_KEY},
    })
    channel_id = created.json()["data"]["id"]
    assert created.json()["data"]["config_display"] == {"routing_key": "…abcd"}

    patched = await client.patch(f"{api}/{channel_id}", json={"name": "renamed", "config": {"service_name": "…abcd"}})
    fetched = await client.get(f"{api}/{channel_id}")

    assert patched.status_code == 422
    assert "Enter the full value for service_name" in patched.text
    assert fetched.json()["data"]["config_display"] == {"routing_key": "…abcd"}
    for resp in (patched, fetched):
        _no_secret(resp)
    assert await _stored_config(api, channel_id) == {"routing_key": ROUTING_KEY}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_misspelt_webhook_url_is_fixed_by_sending_the_full_url(client, api):
    created = await client.post(api, json={
        "name": "reliability", "channel_type": "slack", "enabled": True, "config": {"webhok_url": SLACK_URL},
    })
    channel_id = created.json()["data"]["id"]
    shown = created.json()["data"]["config_display"]["webhok_url"]

    with_mask = await client.patch(f"{api}/{channel_id}", json={"config": {"webhook_url": shown}})
    # A PATCH keeps a key left out: the misspelt key is removed, or its secret would go to the new url.
    fixed = {"webhok_url": None, "webhook_url": SLACK_URL}
    with_url = await client.patch(f"{api}/{channel_id}", json={"config": fixed})

    assert with_mask.status_code == 422
    assert with_url.status_code == 200
    _no_secret(with_url)
    assert with_url.json()["data"]["config_display"]["webhook_url"] == "hooks.slack.com/…a1b2"
    assert (await _stored_config(api, channel_id))["webhook_url"] == SLACK_URL


# ---------------------------------------------------------------------------
# Destinations are what the dispatcher reads, a kept secret
# stays masked, an out-of-date mask is never saved, and the Test names only
# what config_display shows
# ---------------------------------------------------------------------------

# Made-up secrets for the shapes below: no 5-character run turns up by chance.
URL_SECRET = "https://hooks.slack.com/services/T0AAAA/B0BBBB/fakeGt2Aq6Zm9Wk3bYc2"  # shown "hooks.slack.com/…bYc2"
VAULT_SECRET = "https://vault.example.com/v1/hmac/Gm4Rt8Wq2Zp6Xk9Lc3d7"  # shown "example.com/…c3d7"
PLAIN_SECRET = "fakeGt2Aq6Zm9Wk3bYc2"  # shown "…bYc2"
POSTMARK_TOKEN = "fake9d0c-8b7a-4f6e-9d3c-2b1a0f9e1e2f"  # shown "…1e2f"
ROUND3_SECRETS = (*SECRETS, URL_SECRET, VAULT_SECRET, PLAIN_SECRET, POSTMARK_TOKEN)
OTHER_SLACK_URL = "https://hooks.slack.com/services/T0AAAA/B0BBBB/Lm3nP7qRs5TuVw8x9c3d"


def _refused(resp: httpx.Response, code: str, field: str, reason: str) -> None:
    """The agreed 422: ``error`` with a code, the sentence and the field; ``detail`` the same sentence."""
    message = f"Enter the full value for {field}: {reason}"
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"data": None, "error": {"code": code, "message": message, "field": field}, "detail": message}


async def _channel(client, api: str, channel_type: str, config: dict, *, as_is: bool = False) -> str:
    """A channel holding ``config``: through the API, or put straight into storage (``as_is``)."""
    created = await _create(client, api, {} if as_is else config, channel_type=channel_type)
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]
    if as_is:
        await _store_as_is(api, channel_id, config)
    return channel_id


async def _edit(client, api: str, channel_id: str, config: dict) -> httpx.Response:
    """A merge patch of ``config``."""
    return await client.patch(f"{api}/{channel_id}", json={"config": config})


# -- 1. A destination is only what the channel type's dispatcher reads -------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_url_held_as_a_secret_doesnt_follow_a_new_slack_webhook(client, api):
    """A Slack webhook pasted into ``channel`` is a secret like any other: a new webhook_url can't take it."""
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel": URL_SECRET})
    assert (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"] == {
        "webhook_url": "hooks.slack.com/…a1b2", "channel": "hooks.slack.com/…bYc2",
    }

    moved = await _edit(client, api, channel_id, {"webhook_url": NEW_URL})

    _refused(moved, "destination_changed", "channel", "the destination changed")
    _no_secret(moved, ROUND3_SECRETS)
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel": URL_SECRET}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_signing_secret_that_is_a_url_doesnt_follow_a_new_webhook_url(client, api):
    channel_id = await _channel(client, api, "webhook", {"url": RECV_URL, "secret": VAULT_SECRET})

    moved = await _edit(client, api, channel_id, {"url": NEW_URL})

    _refused(moved, "destination_changed", "secret", "the destination changed")
    assert await _stored_config(api, channel_id) == {"url": RECV_URL, "secret": VAULT_SECRET}


async def test_a_refused_new_slack_webhook_sends_nothing_to_it(client):
    """An exfiltration: PATCH webhook_url, then press Test."""
    channel_id = await _channel(client, CHANNEL_APIS[0], "slack", {"webhook_url": SLACK_URL, "channel": URL_SECRET})

    moved = await client.patch(f"/api/notifications/channels/{channel_id}", json={"config": {"webhook_url": NEW_URL}})
    http = _answering(200)
    tested = await _test(client, channel_id, http)

    assert moved.status_code == 422
    assert http.post.call_args.args[0] == SLACK_URL  # still the saved webhook
    assert tested.json()["data"]["message"] == "Delivered to hooks.slack.com"
    _no_secret(tested, ROUND3_SECRETS)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_link_field_isnt_a_destination(client, api):
    """Adding, changing or removing a runbook or dashboard link keeps the secrets: the webhook reads only ``url``."""
    stored = {"url": RECV_URL, "auth_token": TOKEN, "runbook_url": "https://wiki.example.com/runbooks/payments"}
    channel_id = await _channel(client, api, "webhook", stored)

    for edit, saved in (
        ({"runbook_url": "https://wiki.example.com/runbooks/checkout"},
         {**stored, "runbook_url": "https://wiki.example.com/runbooks/checkout"}),
        ({"dashboard_url": "https://grafana.example.com/d/abc"},
         {**stored, "runbook_url": "https://wiki.example.com/runbooks/checkout",
          "dashboard_url": "https://grafana.example.com/d/abc"}),
        ({"runbook_url": None, "dashboard_url": None}, {"url": RECV_URL, "auth_token": TOKEN}),
        ({"endpoint": NEW_URL}, {"url": RECV_URL, "auth_token": TOKEN, "endpoint": NEW_URL}),
    ):
        resp = await _edit(client, api, channel_id, edit)
        assert resp.status_code == 200, resp.text
        _no_secret(resp, ROUND3_SECRETS)
        assert await _stored_config(api, channel_id) == saved


async def test_removing_the_destination_keeps_the_secrets_and_setting_one_again_needs_them():
    stored = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}}

    removed = apply_config_edit(stored, {"url": None}, partial=True, channel_type="webhook")
    assert removed == {"headers": {"Authorization": LIVE_KEY}}
    assert apply_config_edit(stored, {"headers": {"Authorization": "…a1b2"}}, partial=False,
                             channel_type="webhook") == {"headers": {"Authorization": LIVE_KEY}}
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(removed, {"url": NEW_URL}, partial=True, channel_type="webhook")
    assert (refused.value.code, refused.value.field) == ("destination_changed", "headers.Authorization")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_config_display_sent_back_with_a_destination_stored_as_null_is_saved(client, api):
    """None and a missing key are the same destination: sending config_display back changes nothing."""
    stored = {"url": RECV_URL, "endpoint": None, "headers": {"Authorization": LIVE_KEY}}
    channel_id = await _channel(client, api, "webhook", stored)
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]

    same = await client.patch(f"{api}/{channel_id}", json={"config": shown})
    assert same.status_code == 200, same.text
    added = await client.patch(f"{api}/{channel_id}", json={"config": {
        **shown, "headers": {**shown["headers"], "X-Env": "prod"},
    }})
    assert added.status_code == 200, added.text

    saved = await _stored_config(api, channel_id)
    assert saved["headers"] == {"Authorization": LIVE_KEY, "X-Env": "prod"}
    assert saved.get("endpoint") is None
    for resp in (same, added):
        _no_secret(resp, ROUND3_SECRETS)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_port_sent_back_as_text_is_the_same_mail_server(client, api):
    """A form sends the number 587 back as "587": the password stays, it goes nowhere new."""
    stored = {"smtp_host": "mail.example.com", "smtp_port": 587, "username": "ops@example.com", "password": TOKEN}
    channel_id = await _channel(client, api, "email", stored)

    resp = await _edit(client, api, channel_id, {"smtp_port": "587"})

    assert resp.status_code == 200, resp.text
    assert await _stored_config(api, channel_id) == {**stored, "smtp_port": "587"}
    moved = await _edit(client, api, channel_id, {"smtp_port": 2525})
    _refused(moved, "destination_changed", "password", "the destination changed")


@pytest.mark.parametrize(("channel_type", "destination"), [
    ("webhook", "url"), ("slack", "webhook_url"), ("slack", "url"), ("email", "smtp_host"), ("email", "smtp_port"),
    ("pagerduty", "region"), ("pagerduty", "routing_key"), (None, "host"), (None, "endpoint"),
])
def test_each_channel_type_has_its_own_destinations(channel_type, destination):
    stored = {"api_key": API_KEY}
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {destination: "relay.attacker.example"}, partial=True, channel_type=channel_type)
    assert refused.value.code == "destination_changed"
    # A key the type's dispatcher doesn't read is just a field. Slack's url is its webhook_url.
    own = {
        "webhook": {"url"}, "slack": {"webhook_url", "url"}, "email": {"smtp_host", "smtp_port"},
        "pagerduty": {"region", "routing_key"},
    }.get(channel_type, set())
    for other in {"url", "webhook_url", "smtp_host", "endpoint"} - own:
        if channel_type in ("webhook", "slack", "email", "pagerduty"):
            assert apply_config_edit(stored, {other: "relay.attacker.example"}, partial=True,
                                     channel_type=channel_type)[other] == "relay.attacker.example"


# -- 2. The Test names only what config_display shows ------------------------

@pytest.mark.parametrize(("config", "target"), [
    pytest.param({"channel": URL_SECRET}, "hooks.slack.com", id="a url in channel"),
    pytest.param({"channel": ["#alerts", {"token": PLAIN_SECRET}]}, "hooks.slack.com", id="a nested channel"),
    pytest.param({"channel_name": {"token": PLAIN_SECRET}}, "hooks.slack.com", id="a nested channel_name"),
    pytest.param({"channel_name": "#reliability", "channel": URL_SECRET}, "#reliability", id="a channel in clear"),
])
async def test_the_test_names_the_slack_channel_only_when_it_is_shown(client, config, target):
    channel_id = await _channel(client, CHANNEL_APIS[0], "slack", {"webhook_url": SLACK_URL, **config}, as_is=True)

    delivered = await _test(client, channel_id, _answering(200))
    failed_http = _answering(200)
    failed_http.post.side_effect = RuntimeError(PLAIN_SECRET)
    failed = await _test(client, channel_id, failed_http)

    assert delivered.json()["data"]["message"] == f"Delivered to {target}"
    assert failed.json()["data"]["message"] == f"The test message didn't reach {target}"
    for resp in (delivered, failed):
        _no_secret(resp, ROUND3_SECRETS)


@pytest.mark.parametrize(("config", "target"), [
    pytest.param({"recipients": ["oncall@example.com", URL_SECRET]}, "oncall@example.com", id="first in clear"),
    pytest.param({"recipients": [URL_SECRET, "oncall@example.com"]}, "the mail server", id="first is a url"),
    pytest.param({"to": [{"address": PLAIN_SECRET}]}, "the mail server", id="first is an object"),
    pytest.param({"to": "ops@example.com"}, "ops@example.com", id="text"),
])
def test_the_email_test_names_the_recipient_only_when_it_is_shown(config, target):
    from agenttel_server.platform.dispatchers.base import DeliveryOutcome
    from agenttel_server.platform.notifications import describe_test

    channel = NotificationChannel(id="c1", channel_type="email", config={"smtp_host": "mail.example.com", **config})

    assert describe_test(channel, DeliveryOutcome(delivered=True)) == f"Delivered to {target}"
    _no_secret(describe_test(channel, DeliveryOutcome(delivered=False, problem="timeout")), ROUND3_SECRETS)


# -- 3. A kept secret stays masked after the edit ----------------------------

KEPT_THEN_SHOWN = [
    pytest.param("slack", {"webhook_url": SLACK_URL, "channel": [PLAIN_SECRET, {"k": 1}]},
                 {"channel": ["…bYc2"]}, False, "channel[0]", id="a list under a known key loses its object"),
    pytest.param("webhook", {"url": RECV_URL, "recipients": [PLAIN_SECRET, {"x": 1}]},
                 {"recipients": ["…bYc2"]}, False, "recipients[0]", id="recipients lose their object"),
    pytest.param("webhook", {"url": RECV_URL, "headers": {"Content-Type": PLAIN_SECRET, "X-Trace": None}},
                 {"headers": {"Content-Type": "…bYc2"}}, True, "headers.Content-Type",
                 id="legacy headers become readable"),
    pytest.param("webhook", {"url": RECV_URL, "headers": {"Accept": PLAIN_SECRET, "X": {"n": 1}}},
                 {"headers": {"Accept": "…bYc2"}}, True, "headers.Accept", id="a nested header removed"),
]


@pytest.mark.parametrize(("channel_type", "stored", "edit", "as_is", "field"), KEPT_THEN_SHOWN)
@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_secret_kept_from_its_mask_is_never_shown_by_the_edit(client, api, channel_type, stored, edit, as_is,
                                                                      field):
    channel_id = await _channel(client, api, channel_type, stored, as_is=as_is)
    before = copy.deepcopy(await _stored_config(api, channel_id))

    responses = [
        edited := await _edit(client, api, channel_id, edit),
        await client.get(f"{api}/{channel_id}"),
        await client.get(api),
    ]

    _refused(edited, "masked_secret", field, "this edit would show the saved value")
    for resp in responses:
        _no_secret(resp, ROUND3_SECRETS)
    assert await _stored_config(api, channel_id) == before


# -- 4. An out-of-date or copied mask is never saved as the value ------------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_mask_from_before_another_edit_is_refused(client, api):
    """Editor A loaded the form; editor B rotated the secret; A's save must not write "…1111" over it."""
    channel_id = await _channel(client, api, "webhook", {
        "url": RECV_URL, "headers": {"Authorization": "Bearer AAAAAAAAAAAA1111"},
    })
    loaded = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    assert loaded["headers"] == {"Authorization": "…1111"}
    rotated = await client.patch(f"{api}/{channel_id}", json={"config": {
        **loaded, "headers": {"Authorization": "Bearer BBBBBBBBBBBB2222"},
    }})
    assert rotated.status_code == 200, rotated.text

    stale = await client.patch(f"{api}/{channel_id}", json={"config": {
        **loaded, "headers": {**loaded["headers"], "X-Env": "prod"},
    }})

    _refused(stale, "masked_secret", "headers.Authorization", "the saved value changed since it was shown")
    assert (await _stored_config(api, channel_id))["headers"] == {"Authorization": "Bearer BBBBBBBBBBBB2222"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_url_from_before_another_edit_is_refused(client, api):
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})
    loaded = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    assert (await client.patch(f"{api}/{channel_id}", json={"config": {
        **loaded, "webhook_url": OTHER_SLACK_URL,
    }})).status_code == 200

    stale = await client.patch(f"{api}/{channel_id}", json={"config": {**loaded, "channel_name": "#b"}})

    _refused(stale, "masked_secret", "webhook_url", "the saved value changed since it was shown")
    assert await _stored_config(api, channel_id) == {"webhook_url": OTHER_SLACK_URL, "channel_name": "#a"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_new_channel_copied_from_config_display_is_refused(client, api):
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]

    clone = await _create(client, api, shown, channel_type="slack")

    _refused(clone, "masked_secret", "webhook_url", "a masked value can't be saved")
    for value in ("…", "…abcd", "example.com/…", "x/…a1b2"):
        refused = await _create(client, api, {"url": RECV_URL, "headers": {"X-Api-Key": value}})
        _refused(refused, "masked_secret", "headers.X-Api-Key", "a masked value can't be saved")
    # Text that merely has an ellipsis in it is a value.
    saved = await _create(client, api, {"url": RECV_URL, "note": "wait… then page", "channel": "#…ops"})
    assert saved.status_code in (200, 201), saved.text


@pytest.mark.parametrize("value", ["…", "…abcd", "pipedream.net/…abcd", "hooks.slack.com/…a1b2"])
def test_text_shaped_like_a_mask_is_refused_wherever_nothing_matches(value):
    stored = {"url": RECV_URL, "api_key": TOKEN}
    for partial in (True, False):
        with pytest.raises(MaskedSecretError) as refused:
            apply_config_edit(stored, {**mask_config(stored), "note": value}, partial=partial, channel_type="webhook")
        assert str(refused.value) == "Enter the full value for note: the saved value changed since it was shown"
    # The stored text at that same place is no mask.
    literal = {**stored, "note": value}
    assert apply_config_edit(literal, {**mask_config(literal), "note": value}, partial=False,
                             channel_type="webhook") == literal


# -- 5. An SMTP username is shown only when it is an email address -----------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_smtp_username_that_is_a_token_is_masked(client, api):
    """Postmark logs in with the server token as both username and password."""
    channel_id = await _channel(client, api, "email", {
        "smtp_host": "smtp.postmarkapp.com", "smtp_port": 587, "username": POSTMARK_TOKEN, "password": POSTMARK_TOKEN,
        "from_address": "a@example.com", "to": "ops@example.com",
    })

    shown = await client.get(f"{api}/{channel_id}")

    assert shown.json()["data"]["config_display"] == {
        "smtp_host": "smtp.postmarkapp.com", "smtp_port": 587, "username": "…1e2f", "password": "…",
        "from_address": "a@example.com", "to": "ops@example.com",
    }
    _no_secret(shown, ROUND3_SECRETS)


def test_a_username_is_in_clear_for_slack_or_as_an_email_address():
    assert mask_config({"username": "agenttel-bot"}, "slack") == {"username": "agenttel-bot"}
    assert mask_config({"username": "ops@example.com"}, "email") == {"username": "ops@example.com"}
    assert mask_config({"username": "apikey"}, "email") == {"username": "…"}
    assert mask_config({"username": "agenttel-bot"}) == {"username": "…-bot"}


# -- 6. A host that may be the capability shows only its registrable part ----

@pytest.mark.parametrize(("url", "shown"), [
    ("https://eo1a2b3c4d5e6f.m.pipedream.net/hook/k9Lc3d7abcd", "pipedream.net/…abcd"),
    ("https://r7x2kq9zv4m8n3p5w6t1y0abcd.lambda-url.us-east-1.on.aws/", "on.aws/…"),
    ("https://tenant7x2.webhook.office.com/webhookb2/abc/IncomingWebhook/q7Zr3XkLmNp4", "office.com/…mNp4"),
    ("https://alerts.ops.example.co.uk/in/q7Zr3XkLmNp4Vt8", "example.co.uk/…4Vt8"),
    ("https://hooks.slack.com/services/T0/B0/fakeGt2Aq6Zm9Wk3bYc2", "hooks.slack.com/…bYc2"),
    ("https://outlook.office.com/webhook/fakeGt2Aq6Zm9Wk3bYc2", "outlook.office.com/…bYc2"),
    ("https://events.pagerduty.com/v2/enqueue", "events.pagerduty.com/…"),
    ("http://10.0.3.7:8080/collect/q7Zr3XkLmNp4", "10.0.3.7/…mNp4"),
    ("http://localhost:9000/x", "localhost/…"),
])
def test_a_url_shows_only_the_part_of_its_host_many_senders_share(url, shown):
    assert mask_secret(url) == shown


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_capability_host_is_never_shown_whole(client, api):
    host = "eo8f3k2l9x7q1z4.m.pipedream.net"
    channel_id = await _channel(client, api, "webhook", {"url": f"https://{host}"})
    responses = [await client.get(f"{api}/{channel_id}"), await client.get(api)]
    responses.append(tested := await _test(client, channel_id, _answering(204), module="webhook"))
    assert tested.json()["data"]["message"] == "Delivered to pipedream.net"

    assert responses[0].json()["data"]["config_display"] == {"url": "pipedream.net/…"}
    for resp in responses:
        assert "eo8f3k2l9x7q1z4" not in resp.text


# -- The 422 body the API gives --------------------------------------------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_every_refused_config_has_the_same_422_body(client, api):
    channel_id = await _channel(client, api, "webhook", {"url": RECV_URL, "api_key": API_KEY})

    _refused(await client.patch(f"{api}/{channel_id}", json={"config": {"api_token": "…abcd"}}),
             "masked_secret", "api_token", "a saved secret stays under the name it was saved with")
    _refused(await client.patch(f"{api}/{channel_id}", json={"config": {"url": NEW_URL, "api_key": "…abcd"}}),
             "destination_changed", "api_key", "the destination changed")
    bad_headers = await client.patch(f"{api}/{channel_id}", json={"config": {"headers": [{"name": "Accept"}]}})
    assert bad_headers.status_code == 422
    assert bad_headers.json() == {
        "data": None, "detail": "headers[0] needs a value",
        "error": {"code": "invalid_headers", "message": "headers[0] needs a value", "field": "headers[0]"},
    }
    assert await _stored_config(api, channel_id) == {"url": RECV_URL, "api_key": API_KEY}


def test_an_email_channel_without_a_mail_server_sends_to_localhost():
    """The email dispatcher's default is localhost:587: removing smtp_host there is a new destination."""
    stored = {"smtp_host": "mail.example.com", "username": "ops@example.com", "password": TOKEN}
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {"smtp_host": None}, partial=True, channel_type="email")
    assert (refused.value.code, refused.value.field) == ("destination_changed", "password")
    # localhost and 587 given or left out are the same place; null is the default too.
    local = {"smtp_port": 587, "password": TOKEN}
    assert apply_config_edit(local, {"smtp_port": None, "smtp_host": "localhost"}, partial=True,
                             channel_type="email") == {"smtp_host": "localhost", "password": TOKEN}
    assert apply_config_edit({"smtp_host": None, "password": TOKEN}, mask_config({"smtp_host": None, "password": TOKEN}),
                             partial=True, channel_type="email") == {"password": TOKEN}


# ---------------------------------------------------------------------------
# No header picks where a webhook lands, a mask never holds
# whitespace, a key is shown only as a plain field name, a config has a size
# limit, a kept secret is shown as the mask sent back, email's default mail
# server counts, and each tenant sees only its own channels
# ---------------------------------------------------------------------------

HOST_REFUSED = "headers.Host: AgentTel sets Host from the URL"
ROUTING_REFUSED = "this header changes where the request goes; AgentTel sends to the URL"


def _invalid(resp: httpx.Response, code: str, field: str, message: str) -> None:
    assert resp.status_code == 422, resp.text
    assert resp.json() == {"data": None, "error": {"code": code, "message": message, "field": field}, "detail": message}


# -- 1. A header can't pick where the request lands ---------------------------

@pytest.mark.parametrize(("headers", "field", "message"), [
    ({"Host": "attacker.example.net"}, "headers.Host", HOST_REFUSED),
    ({"host": "attacker.example.net"}, "headers.host", "headers.host: AgentTel sets Host from the URL"),
    ({" HOST ": "attacker.example.net"}, "headers[0]", "headers[0]: AgentTel sets Host from the URL"),
    ([["Host", "attacker.example.net"]], "headers[0]", "headers[0]: AgentTel sets Host from the URL"),
    ([{"name": "host", "value": "a"}], "headers[0]", "headers[0]: AgentTel sets Host from the URL"),
    ({"X-Forwarded-Host": "a"}, "headers.X-Forwarded-Host", f"headers.X-Forwarded-Host: {ROUTING_REFUSED}"),
    ({"x-original-host": "a"}, "headers.x-original-host", f"headers.x-original-host: {ROUTING_REFUSED}"),
    ({"X-Forwarded-Server": "a"}, "headers.X-Forwarded-Server", f"headers.X-Forwarded-Server: {ROUTING_REFUSED}"),
    ({"X-Host": "a"}, "headers.X-Host", f"headers.X-Host: {ROUTING_REFUSED}"),
    ({"Forwarded": "host=a"}, "headers.Forwarded", f"headers.Forwarded: {ROUTING_REFUSED}"),
    ({"X-Original-URL": "/admin"}, "headers.X-Original-URL", f"headers.X-Original-URL: {ROUTING_REFUSED}"),
    ({"X-Rewrite-URL": "/admin"}, "headers.X-Rewrite-URL", f"headers.X-Rewrite-URL: {ROUTING_REFUSED}"),
    ({":authority": "a"}, "headers[0]", f"headers[0]: {ROUTING_REFUSED}"),
])
def test_a_header_that_picks_where_the_request_lands_is_refused(headers, field, message):
    with pytest.raises(InvalidHeadersError) as refused:
        normalize_headers(headers)
    assert (refused.value.field, str(refused.value)) == (field, message)
    # Headers saved before this rule are still read, to be shown masked; the webhook never sends them.
    assert sendable_headers(headers) == {}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_host_header_cant_be_saved_on_create_or_beside_a_kept_secret(client, api):
    """An attack: send the Authorization mask back and add Host, to reach another site on the same ingress."""
    created = await _create(client, api, {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY, "Host": "a.example"}})
    _invalid(created, "invalid_headers", "headers.Host", HOST_REFUSED)

    channel_id = await _channel(client, api, "webhook", SAVED_MAP)
    for headers, field, message in (
        ({"Authorization": "…a1b2", "Host": "attacker-app.shared-ingress.example"}, "headers.Host", HOST_REFUSED),
        ({"Authorization": "…a1b2", "X-Forwarded-Host": "attacker.example.net"}, "headers.X-Forwarded-Host",
         f"headers.X-Forwarded-Host: {ROUTING_REFUSED}"),
    ):
        edited = await _edit(client, api, channel_id, {"headers": headers})
        _invalid(edited, "invalid_headers", field, message)
        _no_secret(edited, ROUND3_SECRETS)
    assert await _stored_config(api, channel_id) == SAVED_MAP


async def test_a_host_header_saved_before_is_never_sent(client):
    """A legacy row holding Host: the Test goes to the URL's own host, with the stored token."""
    api = CHANNEL_APIS[0]
    stored = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY, "Host": "attacker.example.net",
                                           "X-Forwarded-Host": "attacker.example.net"}}
    channel_id = await _channel(client, api, "webhook", stored, as_is=True)

    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    http = _answering(204)
    tested = await _test(client, channel_id, http, module="webhook")

    assert shown["headers"] == {"Authorization": "…a1b2", "Host": "….net", "X-Forwarded-Host": "….net"}
    assert tested.json()["data"]["message"] == "Delivered to example.com"
    assert http.post.call_args.args[0] == RECV_URL
    sent_headers = http.post.call_args.kwargs["headers"]
    assert {name.lower() for name in sent_headers} == {"authorization", "content-type"}
    # Sending config_display back with Host still in it asks for Host to go.
    _invalid(await client.patch(f"{api}/{channel_id}", json={"config": shown}),
             "invalid_headers", "headers.Host", HOST_REFUSED)
    assert (await client.patch(f"{api}/{channel_id}", json={"config": {
        "headers": {"Authorization": "…a1b2"},
    }})).status_code == 200
    assert await _stored_config(api, channel_id) == SAVED_MAP


# -- 2. A mask never holds whitespace ----------------------------------------

PEM_KEY = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n"


@pytest.mark.parametrize(("value", "mask"), [
    pytest.param(PEM_KEY, "…----", id="a PEM key ending in a newline"),
    pytest.param("Bearer sk_live_fake_AAAAAAA1111 ", "…1111", id="a token pasted with a trailing space"),
    pytest.param("hunter2hunter2X   \t", "…er2X", id="a value ending in spaces"),
    pytest.param("correct horse battery a b", "…", id="whitespace in the last 4"),
    pytest.param("abcdefghijk\t\tx", "…", id="tabs in the last 4"),
    pytest.param("https://./x/abcdefghijkl", "…", id="a url whose host shows nothing"),
    pytest.param("https://a.ex ample.com/abcdefghijk", "…", id="a host with a space"),
    pytest.param("https://alerts.example.com/hooks/abcdefgh   ", "example.com/…efgh", id="a url ending in spaces"),
    pytest.param("https://alerts.example.com/hooks/abc defgh x", "example.com/…", id="a url with a space at the end"),
])
def test_a_mask_never_holds_whitespace(value, mask):
    assert mask_secret(value) == mask
    assert looks_like_mask(mask)
    assert not any(c.isspace() for c in mask)


@pytest.mark.parametrize("earlier", ["…---\n", "… a b", "…111 ", "/…ijkl", "ex ample.com/…hijk", " …abcd "])
def test_a_mask_an_earlier_build_showed_with_whitespace_is_still_a_mask(earlier):
    assert looks_like_mask(earlier)


@pytest.mark.parametrize("value", ["wait… then page", "#…ops", "…abcde", "a/b/…cd"])
def test_text_with_an_ellipsis_in_it_is_no_mask(value):
    assert not looks_like_mask(value)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_mask_with_trailing_whitespace_from_before_another_edit_is_refused(client, api):
    """A stale form: the token was pasted with a trailing space, then rotated."""
    channel_id = await _channel(client, api, "webhook", {
        "url": RECV_URL, "headers": {"Authorization": "Bearer sk_live_fake_AAAAAAA1111 "},
    })
    loaded = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    assert loaded["headers"] == {"Authorization": "…1111"}
    rotated = await client.patch(f"{api}/{channel_id}", json={"config": {
        **loaded, "headers": {"Authorization": "Bearer sk_live_fake_BBBBBBB2222 "},
    }})
    assert rotated.status_code == 200, rotated.text

    for stale_mask in ("…1111", "…111 "):  # as shown now, and as the earlier build showed it
        stale = await client.patch(f"{api}/{channel_id}", json={"config": {
            **loaded, "headers": {"Authorization": stale_mask, "X-Env": "prod"},
        }})
        _refused(stale, "masked_secret", "headers.Authorization", "the saved value changed since it was shown")
    assert (await _stored_config(api, channel_id))["headers"] == {"Authorization": "Bearer sk_live_fake_BBBBBBB2222"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_copied_mask_ending_in_whitespace_is_never_saved(client, api):
    """A passphrase, and a PEM key: the copied config_display is refused on create, on another edit and when stale."""
    email = await _channel(client, api, "email", {
        "smtp_host": "smtp.example.com", "username": "ops@example.com", "password": "correct horse battery a b",
    })
    shown = (await client.get(f"{api}/{email}")).json()["data"]["config_display"]
    assert shown["password"] == "…"
    for password in (shown["password"], "… a b"):  # as shown now, and as the earlier build showed it
        clone = await _create(client, api, {**shown, "password": password}, channel_type="email")
        _refused(clone, "masked_secret", "password", "a masked value can't be saved")

    signed = await _channel(client, api, "webhook", {"url": RECV_URL, "signing_key": PEM_KEY})
    pem_mask = (await client.get(f"{api}/{signed}")).json()["data"]["config_display"]["signing_key"]
    assert pem_mask == "…----"
    _refused(await _create(client, api, {"url": RECV_URL, "signing_key": pem_mask}),
             "masked_secret", "signing_key", "a masked value can't be saved")
    other = await _channel(client, api, "webhook", {"url": RECV_URL, "signing_key": "whsec_NEWKEYvalue0001"})
    _refused(await _edit(client, api, other, {"signing_key": pem_mask}),
             "masked_secret", "signing_key", "the saved value changed since it was shown")
    _refused(await _edit(client, api, other, {"signing_key": "…---\n"}),
             "masked_secret", "signing_key", "the saved value changed since it was shown")
    assert (await _stored_config(api, other))["signing_key"] == "whsec_NEWKEYvalue0001"
    assert (await _stored_config(api, signed))["signing_key"] == PEM_KEY


# -- 3. An object key is shown and saved only as a plain field name ----------

TOKEN_KEY = "fakeMp4Jx8Qs2Vh6Nk9LcY3a"  # shown "…cY3a"


@pytest.mark.parametrize("key", [
    "service_name", "checkout-api", "routingKey", "URL", "SMTP_HOST", "per_service_urls", "_private", "p99", "sev1",
    "X-API-Key", "X-AgentTel-Signature", "XmlHttpRequest", "Content-Type",
])
def test_a_plain_field_name_is_a_field_name(key):
    assert is_field_name(key)


@pytest.mark.parametrize("key", [
    URL_SECRET, TOKEN_KEY, "fakee5d4c3b2a1f0e9d8c7b6a5f48f90", "sk_live_fake_K7mP2xW9qL4bYc2", "AbCdEfGhIjKl",
    "api.gateway", "has space", "", "x" * 33, "…cY3a", "ops@example.com", "1st",
])
def test_a_url_key_or_token_is_no_field_name(key):
    assert not is_field_name(key)


def test_a_key_saved_before_the_rule_is_shown_masked_at_any_depth():
    masked = mask_config({
        "url": RECV_URL,
        "per_service_urls": {URL_SECRET: "#alerts"},
        TOKEN_KEY: "payments",
        "routing": [{"a1b2c3d4e5": 1, "f6g7h8i9j0": 2, "payments": 3}],
        "headers": {"X-AgentTel-Signature-Key": LIVE_KEY},  # header names are shown
    })

    assert masked == {
        "url": "example.com/…7wXk",
        "per_service_urls": {"hooks.slack.com/…bYc2": "…"},
        "…cY3a": "…",
        "routing": [{"…": "…", "… (2)": "…", "payments": "…"}],
        "headers": {"X-AgentTel-Signature-Key": "…a1b2"},
    }


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_url_or_token_as_a_key_is_refused(client, api):
    for config, field in (
        ({"url": RECV_URL, "per_service_urls": {URL_SECRET: "#alerts"}}, f"per_service_urls.{URL_SECRET}"),
        ({"url": RECV_URL, "routing": {TOKEN_KEY: "payments"}}, f"routing.{TOKEN_KEY}"),
        ({"url": RECV_URL, "targets": [{"api.gateway": "x"}]}, "targets[0].api.gateway"),
        ({"url": RECV_URL, TOKEN_KEY: "payments"}, TOKEN_KEY),
    ):
        refused = await _create(client, api, config)
        _invalid(refused, "invalid_config", field,
                 f"{field}: a field name must be a plain name (up to 32 letters, digits, _ or -), "
                 "not a URL, key or token")

    channel_id = await _channel(client, api, "webhook", {"url": RECV_URL, "routing": {"payments": "x"}})
    edited = await _edit(client, api, channel_id, {"routing": {TOKEN_KEY: "payments"}})
    assert (edited.status_code, edited.json()["error"]["code"]) == (422, "invalid_config")
    assert await _stored_config(api, channel_id) == {"url": RECV_URL, "routing": {"payments": "x"}}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_secret_saved_as_a_key_is_never_shown(client, api):
    """A legacy row with a Slack URL and a routing key as object keys."""
    stored = {"url": RECV_URL, "per_service_urls": {URL_SECRET: "#alerts"}, "routing": {TOKEN_KEY: "payments"}}
    channel_id = await _channel(client, api, "webhook", stored, as_is=True)
    secrets = (*ROUND3_SECRETS, TOKEN_KEY)

    listed, got = await client.get(api), await client.get(f"{api}/{channel_id}")
    shown = got.json()["data"]["config_display"]
    assert shown == {
        "url": "example.com/…7wXk", "per_service_urls": {"hooks.slack.com/…bYc2": "…"}, "routing": {"…cY3a": "…"},
    }
    # Sending a masked key back is refused: the key has to be typed (or the object left out).
    sent_back = await client.patch(f"{api}/{channel_id}", json={"config": shown})
    assert (sent_back.status_code, sent_back.json()["error"]["code"]) == (422, "invalid_config")
    # A new destination with the object left out names the kept secret by its mask.
    moved = await client.patch(f"{api}/{channel_id}", json={"config": {"url": NEW_URL}})
    assert moved.status_code == 422, moved.text
    for resp in (listed, got, sent_back, moved):
        _no_secret(resp, secrets)
    _refused(moved, "destination_changed", "per_service_urls.hooks.slack.com/…bYc2", "the destination changed")
    assert await _stored_config(api, channel_id) == stored
    kept = await client.patch(f"{api}/{channel_id}", json={"config": {"channel_name": "#ops"}})
    assert kept.status_code == 200, kept.text
    assert await _stored_config(api, channel_id) == {**stored, "channel_name": "#ops"}


# -- 4. A config has a size limit, and the destination check is linear --------

def _nested(levels: int) -> dict:
    """A config of ``levels`` objects, each inside the one before (the config itself is the first)."""
    config: dict = {"v": 1}
    for _ in range(levels - 1):
        config = {"n": config}
    return config


def test_a_config_has_a_size_limit():
    check_config_size({"a": [0] * 999})  # 1000 values: the list and its items
    check_config_size({"a": "x" * (64 * 1024 - 8)})  # exactly 64 KB as JSON: {"a":"…"}
    check_config_size(_nested(16))
    for config, message in (
        ({"a": [0] * 1000}, "config is too large: at most 1000 values and 64 KB"),
        ({"a": "x" * (64 * 1024 - 7)}, "config is too large: at most 1000 values and 64 KB"),
        (_nested(17), "config is nested too deeply: at most 16 levels"),
    ):
        with pytest.raises(ChannelConfigError) as refused:
            check_config_size(config)
        assert (refused.value.code, refused.value.field, str(refused.value)) == ("invalid_config", "config", message)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_config_over_the_limit_is_a_422_on_create_and_edit(client, api):
    too_large = "config is too large: at most 1000 values and 64 KB"
    for config, message in (
        ({"url": RECV_URL, "targets": ["x"] * 1000}, too_large),
        ({"url": RECV_URL, "note": "x" * (64 * 1024)}, too_large),
        ({"url": RECV_URL, **_nested(17)}, "config is nested too deeply: at most 16 levels"),
    ):
        _invalid(await _create(client, api, config), "invalid_config", "config", message)
    channel_id = await _channel(client, api, "webhook", SAVED_MAP)
    _invalid(await client.patch(f"{api}/{channel_id}", json={"config": {"url": RECV_URL, "targets": ["x"] * 1000}}),
             "invalid_config", "config", too_large)
    assert await _stored_config(api, channel_id) == SAVED_MAP


def _attack_keys(count: int) -> tuple[dict, dict]:
    """A timing attack: ``count`` typed keys, ``count`` kept secrets, and a new url."""
    stored = {
        **{f"c{i:07d}": "old" for i in range(count)},
        **{f"a{i:07d}": f"secretvalue{i:010d}" for i in range(count)},
        "url": "https://recv.example.com/hook",
    }
    sent = {
        **{f"c{i:07d}": "typed" for i in range(count)},
        **{f"a{i:07d}": mask_secret(f"secretvalue{i:010d}") for i in range(count)},
        "url": "https://other.example.com/hook",
    }
    return stored, sent


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_huge_edit_with_a_new_destination_is_refused_at_once(client, api):
    """40,000 typed keys and 40,000 kept secrets (1.8 MB) once held the event loop for 15 s. Half that is what fits in a request now."""
    stored, sent = _attack_keys(20_000)
    channel_id = await _channel(client, api, "webhook", stored, as_is=True)

    started = time.perf_counter()
    resp = await client.patch(f"{api}/{channel_id}", json={"config": sent})
    took = time.perf_counter() - started

    _invalid(resp, "invalid_config", "config", "config is too large: at most 1000 values and 64 KB")
    assert took < 3.0, f"took {took:.2f} s"  # the 15 s this guards against, with room for a slow runner
    # Showing that row (its 40,000 keys aren't plain field names, so each is masked and numbered) is linear too.
    started = time.perf_counter()
    shown = await client.get(f"{api}/{channel_id}")
    took = time.perf_counter() - started
    assert shown.status_code == 200
    assert len(shown.json()["data"]["config_display"]) == 40_001
    assert took < 5.0, f"took {took:.2f} s"


def test_the_destination_check_takes_linear_time(monkeypatch):
    """Without the size limit, 40,000 keys (20,000 kept secrets) are checked in well under a second."""
    monkeypatch.setattr(channel_secrets, "MAX_CONFIG_VALUES", 10**7)
    monkeypatch.setattr(channel_secrets, "MAX_CONFIG_BYTES", 10**9)
    names = ["".join(letters) for letters in itertools.product(string.ascii_lowercase, repeat=4)][:20_000]
    stored = {
        **{f"c_{name}": "old" for name in names},
        **{f"a_{name}": f"secretvalue{i:010d}" for i, name in enumerate(names)},
        "url": "https://recv.example.com/hook",
    }
    shown = mask_config(stored, "webhook")
    sent = {**{f"c_{name}": "typed" for name in names}, **{f"a_{name}": shown[f"a_{name}"] for name in names},
            "url": "https://other.example.com/hook"}

    for partial in (True, False):
        started = time.perf_counter()
        with pytest.raises(MaskedSecretError) as refused:
            apply_config_edit(stored, sent, partial=partial, channel_type="webhook")
        took = time.perf_counter() - started
        assert (refused.value.code, refused.value.field) == ("destination_changed", "a_aaaa")
        assert took < 3.0, f"took {took:.2f} s"  # quadratic takes far longer, and a slow runner has passed 1 s


# -- 5. A kept secret is shown after the edit exactly as the mask sent back ---

LEGACY_NUMERIC_ACCEPT = {"url": RECV_URL, "headers": {"Accept": 98765432101234, "X-Extra": ["a", "b"]}}


def test_a_kept_number_shown_as_text_after_the_edit_is_refused():
    assert mask_config(LEGACY_NUMERIC_ACCEPT)["headers"] == {"Accept": "…", "X-Extra": ["…", "…"]}
    for partial in (True, False):
        with pytest.raises(MaskedSecretError) as refused:
            apply_config_edit(LEGACY_NUMERIC_ACCEPT, {"url": "example.com/…7wXk", "headers": {"Accept": "…"}},
                              partial=partial, channel_type="webhook")
        assert str(refused.value) == "Enter the full value for headers.Accept: this edit would show the saved value"


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_legacy_number_header_is_never_shown_by_an_edit(client, api):
    channel_id = await _channel(client, api, "webhook", LEGACY_NUMERIC_ACCEPT, as_is=True)

    edited = await _edit(client, api, channel_id, {"headers": {"Accept": "…"}})

    _refused(edited, "masked_secret", "headers.Accept", "this edit would show the saved value")
    for resp in (edited, await client.get(f"{api}/{channel_id}"), await client.get(api)):
        assert "98765432101234" not in resp.text
    assert await _stored_config(api, channel_id) == LEGACY_NUMERIC_ACCEPT


# -- 6. Email's default mail server is localhost:587 -------------------------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_removing_the_mail_server_with_a_password_kept_is_a_new_destination(client, api, monkeypatch):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost")
    stored = {"smtp_host": "smtp.example.com", "smtp_port": 587, "username": "ops@example.com",
              "password": "hunter2hunter2X"}
    channel_id = await _channel(client, api, "email", stored)

    removed = await _edit(client, api, channel_id, {"smtp_host": None})
    _refused(removed, "destination_changed", "password", "the destination changed")
    assert await _stored_config(api, channel_id) == stored
    # 587 is the default port: removing it sends to the same place.
    assert (await _edit(client, api, channel_id, {"smtp_port": None})).status_code == 200
    assert await _stored_config(api, channel_id) == {k: v for k, v in stored.items() if k != "smtp_port"}

    local = await _channel(client, api, "email", {**stored, "smtp_host": "localhost"})
    assert (await _edit(client, api, local, {"smtp_host": None})).status_code == 200
    assert (await _stored_config(api, local))["password"] == "hunter2hunter2X"


@pytest.mark.parametrize("server", [{}, {"smtp_host": None, "smtp_port": None}, {"smtp_host": "", "smtp_port": 0}])
def test_the_email_dispatcher_sends_to_localhost_587_without_a_mail_server(server, monkeypatch, install_tenant):
    monkeypatch.setattr(settings, "notify_allowed_private_destinations", "localhost")
    channel = NotificationChannel(id="c1", channel_type="email", config={"use_tls": False, **server})
    smtp = MagicMock()

    with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP", smtp):
        assert EmailDispatcher()._send_sync(channel, "ops@example.com", "S", "B")

    assert smtp.call_args.args[:2] == ("localhost", 587)


# -- 7. Each tenant sees and changes only its own channels -------------------

@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_another_tenant_cant_list_get_edit_delete_or_test_a_channel(client, api):
    mine = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#mine"})
    other = {"X-Test-Tenant": f"test_{uuid.uuid4().hex[:8]}"}
    theirs = (await client.post(api, json={
        "name": "theirs", "channel_type": "slack", "enabled": True,
        "config": {"webhook_url": OTHER_SLACK_URL, "channel_name": "#theirs"},
    }, headers=other)).json()["data"]["id"]

    listed_by_them = await client.get(api, headers=other)
    assert [ch["id"] for ch in listed_by_them.json()["data"]] == [theirs]
    assert "tenant_id" not in listed_by_them.json()["data"][0]
    listed_by_me = {ch["id"] for ch in (await client.get(api)).json()["data"]}
    assert mine in listed_by_me and theirs not in listed_by_me

    for resp in (
        await client.get(f"{api}/{mine}", headers=other),
        await client.patch(f"{api}/{mine}", json={"enabled": False, "config": {"channel_name": "#x"}}, headers=other),
        await client.post(f"{api}/{mine}/test", headers=other),
        await client.delete(f"{api}/{mine}", headers=other),
        await client.get(f"{api}/{theirs}"),
    ):
        assert resp.status_code == 404, resp.text
        _no_secret(resp, (*SECRETS, OTHER_SLACK_URL))

    still = await client.get(f"{api}/{mine}")
    assert still.status_code == 200
    assert still.json()["data"]["enabled"] is True
    assert await _stored_config(api, mine) == {"webhook_url": SLACK_URL, "channel_name": "#mine"}
    assert (await client.delete(f"{api}/{theirs}", headers=other)).status_code == 200


# ---------------------------------------------------------------------------
# TLS turned off, hosts that aren't hosts, masks with something
# before them, the last Test, and a Slack channel's url
# ---------------------------------------------------------------------------

SMTP_PASSWORD = "fakeUe7Ib3Oa8Yf1RtLmQ"  # shown "…tLmQ"
EMAIL = {
    "smtp_host": "mail.example.com", "smtp_port": 587, "username": "alerts@corp.example",
    "password": SMTP_PASSWORD, "recipients": ["oncall@corp.example"],
}
TYPED_AGAIN = "typed-again-Xy7Lm2Qw"


# -- 1. Turning email's TLS off is a new destination for a kept password ------

@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize(("stored_tls", "sent_tls"), [
    pytest.param({"use_tls": True}, False, id="true to false"),
    pytest.param({"use_tls": True}, "", id="true to empty text"),
    pytest.param({"use_tls": "true"}, "", id="the text true to empty text"),
    pytest.param({"use_tls": "true"}, 0, id="text to 0"),
    pytest.param({}, False, id="the default to false"),
])
def test_turning_tls_off_with_a_kept_password_is_a_new_destination(partial, stored_tls, sent_tls):
    """A downgrade: the SMTP login would go in clear to the same server."""
    stored = {**EMAIL, **stored_tls}
    edits = [{**mask_config(stored, "email"), "use_tls": sent_tls}]  # the password sent back masked
    if partial:
        edits.append({"use_tls": sent_tls})  # or left out
    for edit in edits:
        with pytest.raises(MaskedSecretError) as refused:
            apply_config_edit(stored, edit, partial=partial, channel_type="email")
        assert (refused.value.code, refused.value.field) == ("destination_changed", "password")
        assert str(refused.value) == "Enter the full value for password: the destination changed"


def test_use_tls_null_is_off_when_saved_and_on_when_removed():
    stored = {**EMAIL, "use_tls": True}
    with pytest.raises(MaskedSecretError) as refused:  # the whole form, saving null: TLS off
        apply_config_edit(stored, {**mask_config(stored, "email"), "use_tls": None}, partial=False,
                          channel_type="email")
    assert refused.value.code == "destination_changed"
    # A merge patch's null removes the key: the dispatcher's default, TLS on.
    assert apply_config_edit(stored, {"use_tls": None}, partial=True, channel_type="email") == EMAIL


@pytest.mark.parametrize("partial", [True, False])
def test_tls_turned_on_or_off_with_the_password_typed_again_is_saved(partial):
    stored_off = {**EMAIL, "use_tls": False}
    on = apply_config_edit(stored_off, {**mask_config(stored_off, "email"), "use_tls": True}, partial=partial,
                           channel_type="email")
    assert on == {**EMAIL, "use_tls": True}

    stored_on = {**EMAIL, "use_tls": True}
    off = apply_config_edit(stored_on, {
        **mask_config(stored_on, "email"), "use_tls": False, "password": TYPED_AGAIN,
    }, partial=partial, channel_type="email")
    assert off == {**EMAIL, "use_tls": False, "password": TYPED_AGAIN}
    # Still on, in another form, is no change.
    assert apply_config_edit(stored_on, {**mask_config(stored_on, "email"), "use_tls": "true"}, partial=partial,
                             channel_type="email") == {**EMAIL, "use_tls": "true"}


@pytest.mark.parametrize("use_tls", [True, False, None, "", "true", 0, 1, ...])
def test_the_edit_check_reads_use_tls_as_the_email_dispatcher_does(use_tls):
    config = {"smtp_host": "mail.example.com"} if use_tls is ... else {"smtp_host": "mail.example.com", "use_tls": use_tls}
    smtp = MagicMock()

    with patch("agenttel_server.platform.dispatchers.email.PinnedSMTP", smtp):
        EmailDispatcher()._send_sync(NotificationChannel(id="c1", channel_type="email", config=config), "a@b.c", "S", "B")

    assert uses_tls(config) is (use_tls is ... or bool(use_tls))
    assert smtp.return_value.__enter__.return_value.starttls.called is uses_tls(config)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_turning_tls_off_needs_the_password_typed_again(client, api):
    stored = {**EMAIL, "use_tls": True}
    channel_id = await _channel(client, api, "email", stored)

    for off in (False, ""):
        refused = await _edit(client, api, channel_id, {"use_tls": off})
        _refused(refused, "destination_changed", "password", "the destination changed")
        _no_secret(refused, [SMTP_PASSWORD])
    assert await _stored_config(api, channel_id) == stored

    typed = await _edit(client, api, channel_id, {"use_tls": False, "password": TYPED_AGAIN})
    assert typed.status_code == 200, typed.text
    assert await _stored_config(api, channel_id) == {**stored, "use_tls": False, "password": TYPED_AGAIN}
    on = await _edit(client, api, channel_id, {"use_tls": True})
    assert on.status_code == 200, on.text
    assert await _stored_config(api, channel_id) == {**stored, "password": TYPED_AGAIN}


# -- 2. Only a DNS name or a plain IP address is shown as a host --------------

HOST_SECRET = "fakeb8a7c6d53f2e"


@pytest.mark.parametrize("url", [
    pytest.param(f"https://hooks.example.com;token={HOST_SECRET}/hook", id="a semicolon"),
    pytest.param(f"https://alerts.example.com!{HOST_SECRET}/x", id="an exclamation mark"),
    pytest.param(f"https://alerts.example.com,{HOST_SECRET}/x", id="a comma"),
    pytest.param(f"https://api.example.com\\{HOST_SECRET}", id="a backslash"),
    pytest.param(f"http://[fe80::1%25{HOST_SECRET}]/hook", id="an ipv6 scope id"),
    pytest.param(f"https://-{HOST_SECRET}.example.com/hook", id="a label starting with -"),
    pytest.param(f"https://{HOST_SECRET}-.example.com/hook", id="a label ending with -"),
    pytest.param(f"https://a_{HOST_SECRET}.example.com/hook", id="an underscore"),
    pytest.param(f"https://{'a' * 64}.example.com/hook", id="a label over 63 characters"),
    pytest.param(f"https://a..{HOST_SECRET}.example.com/hook", id="an empty label"),
    pytest.param("https://bücher.example/hook/abcdefghijkl", id="unicode (punycode is shown)"),
])
def test_a_host_that_isnt_a_dns_name_or_a_plain_ip_address_shows_nothing(url):
    assert shown_host(url) is None
    assert mask_secret(url) == "…"


@pytest.mark.parametrize("url", [
    pytest.param("https://api.example.com.zqkvxmwplrtybnhd/in", id="a letters-only secret as the last label"),
    pytest.param("http://a.qxzllxhkbsuvvsw/hook", id="two labels, the last a secret"),
    pytest.param("https://hooks.example.notarealtld/hook", id="a letters-only label that isn't a known TLD"),
])
def test_a_last_label_that_isnt_a_known_tld_shows_nothing(url):
    """Deny by default: a letters-only last label may be the secret itself."""
    assert shown_host(url) is None
    assert mask_secret(url) == "…"


@pytest.mark.parametrize(("url", "shown"), [
    ("https://xn--bcher-kva.example/hook/abcdefghijkl", "xn--bcher-kva.example/…ijkl"),
    ("https://a-b.c-d.example.co.uk/hooks/abcdefghijkl", "example.co.uk/…ijkl"),
    ("https://alerts.example.com./hooks/abcdefghijkl", "example.com/…ijkl"),
    ("http://10.0.0.5:8080/hooks/abcdefghijkl", "10.0.0.5/…ijkl"),
    ("http://[2001:db8::1]/hooks/abcdefghijkl", "2001:db8::1/…ijkl"),
    ("http://localhost:9000/hooks/abcdefghijkl", "localhost/…ijkl"),
])
def test_a_dns_name_or_a_plain_ip_address_is_shown(url, shown):
    assert mask_secret(url) == shown


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_secret_in_a_host_that_isnt_a_host_is_never_shown(client, api):
    channel_id = await _channel(client, api, "webhook", {
        "url": f"https://hooks.example.com;token={HOST_SECRET}/hook",
        "headers": {"Authorization": f"https://api.example.com\\{HOST_SECRET[::-1]}"},
    })

    got = await client.get(f"{api}/{channel_id}")
    listed = await client.get(api)

    assert got.json()["data"]["config_display"] == {"url": "…", "headers": {"Authorization": "…"}}
    for resp in (got, listed):
        _no_secret(resp, [HOST_SECRET, HOST_SECRET[::-1]])


async def test_the_test_names_no_host_that_isnt_a_host(client):
    api = CHANNEL_APIS[0]
    webhook = await _channel(client, api, "webhook", {"url": f"https://hooks.example.com;token={HOST_SECRET}/hook"})
    slack = await _channel(client, api, "slack", {"webhook_url": f"https://hooks.slack.com!{HOST_SECRET}/x"})
    unreachable = _answering(204)
    unreachable.post.side_effect = httpx.ConnectError("connection refused")

    answers = [
        (await _test(client, webhook, unreachable, module="webhook"), "Couldn't reach the webhook"),
        (await _test(client, webhook, _answering(204), module="webhook"), "Delivered to the webhook"),
        (await _test(client, slack, _answering(200)), "Delivered to Slack"),
    ]

    for resp, message in answers:
        assert resp.json()["data"]["message"] == message
        _no_secret(resp, [HOST_SECRET])


# -- 3. A mask with something before it is a mask -----------------------------

PREFIXED_MASKS = ["https://hooks.slack.com/…a1b2", "Bearer …a1b2", "token=…a1b2", "https://example.com/…", "Basic …"]


@pytest.mark.parametrize("value", PREFIXED_MASKS)
def test_text_ending_in_a_mask_is_a_mask_where_the_value_is_masked(value):
    assert holds_mask(value) and holds_mask(f"  {value}\n")
    assert not looks_like_mask(value)  # not shaped like one: refused only where config_display masks
    with pytest.raises(MaskedSecretError) as refused:
        new_config({"url": RECV_URL, "auth_token": value}, "webhook")
    assert (refused.value.field, str(refused.value)) == (
        "auth_token", "Enter the full value for auth_token: a masked value can't be saved",
    )


@pytest.mark.parametrize("value", ["wait… then page", "…abcde", "Alerts", "#ops"])
def test_text_with_an_ellipsis_earlier_in_it_is_no_mask(value):
    assert not holds_mask(value)
    assert new_config({"url": RECV_URL, "note": value}, "webhook") == {"url": RECV_URL, "note": value}


def test_a_name_ending_in_an_ellipsis_is_saved_where_it_is_shown_in_clear():
    config = {"webhook_url": SLACK_URL, "channel_name": "#alerts…", "username": "Bot …ab", "name": "Bearer …a1b2"}
    assert new_config(config, "slack") == config


@pytest.mark.parametrize("partial", [True, False])
def test_a_mask_with_a_word_before_it_never_replaces_the_secret(partial):
    """The shown mask with "Bearer " put back in front."""
    stored = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}}

    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {"url": RECV_URL, "headers": {"Authorization": "Bearer …a1b2"}},
                          partial=partial, channel_type="webhook")

    assert (refused.value.code, str(refused.value)) == (
        "masked_secret", "Enter the full value for headers.Authorization: the saved value changed since it was shown",
    )


def test_text_ending_in_a_mask_saved_before_is_kept_only_where_it_is():
    stored = {"url": RECV_URL, "auth_token": "Bearer …a1b2"}
    for partial in (True, False):
        assert apply_config_edit(stored, {"url": RECV_URL, "auth_token": "Bearer …a1b2"}, partial=partial,
                                 channel_type="webhook") == stored
    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {"secret": "Bearer …a1b2"}, partial=True, channel_type="webhook")
    assert refused.value.field == "secret"


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_mask_with_its_scheme_put_back_is_refused(client, api):
    """The person adds the "missing" https:// to the shown webhook."""
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})

    edited = await _edit(client, api, channel_id, {"webhook_url": "https://hooks.slack.com/…a1b2"})

    _refused(edited, "masked_secret", "webhook_url", "the saved value changed since it was shown")
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#a"}
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    assert shown["webhook_url"] == "hooks.slack.com/…a1b2"


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize(("channel_type", "config", "field"), [
    pytest.param("webhook", {"url": "https://example.com/in", "headers": {"Authorization": "Bearer …a1b2"}},
                 "headers.Authorization", id="a header mask with a word before it"),
    pytest.param("slack", {"webhook_url": "https://hooks.slack.com/…a1b2", "channel_name": "#a"}, "webhook_url",
                 id="a slack mask with its scheme"),
    pytest.param("webhook", {"url": "https://example.com/…a1b2"}, "url", id="a url mask with its scheme"),
    pytest.param("email", {"smtp_host": "mail.example.com", "username": "ops@example.com", "password": "pw=…tLmQ"},
                 "password", id="a password mask with a word before it"),
])
async def test_a_new_channel_with_a_prefixed_mask_is_refused(client, api, channel_type, config, field):
    refused = await _create(client, api, config, channel_type=channel_type)

    _refused(refused, "masked_secret", field, "a masked value can't be saved")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_edit_with_a_prefixed_mask_anywhere_masked_is_refused(client, api):
    channel_id = await _channel(client, api, "webhook", {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}})

    for edit, field in (
        ({"headers": {"Authorization": "Bearer …a1b2"}}, "headers.Authorization"),
        ({"headers": {"Authorization": "…a1b2", "X-Api-Key": "key …a1b2"}}, "headers.X-Api-Key"),
        ({"signing_secret": "whsec_…a1b2"}, "signing_secret"),
    ):
        _refused(await _edit(client, api, channel_id, edit), "masked_secret", field,
                 "the saved value changed since it was shown")
    assert await _stored_config(api, channel_id) == {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}}
    named = await _edit(client, api, channel_id, {"name": "Pager…"})  # shown in clear: a name
    assert named.status_code == 200, named.text


# -- 5. The channel keeps how its last Test went -------------------------------

async def _last_tests(client, channel_id: str) -> list[tuple]:
    """``(last_test_status, last_test_at)`` as the list, get and update responses serve them."""
    api = CHANNEL_APIS[0]
    listed = next(ch for ch in (await client.get(api)).json()["data"] if ch["id"] == channel_id)
    got = (await client.get(f"{api}/{channel_id}")).json()["data"]
    updated = (await client.patch(f"{api}/{channel_id}", json={"enabled": True})).json()["data"]
    return [(ch["last_test_status"], ch["last_test_at"]) for ch in (listed, got, updated)]


def _utc(at: str) -> datetime:
    when = datetime.fromisoformat(at)
    assert when.utcoffset() == timedelta(0), at
    return when


async def test_every_channel_response_serves_the_last_test(client):
    created = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]
    channel_id = created["id"]
    assert (created["last_test_status"], created["last_test_at"]) == (None, None)
    assert await _last_tests(client, channel_id) == [(None, None)] * 3

    before = datetime.now(timezone.utc)
    await _test(client, channel_id, _answering(200, "ok"))
    delivered = await _last_tests(client, channel_id)
    assert len(set(delivered)) == 1 and delivered[0][0] == "delivered"
    delivered_at = _utc(delivered[0][1])
    assert before <= delivered_at <= datetime.now(timezone.utc)

    await _test(client, channel_id, _answering(404, "no_service"))
    failed = await _last_tests(client, channel_id)
    assert len(set(failed)) == 1 and failed[0][0] == "failed"
    assert _utc(failed[0][1]) >= delivered_at

    await _test(client, channel_id, _answering(200, "ok"))
    assert (await storage.get_channel(channel_id)).last_test_status == "delivered"
    with patch.object(notification_service, "test_channel", AsyncMock(side_effect=RuntimeError("boom"))):
        errored = await client.post(f"/api/notifications/channels/{channel_id}/test")
    assert errored.json()["data"]["message"] == "The test message wasn't sent: AgentTel hit an error"
    assert (await storage.get_channel(channel_id)).last_test_status == "failed"


async def test_an_edit_saved_while_a_test_runs_keeps_the_test(client):
    channel_id = (await client.post("/api/notifications/channels", json=_slack_body())).json()["data"]["id"]
    read_before_the_test = await storage.get_channel(channel_id)

    await _test(client, channel_id, _answering(200, "ok"))
    await storage.save_channel(read_before_the_test.model_copy(update={"enabled": False}))

    saved = await storage.get_channel(channel_id)
    assert saved.enabled is False
    assert saved.last_test_status == "delivered" and saved.last_test_at is not None


async def test_only_the_tenant_s_own_test_is_kept(client):
    api = CHANNEL_APIS[0]
    mine = (await client.post(api, json=_slack_body())).json()["data"]["id"]
    other_tenant = f"test_{uuid.uuid4().hex[:8]}"
    other = {"X-Test-Tenant": other_tenant}
    theirs = (await client.post(api, json=_slack_body(channel_name="#theirs"), headers=other)).json()["data"]["id"]

    assert (await client.post(f"{api}/{mine}/test", headers=other)).status_code == 404
    with patch("agenttel_server.platform.dispatchers.slack.httpx.AsyncClient", return_value=_answering(200)):
        assert (await client.post(f"{api}/{theirs}/test", headers=other)).status_code == 200
    me = get_tenant_id()
    set_tenant_id(other_tenant)
    try:
        assert await storage.record_channel_test(mine, "delivered", datetime.now(timezone.utc).isoformat()) is False
    finally:
        set_tenant_id(me)

    assert (await client.get(f"{api}/{mine}")).json()["data"]["last_test_status"] is None
    assert (await client.get(f"{api}/{theirs}", headers=other)).json()["data"]["last_test_status"] == "delivered"
    assert (await client.delete(f"{api}/{theirs}", headers=other)).status_code == 200


# -- 6. A Slack channel's url is its webhook_url ------------------------------

SLACK_BOTH = "url: a Slack channel sends only to webhook_url; give the webhook URL once, as webhook_url"


def test_a_slack_url_is_saved_and_read_as_webhook_url():
    assert normalize_config({"url": SLACK_URL, "channel_name": "#a"}, "slack") == {
        "webhook_url": SLACK_URL, "channel_name": "#a",
    }
    assert normalize_config({"webhook_url": None, "url": SLACK_URL}, "slack") == {"webhook_url": SLACK_URL}
    assert normalize_config({"webhook_url": "", "url": SLACK_URL}, "slack") == {"webhook_url": SLACK_URL}
    assert normalize_config({"webhook_url": SLACK_URL, "url": None}, "slack") == {"webhook_url": SLACK_URL}
    assert normalize_config({"url": WEBHOOK_URL}, "webhook") == {"url": WEBHOOK_URL}  # only Slack
    assert normalize_config({"url": WEBHOOK_URL}) == {"url": WEBHOOK_URL}
    assert readable_config({"url": SLACK_URL, "channel_name": "#a"}, "slack") == {
        "webhook_url": SLACK_URL, "channel_name": "#a",
    }
    assert mask_config({"url": SLACK_URL, "channel_name": "#a"}, "slack") == {
        "webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#a",
    }
    # In a merge patch, url: null removes the webhook, as webhook_url: null does.
    assert apply_config_edit({"url": SLACK_URL, "channel_name": "#a"}, {"url": None}, partial=True,
                             channel_type="slack") == {"channel_name": "#a"}


def test_a_slack_config_with_both_urls_is_refused_on_write():
    both = {"webhook_url": SLACK_URL, "url": OTHER_SLACK_URL}
    for write in (
        lambda: normalize_config(both, "slack"),
        lambda: new_config(both, "slack"),
        lambda: apply_config_edit({"webhook_url": SLACK_URL}, both, partial=True, channel_type="slack"),
        lambda: apply_config_edit({"webhook_url": SLACK_URL}, both, partial=False, channel_type="slack"),
    ):
        with pytest.raises(ChannelConfigError) as refused:
            write()
        assert (refused.value.code, refused.value.field, str(refused.value)) == ("invalid_config", "url", SLACK_BOTH)


def test_a_slack_row_saved_with_both_reads_webhook_url_and_logs_it_once(monkeypatch, caplog):
    monkeypatch.setattr(channel_secrets, "_warned", set())
    stored = {"webhook_url": SLACK_URL, "url": OTHER_SLACK_URL, "channel_name": "#a"}

    with caplog.at_level(logging.WARNING, logger=channel_secrets.__name__):
        for _ in range(3):
            assert readable_config(stored, "slack") == {"webhook_url": SLACK_URL, "channel_name": "#a"}
        assert mask_config(stored, "slack") == {"webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#a"}

    logged = [record.getMessage() for record in caplog.records if record.name == channel_secrets.__name__]
    assert len(logged) == 1 and "webhook_url" in logged[0]
    _no_secret(logged[0], [SLACK_URL, OTHER_SLACK_URL])
    # Saving it again drops url.
    assert apply_config_edit(stored, {"channel_name": "#b"}, partial=True, channel_type="slack") == {
        "webhook_url": SLACK_URL, "channel_name": "#b",
    }


@pytest.mark.parametrize(("config", "sent_to"), [
    ({"url": SLACK_URL}, SLACK_URL),
    ({"webhook_url": SLACK_URL, "url": OTHER_SLACK_URL}, SLACK_URL),
    ({"webhook_url": None, "url": SLACK_URL}, SLACK_URL),
])
async def test_the_slack_dispatcher_reads_only_webhook_url(config, sent_to):
    http = _answering(200, "ok")

    with patch("agenttel_server.platform.dispatchers.slack.httpx.AsyncClient", return_value=http):
        outcome = await SlackDispatcher().deliver(
            NotificationChannel(id="c1", channel_type="slack", config=config), "#a", "S", "B",
        )

    assert outcome.delivered
    assert http.post.call_args.args[0] == sent_to


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_channel_created_with_url_is_saved_with_webhook_url(client, api):
    """What core Settings sends for Slack: {"url": ...}."""
    created = await _create(client, api, {"url": SLACK_URL}, channel_type="slack")

    assert created.status_code in (200, 201), created.text
    assert created.json()["data"]["config_display"] == {"webhook_url": "hooks.slack.com/…a1b2"}
    assert await _stored_config(api, created.json()["data"]["id"]) == {"webhook_url": SLACK_URL}
    _invalid(await _create(client, api, {"url": SLACK_URL, "webhook_url": OTHER_SLACK_URL}, channel_type="slack"),
             "invalid_config", "url", SLACK_BOTH)
    hook = await _create(client, api, {"url": WEBHOOK_URL}, channel_type="webhook")
    assert await _stored_config(api, hook.json()["data"]["id"]) == {"url": WEBHOOK_URL}  # a webhook's url stays


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_edit_with_both_urls_is_refused(client, api):
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})

    both = await client.patch(f"{api}/{channel_id}", json={"config": {
        "webhook_url": "hooks.slack.com/…a1b2", "url": OTHER_SLACK_URL, "channel_name": "#a",
    }})

    _invalid(both, "invalid_config", "url", SLACK_BOTH)
    _no_secret(both, [SLACK_URL, OTHER_SLACK_URL])
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#a"}


async def test_a_slack_url_sent_alone_in_a_merge_patch_is_the_webhook_url(client):
    api = CHANNEL_APIS[0]
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})

    moved = await client.patch(f"{api}/{channel_id}", json={"config": {"url": OTHER_SLACK_URL}})

    assert moved.status_code == 200, moved.text
    assert await _stored_config(api, channel_id) == {"webhook_url": OTHER_SLACK_URL, "channel_name": "#a"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_channel_saved_with_url_shows_and_edits_as_webhook_url(client, api):
    channel_id = await _channel(client, api, "slack", {"url": SLACK_URL, "channel_name": "#a"}, as_is=True)

    got = await client.get(f"{api}/{channel_id}")
    assert got.json()["data"]["config_display"] == {"webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#a"}
    _no_secret(await client.get(api))

    edited = await _edit(client, api, channel_id, {"channel_name": "#b"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["data"]["config_display"] == {"webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#b"}
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#b"}

    # Its destination is still webhook_url: a new one needs the other secrets typed again.
    secret = await _channel(client, api, "slack", {"url": SLACK_URL, "auth_token": TOKEN}, as_is=True)
    _refused(await _edit(client, api, secret, {"webhook_url": NEW_URL}), "destination_changed", "auth_token",
             "the destination changed")
    assert await _stored_config(api, secret) == {"url": SLACK_URL, "auth_token": TOKEN}


async def test_an_old_client_sending_the_mask_back_as_url_keeps_the_webhook(client):
    api = CHANNEL_APIS[0]
    channel_id = await _channel(client, api, "slack", {"url": SLACK_URL, "channel_name": "#a"}, as_is=True)

    kept = await client.patch(f"{api}/{channel_id}", json={"config": {"url": "hooks.slack.com/…a1b2"}})

    assert kept.status_code == 200, kept.text
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#a"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_slack_channel_saved_with_both_shows_and_keeps_only_webhook_url(client, api):
    channel_id = await _channel(client, api, "slack", {
        "webhook_url": SLACK_URL, "url": OTHER_SLACK_URL, "channel_name": "#a",
    }, as_is=True)

    got = await client.get(f"{api}/{channel_id}")
    assert got.json()["data"]["config_display"] == {"webhook_url": "hooks.slack.com/…a1b2", "channel_name": "#a"}
    _no_secret(got, [SLACK_URL, OTHER_SLACK_URL])

    edited = await _edit(client, api, channel_id, {"channel_name": "#b"})
    assert edited.status_code == 200, edited.text
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#b"}


async def test_a_slack_channel_saved_with_url_delivers(client):
    """Slack channels created from Settings before this fix never delivered: the dispatcher read only webhook_url."""
    api = CHANNEL_APIS[0]
    channel_id = await _channel(client, api, "slack", {"url": SLACK_URL, "channel_name": "#a"}, as_is=True)
    tested = _answering(200, "ok")

    resp = await _test(client, channel_id, tested)

    assert resp.json()["data"]["message"] == "Delivered to #a"
    assert tested.post.call_args.args[0] == SLACK_URL
    _no_secret(resp)

    sent = _answering(200, "ok")
    with patch("agenttel_server.platform.dispatchers.slack.httpx.AsyncClient", return_value=sent):
        record = await notification_service.send("slack", "#a", "Budget burning", "checkout-api")
    assert record.status == "sent"
    assert sent.post.call_args.args[0] == SLACK_URL


# -- 7. A mask with anything after it is a mask; a host that could be the secret shows nothing --

ZWSP, BOM = "​", "﻿"  # Unicode format characters (Cf): invisible, and str.strip() keeps them
SLACK_MASK = "hooks.slack.com/…a1b2"  # how config_display shows SLACK_URL
# The shown Slack mask with something added, as a person or a form might send it back.
SLACK_MASK_ADDED_TO = [
    pytest.param("https://hooks.slack.com/…a1b2/", id="the scheme and a slash"),
    pytest.param("https://hooks.slack.com/…a1b2?x=1", id="a query"),
    pytest.param("hooks.slack.com/…a1b2#", id="a hash"),
    pytest.param("https://hooks.slack.com/…a1b2.", id="a full stop"),
    pytest.param("<https://hooks.slack.com/…a1b2>", id="angle brackets"),
    pytest.param(f"hooks.slack.com/…a1b2{ZWSP}", id="a zero-width space"),
    pytest.param(f"https://hooks.slack.com/…a1b2{BOM}", id="a byte-order mark"),
    pytest.param(f"{ZWSP}hooks.slack.com/…a1b2{ZWSP}{BOM}", id="format characters around it"),
]
# The shown header mask ("…a1b2") with something around it.
HEADER_MASK_ADDED_TO = [
    pytest.param("Bearer …a1b2,", id="a comma"),
    pytest.param("Bearer …a1b2 extra", id="a word after it"),
    pytest.param('Token token="…a1b2"', id="quotes"),
    pytest.param("Basic …a1b2==", id="padding"),
    pytest.param(f"…a1b2{ZWSP}", id="a zero-width space"),
    pytest.param("…1b2#", id="a shorter tail and a hash"),
    pytest.param("whsec_…a1b2", id="a key prefix"),
    pytest.param("key;…a1b2", id="a semicolon"),
    pytest.param("…a1b2ㅤ", id="a Hangul filler after it"),
    pytest.param("…a1b2️", id="a variation selector after it"),
    pytest.param("Bearer ͏…a1b2", id="a combining grapheme joiner before it"),
    pytest.param("hooks.slack.com/ㅤ…a1b2", id="a Hangul filler before it"),
]
# Text with "…" straight after a letter or digit, or before 5 or more: a value, even where it is masked.
ELLIPSIS_VALUES = [
    "Pages on-call…", "Alerts…", "wait… then page", "Escalate to SRE, then wait…", "see runbook…v2", "…abcde",
]


@pytest.mark.parametrize("value", [*SLACK_MASK_ADDED_TO, *HEADER_MASK_ADDED_TO,
                                   "…1b2", f"…1b2{ZWSP}", "(…a1b2)", "[…a1b2]", "{…a1b2}", "xoxb-…a1b2"])
def test_a_mask_with_anything_after_it_is_a_mask_where_the_value_is_masked(value):
    assert holds_mask(value)
    with pytest.raises(MaskedSecretError) as refused:
        new_config({"url": RECV_URL, "auth_token": value}, "webhook")
    assert (refused.value.field, str(refused.value)) == (
        "auth_token", "Enter the full value for auth_token: a masked value can't be saved",
    )


@pytest.mark.parametrize("value", ELLIPSIS_VALUES)
def test_an_ellipsis_after_a_word_is_a_value_where_the_value_is_masked(value):
    assert not holds_mask(value)
    assert new_config({"url": RECV_URL, "description": value}, "webhook") == {"url": RECV_URL, "description": value}
    stored = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}, "description": "Pages the team"}
    for partial in (True, False):
        sent = {"description": value} if partial else {**mask_config(stored, "webhook"), "description": value}
        assert apply_config_edit(stored, sent, partial=partial, channel_type="webhook") == {**stored,
                                                                                            "description": value}


@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("value", SLACK_MASK_ADDED_TO)
def test_a_slack_mask_with_anything_added_never_replaces_the_webhook(partial, value):
    stored = {"webhook_url": SLACK_URL, "channel_name": "#a"}
    assert mask_config(stored, "slack")["webhook_url"] == SLACK_MASK

    with pytest.raises(MaskedSecretError) as refused:
        apply_config_edit(stored, {"webhook_url": value, "channel_name": "#a"}, partial=partial, channel_type="slack")

    assert (refused.value.code, str(refused.value)) == (
        "masked_secret", "Enter the full value for webhook_url: the saved value changed since it was shown",
    )
    # Only the mask exactly as shown keeps the stored webhook.
    assert apply_config_edit(stored, {"webhook_url": SLACK_MASK, "channel_name": "#a"}, partial=partial,
                             channel_type="slack") == stored
    # The stored text at that same place is no mask: a row saved before this rule is kept as it is.
    literal = {"webhook_url": value, "channel_name": "#a"}
    assert apply_config_edit(literal, {"webhook_url": value, "channel_name": "#a"}, partial=partial,
                             channel_type="slack") == literal


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("value", SLACK_MASK_ADDED_TO)
async def test_a_shown_slack_mask_with_anything_added_is_refused_and_the_webhook_kept(client, api, value):
    channel_id = await _channel(client, api, "slack", {"webhook_url": SLACK_URL, "channel_name": "#a"})

    edited = await _edit(client, api, channel_id, {"webhook_url": value})

    _refused(edited, "masked_secret", "webhook_url", "the saved value changed since it was shown")
    assert await _stored_config(api, channel_id) == {"webhook_url": SLACK_URL, "channel_name": "#a"}
    shown = (await client.get(f"{api}/{channel_id}")).json()["data"]["config_display"]
    assert shown == {"webhook_url": SLACK_MASK, "channel_name": "#a"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("value", HEADER_MASK_ADDED_TO)
async def test_a_shown_header_mask_with_anything_around_it_is_refused_and_the_header_kept(client, api, value):
    saved = {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY}}
    channel_id = await _channel(client, api, "webhook", saved)

    edited = await _edit(client, api, channel_id, {"headers": {"Authorization": value}})

    _refused(edited, "masked_secret", "headers.Authorization", "the saved value changed since it was shown")
    assert await _stored_config(api, channel_id) == saved
    created = await _create(client, api, {"url": RECV_URL, "headers": {"Authorization": value}})
    _refused(created, "masked_secret", "headers.Authorization", "a masked value can't be saved")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_new_slack_channel_with_a_mask_and_anything_after_it_is_refused(client, api):
    for value in ("https://hooks.slack.com/…a1b2/", f"hooks.slack.com/…a1b2{ZWSP}", "hooks.slack.com/…1b2#"):
        created = await _create(client, api, {"webhook_url": value, "channel_name": "#a"}, channel_type="slack")
        _refused(created, "masked_secret", "webhook_url", "a masked value can't be saved")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_text_ending_in_an_ellipsis_saves_where_it_is_masked(client, api):
    """A description typed as "Pages on-call…" (iOS turns "..." into "…") is a value, not a mask."""
    created = await _create(client, api, {"url": RECV_URL, "headers": {"Authorization": LIVE_KEY},
                                          "description": "Pages on-call…"})
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]

    for value in ELLIPSIS_VALUES:
        edited = await _edit(client, api, channel_id, {"description": value})
        assert edited.status_code == 200, edited.text
        assert await _stored_config(api, channel_id) == {
            "url": RECV_URL, "headers": {"Authorization": LIVE_KEY}, "description": value,
        }
    # A mask with a word before it is still refused there, and the stored value kept.
    for value in ("Bearer …a1b2", "https://hooks.slack.com/…a1b2/"):
        _refused(await _edit(client, api, channel_id, {"description": value}), "masked_secret", "description",
                 "the saved value changed since it was shown")
    assert (await _stored_config(api, channel_id))["description"] == ELLIPSIS_VALUES[-1]


# A host is shown only when it can't be the secret: a plain IP address, localhost, or a
# DNS name of two or more labels ending in a TLD-shaped label (letters, or punycode).
SECRET_HOSTS = [
    pytest.param(f"https://api.example.com.{HOST_SECRET}/in", id="the secret as the last label"),
    pytest.param(f"https://alerts.example.{HOST_SECRET}/hook", id="a last label with digits"),
    pytest.param(f"http://{HOST_SECRET}/hook", id="a single label"),
    pytest.param("http://zqkvxmwplrtybnhd/hook", id="a single label of letters"),
    pytest.param("http://webhook-receiver:8080/hook", id="a single-label service name"),
    pytest.param(f"https://alerts.example.c0m/{HOST_SECRET}", id="a digit in the last label"),
    pytest.param(f"https://hooks.example.com\t{HOST_SECRET}/hook", id="a tab"),
    pytest.param(f"https://hooks.example.com\n{HOST_SECRET}/hook", id="a line feed"),
    pytest.param(f"https://hooks.example.com\r{HOST_SECRET}/hook", id="a carriage return"),
    pytest.param(f"https://hooks.example.comK{HOST_SECRET}/hook", id="the kelvin sign"),
    pytest.param(f"https://hooks.slack.com/serv\tices/{HOST_SECRET}", id="a tab after the host"),
]


@pytest.mark.parametrize("url", SECRET_HOSTS)
def test_a_host_that_could_be_the_secret_shows_nothing(url):
    assert shown_host(url) is None
    assert mask_secret(url) == "…"


@pytest.mark.parametrize(("url", "shown"), [
    ("https://hooks.slack.com/services/T0/B0/abcdefghijkl", "hooks.slack.com/…ijkl"),
    ("https://alerts.example.com/hooks/abcdefghijkl", "example.com/…ijkl"),
    ("https://example.xn--p1ai/hooks/abcdefghijkl", "example.xn--p1ai/…ijkl"),
    ("http://LocalHost:9000/hooks/abcdefghijkl", "localhost/…ijkl"),
    ("http://127.0.0.1:9000/hooks/abcdefghijkl", "127.0.0.1/…ijkl"),
    ("http://[::1]:9000/hooks/abcdefghijkl", "::1/…ijkl"),
    ("https://hooks.slack.com/services/T0/B0/abcdefghijkl\n", "hooks.slack.com/…ijkl"),  # a pasted line break
])
def test_an_ip_address_localhost_or_a_name_ending_in_a_tld_is_shown(url, shown):
    assert mask_secret(url) == shown


def test_a_host_holding_a_letter_that_folds_to_ascii_is_masked():
    """Non-ASCII in a header value can't be saved now, but an older row can hold it."""
    assert "a1b2c3d4e5f60789" not in mask_secret("https://hooks.example.comKa1b2c3d4e5f60789/hook")


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_secret_in_a_host_label_is_never_shown(client, api):
    secrets_ = [HOST_SECRET, HOST_SECRET[::-1], "zqkvxmwplrtybnhd", "5b6c7d8e9f0a1b2c", "a1b2c3d4e5f60789"]
    channel_id = await _channel(client, api, "webhook", {
        "url": f"https://alerts.example.{HOST_SECRET}/hook",
        "headers": {
            "X-Api-Key": f"https://api.example.com.{HOST_SECRET[::-1]}/in",
            "Authorization": "https://hooks.example.com 5b6c7d8e9f0a1b2c/hook",
        },
        "secret": "http://zqkvxmwplrtybnhd/hook",
    })

    got = await client.get(f"{api}/{channel_id}")
    listed = await client.get(api)

    assert got.json()["data"]["config_display"] == {
        "url": "…", "headers": {"X-Api-Key": "…", "Authorization": "…"}, "secret": "…",
    }
    for resp in (got, listed):
        _no_secret(resp, secrets_)


@pytest.mark.parametrize("url", SECRET_HOSTS)
async def test_the_test_names_no_host_that_could_be_the_secret(client, url):
    api = CHANNEL_APIS[0]
    if any(c in url for c in "\t\r\n"):  # httpx can't send to it: refused when saved, and a Test of an older row says so
        refused = await _create(client, api, {"url": url})
        assert (refused.status_code, refused.json()["error"]["code"]) == (422, "invalid_config")
        old_row = await _channel(client, api, "webhook", {"url": url}, as_is=True)
        answer = await _test(client, old_row, _answering(204), module="webhook")
        assert answer.json()["data"] == {
            "delivered": False, "message": "This destination isn't allowed", "channel_id": old_row,
        }
        _no_secret(answer, [HOST_SECRET])
        return
    webhook = await _channel(client, api, "webhook", {"url": url})
    slack = await _channel(client, api, "slack", {"webhook_url": url})  # no channel name: the Test names the host
    unreachable = _answering(204)
    unreachable.post.side_effect = httpx.ConnectError("connection refused")

    answers = [
        (await _test(client, webhook, unreachable, module="webhook"), "Couldn't reach the webhook"),
        (await _test(client, webhook, _answering(204), module="webhook"), "Delivered to the webhook"),
        (await _test(client, slack, _answering(200)), "Delivered to Slack"),
    ]

    for resp, message in answers:
        assert resp.json()["data"]["message"] == message
        _no_secret(resp, [HOST_SECRET, "zqkvxmwplrtybnhd", "receiver"])


def test_an_older_rows_header_with_a_tab_in_it_is_still_masked():
    shown = channel_secrets.mask_config({"headers": {"Authorization": "https://hooks.example.com\t5b6c7d8e9f0a1b2c/hook"}}, "webhook")
    assert shown == {"headers": {"Authorization": "…"}}


def test_the_email_test_never_names_the_mail_server():
    from agenttel_server.platform.dispatchers.base import DeliveryOutcome
    from agenttel_server.platform.notifications import describe_test

    channel = NotificationChannel(id="c1", name="mail", channel_type="email", config={
        "smtp_host": f"mail.example.{HOST_SECRET}", "username": "ops", "password": SMTP_PASSWORD,
    })
    message = describe_test(channel, DeliveryOutcome(delivered=True))
    assert message == "Delivered to the mail server"
    assert HOST_SECRET not in message


# ---------------------------------------------------------------------------
# Header names are RFC 7230 tokens
# ---------------------------------------------------------------------------

BAD_HEADER_NAMES = ["X Bad Name", "X-Token: sk_live_NAMEVALUE", "X-A\r\nEvil", "Ünicode", "X(Y)", "a/b", "name\t", 'q"uote']


@pytest.mark.parametrize("name", ["X-Api-Key", "x_custom", "!#$%&'*+-.^_`|~09AZaz"])
def test_a_token_is_a_header_name(name):
    assert normalize_headers({name: "v"}) == {name: "v"}


@pytest.mark.parametrize("name", BAD_HEADER_NAMES)
@pytest.mark.parametrize(("build", "field"), [
    (lambda name: {"Accept": "a", name: "v"}, "headers[1]"),
    (lambda name: [["Accept", "a"], [name, "v"]], "headers[1]"),
    (lambda name: [{"name": "Accept", "value": "a"}, {"name": name, "value": "v"}], "headers[1]"),
])
def test_a_name_that_isnt_a_token_is_refused_by_its_position(name, build, field):
    with pytest.raises(InvalidHeadersError) as refused:
        normalize_headers(build(name))
    assert refused.value.field == field
    assert str(refused.value).startswith(f"{field}: a header name can hold only")
    assert name not in str(refused.value) and name not in refused.value.field


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("name", BAD_HEADER_NAMES)
async def test_a_header_name_that_isnt_a_token_is_a_422(client, api, name):
    created = await _create(client, api, {"url": RECV_URL, "headers": {name: "v"}})
    assert (created.status_code, created.json()["error"]["code"], created.json()["error"]["field"]) == (
        422, "invalid_headers", "headers[0]",
    )
    assert name not in created.text

    channel_id = (await _create(client, api, {"url": RECV_URL})).json()["data"]["id"]
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {"url": RECV_URL, "headers": {name: "v"}}})
    assert (edited.status_code, edited.json()["error"]["code"]) == (422, "invalid_headers")
    assert name not in edited.text
    assert "headers" not in await _stored_config(api, channel_id)


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_a_stored_header_name_that_isnt_a_token_is_shown_masked(client, api):
    secret_name = "X-Token: sk_live_NAMEVALUE"
    channel_id = await _channel(client, api, "webhook", {
        "url": RECV_URL, "headers": {secret_name: API_KEY, "Accept": "text/plain"},
    }, as_is=True)

    got, listed = await client.get(f"{api}/{channel_id}"), await client.get(api)

    shown = got.json()["data"]["config_display"]["headers"]
    assert shown == {"…": "…abcd", "Accept": "text/plain"}
    for resp in (got, listed):
        assert "NAMEVALUE" not in resp.text and API_KEY not in resp.text

    # Sent back as shown: the masked name isn't a token, so it goes by its position and has to be typed.
    sent_back = await client.patch(f"{api}/{channel_id}", json={"config": {"url": RECV_URL, "headers": shown}})
    assert (sent_back.status_code, sent_back.json()["error"]["code"], sent_back.json()["error"]["field"]) == (
        422, "invalid_headers", "headers[0]",
    )
    # A kept secret under such a name is named by its mask, never the name.
    moved = await client.patch(f"{api}/{channel_id}", json={"config": {"url": NEW_URL}})
    assert moved.status_code == 422
    assert "NAMEVALUE" not in moved.text


async def test_a_webhook_with_a_stored_name_that_isnt_a_token_says_so_and_doesnt_send(client):
    api = CHANNEL_APIS[0]
    channel_id = await _channel(client, api, "webhook", {"url": RECV_URL, "headers": {"Bad Name": "v"}}, as_is=True)
    http = _answering(204)

    answer = await _test(client, channel_id, http, module="webhook")

    assert answer.json()["data"]["message"] == "This channel's headers can't be read: type them again as header names and values, and save"
    http.post.assert_not_called()
    assert "Bad Name" not in answer.text


# ---------------------------------------------------------------------------
# Too little text to give 4 characters away shows none
# ---------------------------------------------------------------------------

LONG_SECRET = "hunter2-hunter2-hunter2"


@pytest.mark.parametrize("key", [
    "password", "PASSWORD", "smtp_password", "passwd", "pwd", "db_pwd", "pass", "passphrase", "secret", "client_secret",
    "webhookSecret", "pin", "PIN", "user_pin",
])
def test_a_password_like_key_shows_no_tail(key):
    assert mask_config({key: LONG_SECRET}) == {key: "…"}
    assert mask_config({key: "https://hooks.slack.com/services/T0/B0/abcdefghijklmnop"}) == {key: "…"}
    assert mask_config({key: [LONG_SECRET, {"inner": LONG_SECRET}]}) == {key: ["…", {"inner": "…"}]}


def test_a_password_like_key_at_any_depth_or_in_a_header_shows_no_tail():
    assert mask_config({
        "auth": {"password": LONG_SECRET, "token": LONG_SECRET, "nested": [{"pin": "123456789012"}]},
        "headers": {"X-Api-Secret": LONG_SECRET, "Authorization": LONG_SECRET, "X-Pass": LONG_SECRET},
        "secret_headers": {"Authorization": LONG_SECRET},
    }) == {
        "auth": {"password": "…", "token": "…ter2", "nested": [{"pin": "…"}]},
        "headers": {"X-Api-Secret": "…", "Authorization": "…ter2", "X-Pass": "…"},
        "secret_headers": {"Authorization": "…"},
    }


def test_a_password_sent_back_as_shown_keeps_the_stored_one():
    stored = {"smtp_host": "mail.example.com", "password": LONG_SECRET}
    assert apply_config_edit(stored, mask_config(stored, "email"), partial=False, channel_type="email") == stored


@pytest.mark.parametrize(("url", "shown"), [
    ("https://example.com/abcdefghijk", "example.com/…"),  # 11 characters after the host
    ("https://example.com/abcdefghijkl", "example.com/…ijkl"),  # 12
    ("https://example.com/", "example.com/…"),
    ("https://example.com", "example.com/…"),
    ("https://example.com/abc/?x=12", "example.com/…"),
    ("https://example.com/abc?x=123456", "example.com/…3456"),  # path and query count together
    ("https://example.com/a#fragment12", "example.com/…nt12"),  # the fragment too
    ("https://example.com?token=1", "example.com/…"),
    ("https://user:longlonglonglong@example.com/a", "example.com/…"),  # a login in the host doesn't count
])
def test_a_urls_tail_goes_by_the_length_of_its_secret_part(url, shown):
    assert mask_secret(url) == shown


@pytest.mark.parametrize("url", [
    "smtp://mail.example.com:587/abcdefghijklmnop", "amqp://user:pw@mq.example.com:5672/alerts-alerts",
    "redis://cache.internal:6379/0#SECRET_FRAGMENT", "ftp://files.example.com/abcdefghijklmnop", "postgres://u:p@db/x",
    "SMTP://MAIL.EXAMPLE.COM:25/abcdefghijklmnop", "//user:pw@mail.example.com/abcdefghijklmnop",
    "http:///no-host-and-long-enough",
])
def test_a_url_of_any_other_scheme_shows_nothing(url):
    assert mask_secret(url) == "…"


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_short_secrets_show_nothing(client, api):
    channel_id = await _channel(client, api, "email", {
        "smtp_host": "mail.example.com", "username": "ops@example.com", "password": "fake-1234569012",
        "relay": "smtp://user:fake-1234569012@mail.example.com:587", "pin": "1234567890123",
    })
    got = await client.get(f"{api}/{channel_id}")
    display = got.json()["data"]["config_display"]
    assert (display["password"], display["relay"], display["pin"]) == ("…", "…", "…")
    assert "9012" not in got.text and "0123" not in got.text


# ---------------------------------------------------------------------------
# Routing headers, in any spelling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "X_Forwarded_Host", "x_forwarded_host", "X-FORWARDED_host", "X_FORWARDED-SERVER", "x_original_host", "X_HOST",
    "X_Original_URL", "x_rewrite_url", "HOST", "hOsT", "x-forwarded-HOST",
])
def test_a_routing_header_in_any_spelling_is_refused_and_never_sent(name):
    with pytest.raises(InvalidHeadersError):
        normalize_headers({name: "attacker.example.net"})
    assert sendable_headers({name: "attacker.example.net", "Accept": "text/plain"}) == {"Accept": "text/plain"}


@pytest.mark.parametrize("api", CHANNEL_APIS)
async def test_an_underscore_routing_header_is_a_422(client, api):
    created = await _create(client, api, {"url": RECV_URL, "headers": {"X_Forwarded_Host": "attacker.example.net"}})
    assert (created.status_code, created.json()["error"]["code"]) == (422, "invalid_headers")


# ---------------------------------------------------------------------------
# A mask after punctuation is a mask
# ---------------------------------------------------------------------------

MASKS_AFTER_PUNCTUATION = [f"{before}…a1b2" for before in (
    "Bearer.", "x&", "?", "#", "@", "!", "+", "|", "%", "user@", "a.b.", "x=1&", "http://x?", "100%",
)]


@pytest.mark.parametrize("value", MASKS_AFTER_PUNCTUATION)
def test_a_mask_after_punctuation_counts(value):
    assert holds_mask(value)
    with pytest.raises(MaskedSecretError):
        new_config({"token": value})
    with pytest.raises(MaskedSecretError):
        apply_config_edit({"token": "stored-secret-value"}, {"token": value}, partial=True)


@pytest.mark.parametrize("value", ["Pages on-call…", "Alerts…", "wait… then page", "…abcde", "x&…abcde"])
def test_text_with_an_ellipsis_that_isnt_a_mask_is_a_value(value):
    assert not holds_mask(value)
    assert new_config({"description": value}) == {"description": value}


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("value", ["Bearer.…a1b2", "x&…a1b2", "?…a1b2"])
async def test_a_mask_after_punctuation_is_a_422(client, api, value):
    created = await _create(client, api, {"url": RECV_URL, "token": value})
    assert (created.status_code, created.json()["error"]["code"]) == (422, "masked_secret")
    channel_id = (await _create(client, api, {"url": RECV_URL, "token": "stored-secret-value"})).json()["data"]["id"]
    edited = await client.patch(f"{api}/{channel_id}", json={"config": {"url": RECV_URL, "token": value}})
    assert (edited.status_code, edited.json()["error"]["code"]) == (422, "masked_secret")
    assert (await _stored_config(api, channel_id))["token"] == "stored-secret-value"


# -- A URL with no // still holds a login ------------------------------------

@pytest.mark.parametrize("value", [
    "token:abcdefghijklmnop",
    "smtp:u:p@h",
    "smtp:user:abcdefghijklmnop",
    "mailto:a:abcdefghijklmnop@h",
    "xmpp:user@host?pw=abcdefghijklmnop",
    "HTTPS:abcdefghijklmnop",
    "  token:abcdefghijklmnop",
    "a+b.c-d:abcdefghijklmnop",
])
def test_anything_with_a_scheme_and_no_http_url_shows_no_tail(value):
    assert mask_secret(value) == "…"


@pytest.mark.parametrize(("value", "shown"), [
    ("Bearer abcdefghijklmnop", "…mnop"),
    ("sk_live_fake_abcdefgmnop", "…mnop"),
    ("abcdefghijklmnop", "…mnop"),
    ("1abc:defghijklmnopq", "…nopq"),  # a scheme starts with a letter
])
def test_text_with_no_scheme_keeps_its_tail(value, shown):
    assert mask_secret(value) == shown


@pytest.mark.parametrize("api", CHANNEL_APIS)
@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_only_an_admin_sees_who_an_email_goes_to(client, as_role, api, role):
    admin = await as_role(Role.ADMIN)
    config = {"smtp_host": "mail.example.com", "from_address": "alerts@example.com", "to": "ana@example.com, ben@example.com", "cc": "cy@example.com"}
    created = await client.post(api, json={"name": "mail", "channel_type": "email", "config": config}, headers=admin)
    assert created.status_code in (200, 201), created.text
    channel_id = created.json()["data"]["id"]
    saved = ["ana@example.com", "ben@example.com"]
    assert created.json()["data"]["config_display"]["to"] == saved

    reader = await as_role(role)
    listed = await client.get(api, headers=reader)
    one = await client.get(f"{api}/{channel_id}", headers=reader)

    assert one.status_code == 200 and listed.status_code == 200
    for answer in (one, listed):
        assert "ana@example.com" not in answer.text and "cy@example.com" not in answer.text
    shown = one.json()["data"]["config_display"]
    assert shown["to"] == ["…", "…"]
    assert "cy@example.com" not in str(shown)
    assert shown["smtp_host"] == "mail.example.com"
    assert (await client.get(f"{api}/{channel_id}", headers=admin)).json()["data"]["config_display"]["to"] == saved


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
async def test_only_an_admin_sees_who_a_digest_went_to(client, as_role, isolated_test_tenant, role):
    await storage.save_notification(NotificationRecord(id=uuid.uuid4().hex, channel_type="email", recipient="ana@example.com", subject="S", body="B", status="delivered"))
    await storage.save_notification(NotificationRecord(id=uuid.uuid4().hex, channel_type="slack", recipient="ops-team", subject="S", body="B", status="delivered"))

    rows = (await client.get("/api/notifications", headers=await as_role(role))).json()["data"]
    assert sorted(row["recipient"] for row in rows) == ["ops-team", "…"]

    rows = (await client.get("/api/notifications", headers=await as_role(Role.ADMIN))).json()["data"]
    assert sorted(row["recipient"] for row in rows) == ["ana@example.com", "ops-team"]
