"""A PagerDuty channel's config as it is saved, and what its Test and its failures say.

    routing_key ──▶ 32 letters and digits (PagerDuty checks the length; a ruleset's key starts with R), trimmed
    region ───────▶ us or eu, or none (us)
    an edit ──────▶ checks what it sends; a mask sent back keeps the stored key unchecked;
                    a new region with the key kept asks for the key again (destination_changed)
    words ────────▶ the Test says both its alert and resolve went, or that the alert was left open; a refusal says to check the key

Plain tests: no database.
"""

from __future__ import annotations

import pytest

from agenttel_server.models.notification import NotificationChannel
from agenttel_server.platform.channel_secrets import (
    PAGERDUTY_KEY_MESSAGE,
    PAGERDUTY_REGION_MESSAGE,
    ChannelConfigError,
    DestinationChangedError,
    MaskedSecretError,
    apply_config_edit,
    check_pagerduty_config,
    mask_config,
    new_config,
)
from agenttel_server.platform.dispatchers.base import DeliveryOutcome
from agenttel_server.platform.dispatchers.pagerduty import OpenTestAlert
from agenttel_server.platform.notifications import (
    PAGERDUTY_TEST_DELIVERED_MESSAGE,
    _pagerduty_test_words,
    describe_test,
)

KEY = "fake" * 7 + "abcd"
OTHER_KEY = "Fake" * 7 + "wxyz"
RULESET_KEY = "R" + "fake" * 7 + "abc"


def _refused(config: dict, field: str, message: str, channel_type: str = "pagerduty") -> None:
    with pytest.raises(ChannelConfigError) as refused:
        new_config(config, channel_type)
    assert (refused.value.code, refused.value.field, str(refused.value)) == ("invalid_config", field, message), config


def test_a_key_of_32_letters_and_digits_is_saved_trimmed():
    assert new_config({"routing_key": KEY}, "pagerduty") == {"routing_key": KEY}
    assert new_config({"routing_key": f"  {KEY}\n", "region": "eu", "name": "Checkout on-call"}, "pagerduty") == {
        "routing_key": KEY, "region": "eu", "name": "Checkout on-call",
    }
    assert new_config({"routing_key": RULESET_KEY, "region": None}, "pagerduty")["routing_key"] == RULESET_KEY
    assert new_config({"routing_key": "0123456789" * 3 + "ab", "region": ""}, "pagerduty")["region"] == ""


def test_anything_else_is_refused_naming_the_key():
    for config in (
        {}, {"routing_key": ""}, {"routing_key": None}, {"routing_key": KEY[:-1]}, {"routing_key": KEY + "e"},
        {"routing_key": KEY[:-1] + "-"}, {"routing_key": KEY[:-1] + "é"}, {"routing_key": 5}, {"routing_key": [KEY]},
        {"routing_key": KEY[:16] + " " + KEY[17:]},
    ):
        _refused(config, "routing_key", PAGERDUTY_KEY_MESSAGE)


def test_a_region_that_isnt_us_or_eu_is_refused():
    for region in ("US", "eu-west", "mars", 1, ["eu"], {"a": "eu"}, True):
        _refused({"routing_key": KEY, "region": region}, "region", PAGERDUTY_REGION_MESSAGE)


def test_the_words_of_the_refusals():
    assert PAGERDUTY_KEY_MESSAGE == "routing_key must be a PagerDuty integration key: 32 letters and digits"
    assert PAGERDUTY_REGION_MESSAGE == "region must be us or eu"


def test_a_copied_mask_is_a_mask_first():
    with pytest.raises(MaskedSecretError):
        new_config({"routing_key": "…abcd"}, "pagerduty")


def test_other_channel_types_dont_check_these_keys():
    assert new_config({"url": "https://example.com/x", "routing_key": "short", "region": "mars"}, "webhook")["region"] == "mars"
    check_pagerduty_config({}, None)


def test_the_key_is_shown_masked_and_the_region_in_clear():
    assert mask_config({"routing_key": KEY, "region": "eu", "name": "Checkout on-call"}, "pagerduty") == {
        "routing_key": "…abcd", "region": "eu", "name": "Checkout on-call",
    }


# --- an edit ---------------------------------------------------------------------------------------


STORED = {"routing_key": KEY, "region": "us", "name": "on-call"}


def _edit(update: dict, stored: dict | None = None) -> dict:
    return apply_config_edit(STORED if stored is None else stored, update, partial=True, channel_type="pagerduty")


def test_the_mask_sent_back_keeps_the_key():
    assert _edit({"routing_key": "…abcd", "name": "Checkout on-call"}) == {**STORED, "name": "Checkout on-call"}
    assert _edit({"name": "x"}) == {**STORED, "name": "x"}


def test_a_stored_key_older_than_the_rule_is_kept_when_its_mask_comes_back():
    old = {"routing_key": "oldkey" * 2 + "1234"}  # 16 characters: shown as "…1234"
    assert _edit({"routing_key": "…1234", "name": "n"}, old) == {**old, "name": "n"}


def test_a_new_key_is_checked():
    assert _edit({"routing_key": OTHER_KEY})["routing_key"] == OTHER_KEY
    for key in ("short", None, ""):
        with pytest.raises(ChannelConfigError) as refused:
            _edit({"routing_key": key})
        assert refused.value.field == "routing_key", key


