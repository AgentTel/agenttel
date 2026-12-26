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


def test_a_value_that_is_a_login_goes_too():
    assert redact({"header": "Bearer eyJhbGciOiJIUzI1NiJ9"}) == {"header": f"Bearer {REDACTED}"}
    assert redact(["basic dXNlcjpwYXNzd29yZDE=", "a plain note"]) == [f"basic {REDACTED}", "a plain note"]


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


# --- the shapes a secret also comes in -----------------------------------------------------------


def test_the_key_pass():
    assert is_secret_key("pass") and is_secret_key("db_pass") and is_secret_key("PASS")
    assert not is_secret_key("passport") and not is_secret_key("bypass_cache")


@pytest.mark.parametrize("key", ["password", "db_password", "PGPASSWORD", "dbPassword", "smtp_passwd", "user.pass"])
def test_pass_password_and_passwd_are_secret_as_whole_words_of_a_key(key):
    assert is_secret_key(key)


@pytest.mark.parametrize("key", ["pass_through", "passthrough", "compass", "bypass_cache"])
def test_pass_as_a_verb_or_inside_another_word_isnt(key):
    assert not is_secret_key(key)


@pytest.mark.parametrize("name_field", ["name", "key", "header", "field"])
def test_a_name_value_pair_whose_name_looks_secret_hides_its_value(name_field):
    headers = [{name_field: "Authorization", "value": "abc123"}, {name_field: "Accept", "value": "json"}]
    assert redact({"headers": headers}) == {"headers": [
        {name_field: "Authorization", "value": REDACTED}, {name_field: "Accept", "value": "json"},
    ]}


@pytest.mark.parametrize(("name_field", "value_field"), [("Name", "Value"), ("Key", "Value"), ("NAME", "VALUE"), ("key", "Val")])
def test_a_pairs_fields_count_whatever_their_case(name_field, value_field):
    pair = {name_field: "X-Api-Key", value_field: "k-123"}
    assert redact([pair]) == [{name_field: "X-Api-Key", value_field: REDACTED}]


def test_a_two_item_header_list_hides_its_value():
    headers = [["Authorization", "Bearer abc123456"], ["Accept", "json"]]
    assert redact({"headers": headers}) == {"headers": [["Authorization", REDACTED], ["Accept", "json"]]}
    assert redact(("Cookie", "s=1")) == ["Cookie", REDACTED]
    assert redact(["deploy", "prod"]) == ["deploy", "prod"]


@pytest.mark.parametrize(("sent", "kept"), [
    (["DB_PASSWORD=hunter2", "PATH=/bin"], ["DB_PASSWORD=[redacted]", "PATH=/bin"]),
    ("export API_TOKEN=abc123 PATH=/usr/bin", "export API_TOKEN=[redacted] PATH=/usr/bin"),
    ("host=db user=app password=s3cret dbname=main", "host=db user=app password=[redacted] dbname=main"),
    ("host=db password='se cret' dbname=main", "host=db password=[redacted] dbname=main"),
    ("psql --password=x --host=db", "psql --password=[redacted] --host=db"),
    ("Authorization=Bearer abc123def", "Authorization=[redacted]"),
    ("mode=fast retries=3", "mode=fast retries=3"),
])
def test_name_equals_value_in_env_lists_dsns_and_commands_hides_the_value(sent, kept):
    assert redact(sent) == kept


@pytest.mark.parametrize(("command", "value"), [
    ("curl -H 'X-Api-Key: YOUR_API_KEY' -H \"Accept: json\" https://x", "YOUR_API_KEY"),
    ("curl --header 'Authorization: Bearer YOUR_API_KEY' x", "Bearer YOUR_API_KEY"),
    ("curl -H Cookie:s=1 https://x -v", "s=1"),
    ("curl -H X-Api-Key:YOUR_API_KEY https://x/a -d b", "YOUR_API_KEY"),
])
def test_a_header_inside_a_command_hides_its_value(command, value):
    assert redact(command) == command.replace(value, REDACTED)


@pytest.mark.parametrize("text", [
    "basic monitoring",
    "The token expired.",
    "a basic check of the bearer of bad news",
    "Basic Settings",
    "bearer tokens are short-lived",
    "token count is high",
    "please pass through the gate",
])
def test_words_that_only_sit_near_a_secret_stay(text):
    assert redact(text) == text


def test_keys_that_only_look_like_pass_stay():
    sent = {"pass_through": True, "bypass": False, "compass": "north"}
    assert redact(sent) == sent