def test_a_new_region_asks_for_the_key_again():
    with pytest.raises(DestinationChangedError) as refused:
        _edit({"region": "eu"})
    assert (refused.value.code, refused.value.field) == ("destination_changed", "routing_key")
    with pytest.raises(DestinationChangedError):
        _edit({"routing_key": "…abcd", "region": "eu"})
    assert _edit({"routing_key": OTHER_KEY, "region": "eu"}) == {**STORED, "routing_key": OTHER_KEY, "region": "eu"}


def test_no_region_and_us_are_the_same_place():
    assert _edit({"region": None}) == {"routing_key": KEY, "name": "on-call"}
    assert _edit({"region": "us"}, {"routing_key": KEY}) == {"routing_key": KEY, "region": "us"}
    assert _edit({"region": ""}) == {**STORED, "region": ""}


def test_a_bad_region_with_a_new_key_is_refused_naming_the_region():
    with pytest.raises(ChannelConfigError) as refused:
        _edit({"routing_key": OTHER_KEY, "region": "mars"})
    assert (refused.value.code, refused.value.field) == ("invalid_config", "region")


# --- words -----------------------------------------------------------------------------------------


def _channel(key: str = KEY) -> NotificationChannel:
    return NotificationChannel(id="pd", channel_type="pagerduty", config={"routing_key": key})


def _said(outcome: DeliveryOutcome, key: str = KEY) -> str:
    return describe_test(_channel(key), outcome)


def test_a_failure_says_what_pagerduty_said():
    assert [_said(DeliveryOutcome(delivered=False, problem="http", status_code=code)) for code in (400, 401, 403, 404, 410)] == [
        f"PagerDuty refused the alert: check the integration key and the service region ({code})" for code in (400, 401, 403, 404, 410)
    ]
    assert _said(DeliveryOutcome(delivered=False, problem="http", status_code=429)) == "PagerDuty is rate limiting: try again in a minute (429)"
    assert _said(DeliveryOutcome(delivered=False, problem="http", status_code=503)) == "PagerDuty had a server error (503)"
    assert _said(DeliveryOutcome(delivered=False, problem="http", status_code=413)) == "PagerDuty didn't accept the message (413)"
    assert _said(DeliveryOutcome(delivered=False, problem="timeout")) == "PagerDuty didn't answer in time"
    assert _said(DeliveryOutcome(delivered=False, problem="unreachable")) == "Couldn't reach PagerDuty"
    assert _said(DeliveryOutcome(delivered=False, problem="no_target")) == "This channel has no integration key saved"
    assert _said(DeliveryOutcome(delivered=False, problem="bad_config")) == (
        "This channel's service region can't be used: choose US or EU and save"
    )
    # Its host is fixed, so a name that doesn't resolve, or is refused, is PagerDuty out of reach
    for problem in ("unresolved_name", "refused_name", "lookup_timeout"):
        assert _said(DeliveryOutcome(delivered=False, problem=problem)) == "Couldn't reach PagerDuty", problem
    assert _said(DeliveryOutcome(delivered=False, problem="error")) == "The test message didn't reach PagerDuty"
    assert _said(DeliveryOutcome(delivered=True, status_code=202)) == "Delivered to PagerDuty"


def test_other_channel_types_keep_their_words_for_a_name_out_of_reach():
    for channel_type, config in (
        ("webhook", {"url": "https://hooks.example.com/in"}),
        ("slack", {"webhook_url": "https://hooks.slack.com/services/T0/B0/x"}),
        ("email", {"smtp_host": "mail.example.com", "recipients": ["ops@example.com"]}),
    ):
        channel = NotificationChannel(id="c", channel_type=channel_type, config=config)
        for problem in ("unresolved_name", "refused_name", "lookup_timeout"):
            said = describe_test(channel, DeliveryOutcome(delivered=False, problem=problem))
            assert said == "Couldn't deliver to this destination", (channel_type, problem)


def test_a_test_says_both_went():
    assert _pagerduty_test_words(_channel(), DeliveryOutcome(delivered=True, status_code=202)) == PAGERDUTY_TEST_DELIVERED_MESSAGE
    assert PAGERDUTY_TEST_DELIVERED_MESSAGE == (
        "PagerDuty took a test alert and its resolve: the service shows one alert, already resolved"
    )


def test_a_test_whose_resolve_didnt_go_says_the_alert_is_open():
    left_open = OpenTestAlert(delivered=False, problem="http", status_code=429)
    assert _pagerduty_test_words(_channel(), left_open) == (
        "PagerDuty took the test alert but not its resolve, so it's still open: resolve it in PagerDuty. "
        "PagerDuty is rate limiting: try again in a minute (429)"
    )
    refused = DeliveryOutcome(delivered=False, problem="http", status_code=400)
    assert _pagerduty_test_words(_channel(), refused) == "PagerDuty refused the alert: check the integration key and the service region (400)"


def test_a_plain_message_is_refused_in_words():
    assert _said(DeliveryOutcome(delivered=False, problem="events_only")) == "PagerDuty gets burn alerts only, so this wasn't sent there"


def test_no_word_shows_the_key():
    for outcome in (
        DeliveryOutcome(delivered=True, status_code=202), DeliveryOutcome(delivered=False, problem="http", status_code=400),
        DeliveryOutcome(delivered=False, problem="no_target"), DeliveryOutcome(delivered=False, problem="timeout"),
    ):
        for key in (KEY, RULESET_KEY):
            said = _pagerduty_test_words(_channel(key), outcome)
            assert key not in said and key[-4:] not in said