@pytest.mark.parametrize(("text", "kept"), [
    ("Authorization: abc123", "Authorization: [redacted]"),
    ("GET / HTTP/1.1\nHost: example.com\nCookie: s=1; t=2\nAccept: */*",
     "GET / HTTP/1.1\nHost: example.com\nCookie: [redacted]\nAccept: */*"),
    ("x-api-key: k-1", "x-api-key: [redacted]"),
    ("curl -H 'Accept: json' -H 'Authorization: Bearer YOUR_API_KEY'", "curl -H 'Accept: json' -H 'Authorization: [redacted]'"),
    ("sent with authorization Basic dXNlcjpwYXNz to them", "sent with authorization Basic [redacted] to them"),
    ("use Token ghp_abc12345xyz now", "use Token [redacted] now"),
])
def test_header_lines_and_logins_in_text_go(text, kept):
    assert redact(text) == kept


def test_prose_about_tokens_stays():
    for text in ("the token expired", "Note: the token is in the vault", "a basic check"):
        assert redact(text) == text


def test_header_lines_in_a_list_go():
    assert redact(["Accept: json", "Authorization: Bearer abc123456"]) == ["Accept: json", "Authorization: [redacted]"]


@pytest.mark.parametrize(("text", "kept"), [
    ("postgresql://app:hunter2@db:5432/main", "postgresql://app:[redacted]@db:5432/main"),
    ("see https://ghp_abc123@github.com/x/y.git", "see https://[redacted]@github.com/x/y.git"),
    ("redis://:s3cret@cache:6379/0", "redis://:[redacted]@cache:6379/0"),
    ("https://api.example.com/v1?api_key=k1&limit=5&token=t2", "https://api.example.com/v1?api_key=[redacted]&limit=5&token=[redacted]"),
    ("https://example.com/a?page=2", "https://example.com/a?page=2"),
])
def test_logins_and_secret_parameters_in_urls_go(text, kept):
    assert redact(text) == kept


def test_json_sent_as_text_is_redacted_and_written_back():
    sent = json.dumps({"env": "prod", "settings": {"token": "t1"}})
    assert json.loads(redact({"body": sent})["body"]) == {"env": "prod", "settings": {"token": REDACTED}}
    plain = '{"env": "prod"}'
    assert redact(plain) == plain  # nothing secret: as it came


@pytest.mark.parametrize(("argv", "kept"), [
    (["deploy", "--password", "x", "--env", "prod"], ["deploy", "--password", REDACTED, "--env", "prod"]),
    (["deploy", "--token=x", "-v"], ["deploy", f"--token={REDACTED}", "-v"]),
    (["run", "--api-key", "k", "--pass", "p"], ["run", "--api-key", REDACTED, "--pass", REDACTED]),
    (["ls", "--color=auto"], ["ls", "--color=auto"]),
])
def test_flags_in_an_argument_list_have_their_values_redacted(argv, kept):
    assert redact({"args": argv}) == {"args": kept}


@pytest.mark.parametrize("key", ["password1", "password2", "new_password1", "passwords", "PASSWORD123", "mypasswordfield"])
def test_a_key_holding_password_anywhere_is_a_secret(key):
    assert redact({key: "s3cret-value"}) == {key: REDACTED}


@pytest.mark.parametrize(("text", "kept"), [
    ("DB_PASSWORD=Xk9;pQ&2zz next", "DB_PASSWORD=[redacted] next"),
    ("host=db password=ab&cd;ef dbname=app", "host=db password=[redacted] dbname=app"),
    ('PGPASSWORD=ab"cd psql', "PGPASSWORD=[redacted] psql"),
    ("run --password=ab;cd now", "run --password=[redacted] now"),
    ("API_TOKEN='ab cd;ef' next", "API_TOKEN=[redacted] next"),
])
def test_an_assigned_value_runs_to_its_quotes_or_to_whitespace_whatever_it_holds(text, kept):
    assert redact(text) == kept


@pytest.mark.parametrize(("text", "kept"), [
    ("sent with Bearer abcdefgh1234 then", "sent with Bearer [redacted] then"),
    ("Authorization:\n  Bearer eyJhbGciOiJIUzI1NiJ9xyz", "Authorization:\n  Bearer [redacted]"),
    ("it sent basic dXNlcjpwYXNz to them", "it sent basic [redacted] to them"),
    ("Authorization:\n  Basic dXNlcjpwYXNzd29yZA==", "Authorization:\n  Basic [redacted]"),
])
def test_bearer_and_basic_logins_go_wherever_they_are(text, kept):
    assert redact(text) == kept


def test_an_unquoted_header_in_a_command_keeps_the_url_and_what_follows():
    command = "curl -H Cookie:s=1 https://example.com/a -d x"
    assert redact(command) == "curl -H Cookie:[redacted] https://example.com/a -d x"
