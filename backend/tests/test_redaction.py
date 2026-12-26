"""What's stored of what a caller sent or a server answered (platform/redaction.py): secrets out, size capped."""

from __future__ import annotations

import json
import re

import pytest

from agenttel_server.platform.redaction import (
    REDACTED,
    TOO_DEEP,
    capped,
    is_secret_key,
    redact,
    stored,
)

# A format the redaction rules don't reach yet: kept here as the target for the follow-up that adds it. strict, so
# a case that starts passing is noticed and its mark taken off.
GAP = pytest.mark.xfail(strict=True, reason="format gap: follow-up")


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
    ('PGPASSWORD=ab"cd psql', "PGPASSWORD=[redacted] psql"),
    ("echo DB_PASSWORD=Xk9;pQ&2zz next", "echo DB_PASSWORD=[redacted] next"),
    ("host=db password=ab&cd;ef dbname=app", "host=db password=[redacted] dbname=app"),
    ('env PGPASSWORD=ab"cd psql', "env PGPASSWORD=[redacted] psql"),
    ("run --password=ab;cd now", "run --password=[redacted] now"),
    ("API_TOKEN='ab cd;ef' next", "API_TOKEN=[redacted] next"),
])
def test_an_assigned_value_runs_to_its_quotes_or_to_whitespace_whatever_it_holds(text, kept):
    assert redact(text) == kept


@pytest.mark.parametrize(("text", "kept"), [
    pytest.param("DB_PASSWORD=Xk9;pQ&2zz next", "DB_PASSWORD=[redacted]", marks=GAP),
    pytest.param("password = my secret phrase", "password = [redacted]", marks=GAP),
    ("password: my secret phrase", "password: [redacted]"),
    ("  db_pass: two words\nhost: db", "  db_pass: [redacted]\nhost: db"),
    ("API_TOKEN='ab cd;ef' next", "API_TOKEN=[redacted] next"),
])
def test_an_unquoted_value_at_the_start_of_a_line_takes_the_rest_of_it(text, kept):
    """A header, INI or YAML line with a colon: its value can hold spaces, so none of it is left looking redacted.
    After = the value runs to whitespace (a format gap, marked)."""
    assert redact(text) == kept


@pytest.mark.parametrize(("text", "kept"), [
    ("sent with Bearer abcdefgh1234 then", "sent with Bearer [redacted] then"),
    ("Authorization:\n  Bearer eyJhbGciOiJIUzI1NiJ9xyz", "Authorization:\n  [redacted]"),  # a header's scheme goes too
    ("it sent basic dXNlcjpwYXNz to them", "it sent basic [redacted] to them"),
    ("Authorization:\n  Basic dXNlcjpwYXNzd29yZA==", "Authorization:\n  [redacted]"),
])
def test_bearer_and_basic_logins_go_wherever_they_are(text, kept):
    assert redact(text) == kept


def test_an_unquoted_header_in_a_command_keeps_the_url_and_what_follows():
    command = "curl -H Cookie:s=1 https://example.com/a -d x"
    assert redact(command) == "curl -H Cookie:[redacted] https://example.com/a -d x"


# --- the corpus: one secret in every format, and the prose left alone ------------------------------------------------
# This is the spec. A format that leaks a piece of the secret fails here; the fix is the general rule in
# platform/redaction.py, not a pattern for that format.

_PIECES = ("Zq7vK", "Lm2pW", "Xr9tB", "Hy4nC", "Jd8sF", "Pw3gT", "Vb6kR")
# Plain: safe anywhere (URLs, headers, unquoted values)
PLAIN = "".join(_PIECES[:3])
# Every hard character but whitespace: ; & ' " and a backslash
NO_SPACE = f"{_PIECES[0]};{_PIECES[1]}&{_PIECES[2]}'{_PIECES[3]}\"{_PIECES[4]}\\{_PIECES[5]}"
# And a space too, for the quoted formats
HARD = f"{NO_SPACE} {_PIECES[6]}"


def _sq(value: str) -> str:
    """Inside single quotes, backslash-escaped (libpq, a Python repr)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _dq(value: str) -> str:
    """Inside double quotes, backslash-escaped (shell, JSON, INI)."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


_BASIC_LOGIN = __import__("base64").b64encode(f"admin:{PLAIN}".encode()).decode()
_BEGIN = "-" * 5 + "BEGIN"
_END = "-" * 5 + "END"

CORPUS = {
    "env unquoted": f"DB_PASSWORD={NO_SPACE} next",
    "env double-quoted": f'DB_PASSWORD="{_dq(HARD)}" next',
    "env single-quoted": f"API_TOKEN='{_sq(HARD)}' next",
    "libpq DSN": f"host=db password='{_sq(HARD)}' dbname=app",
    "libpq DSN unquoted": f"host=db password={NO_SPACE} dbname=app",
    "shell export": f'export PGPASSWORD="{_dq(HARD)}"; psql',
    "flag with =": f"run --password={NO_SPACE} now",
    "flag with a space": f"run --password {NO_SPACE} now",
    "flag quoted": f'run --password "{_dq(HARD)}" now',
    "curl -d JSON": "curl -d '" + json.dumps({"user": "u", "password": HARD}) + "' https://example.com/login",
    "JSON in an error": "request failed: " + json.dumps({"user": "u", "password": HARD}) + " (status 401)",
    "JSON nested in text": "sent " + json.dumps({"db": {"auth": {"secret": HARD}}, "n": 1}),
    "dict repr": "kwargs=" + repr({"user": "u", "password": HARD}),
    "near-JSON with a trailing comma": f'{{"user": "u", "password": "{_dq(HARD)}", }}',
    "YAML list item": f"users:\n  - password: {NO_SPACE}\n    name: u\n",
    "YAML": f"name: u\npassword: {NO_SPACE}\n",
    "YAML quoted": f'password: "{_dq(HARD)}"\n',
    "INI": f'[db]\npassword = "{_dq(HARD)}"\nhost = db\n',
    "TOML inline": f'db = {{ host = "db", password = "{_dq(HARD)}" }}',
    "AWS credentials": f"[default]\naws_secret_access_key = {NO_SPACE}\nregion = eu-west-1\n",
    "URL login": f"postgres://admin:{PLAIN}@db:5432/app",
    "query string": f"https://example.com/cb?password={PLAIN}&user=y",
    "curl Bearer quoted": f"curl -H 'Authorization: Bearer {PLAIN}' https://example.com",
    "curl Bearer double-quoted": f'curl -H "Authorization: Bearer {PLAIN}" https://example.com',
    "curl Bearer unquoted": f"curl -H Authorization: Bearer {PLAIN} https://example.com",
    "curl Basic": f"curl -H 'Authorization: Basic {_BASIC_LOGIN}' https://example.com",
    "Authorization over two lines": f"Authorization:\n  Bearer {PLAIN}\nAccept: json",
    "Bearer in prose": f"retried with Bearer {PLAIN} and failed",
    "Basic in prose": f"it sent basic {_BASIC_LOGIN} to them",
    "header dict": {"Authorization": f"Bearer {PLAIN}", "Accept": "json"},
    "header list": [["Authorization", f"Bearer {PLAIN}"], ["Accept", "json"]],
    "name/value headers": [{"name": "X-Api-Key", "value": HARD}],
    "nested": {"steps": [{"env": {"DB_PASSWORD": HARD}}, {"args": ["--token", HARD]}]},
    "nested text": {"log": [f"connecting with password={NO_SPACE}"]},
    "bytes": f"password={NO_SPACE}".encode(),
    # an unquoted value runs to whitespace, brackets and commas and all
    "env value with brackets and a comma": f"DB_PASSWORD=({_PIECES[0]}){_PIECES[1]},{_PIECES[2]}! next",
    "env value opening a bracket": f"export DB_PASSWORD=({_PIECES[0]}{_PIECES[1]} && run",
    "flag value in braces": f"run --password {{{_PIECES[0]}{_PIECES[1]}}} now",
    "DSN value with a comma": f"host=db password={_PIECES[0]},{_PIECES[1]} dbname=app",
    "DSN value with brackets inside": f"host=db password={_PIECES[0]}({_PIECES[1]}){_PIECES[2]} dbname=app",
    # a value that opens a bracket, through its match
    "auth tuple": f"requests.get(url, auth=('admin', '{_sq(HARD)}'), timeout=5)",
    "list of keys in a dict": "config " + repr({"api_keys": [HARD, PLAIN], "region": "eu"}),
    "password list": f"password=[{_PIECES[0]}, {_PIECES[1]}] next",
    "credentials tuple": f"credentials=(user, {_PIECES[0]}{_PIECES[1]}) next",
    "keyword argument tuple": f"connect(host='db', password=({_PIECES[0]}, {_PIECES[1]}), port=5)",
    # multi-line values
    "PEM under a YAML key": (
        f"private_key: |\n  {_BEGIN} RSA PRIVATE KEY-----\n  {_PIECES[0]}{_PIECES[1]}\n  {_PIECES[2]}\n"
        f"  {_END} RSA PRIVATE KEY-----\nnext: 1\n"
    ),
    "PEM alone": f"key file:\n{_BEGIN} PRIVATE KEY-----\n{_PIECES[0]}{_PIECES[1]}\n{_PIECES[2]}\n{_END} PRIVATE KEY-----\nok",
    "PEM in JSON in text": "loaded " + json.dumps({"pem": f"{_BEGIN} OPENSSH PRIVATE KEY-----\n{PLAIN}\n{_END} OPENSSH PRIVATE KEY-----"}),
    "PEM cut short": f"{_BEGIN} EC PRIVATE KEY-----\n{_PIECES[0]}\n{_PIECES[1]}",
    "YAML literal block": f"db:\n  password: |\n    {_PIECES[0]}{_PIECES[1]}\n    {_PIECES[2]} {_PIECES[3]}\n  host: db\n",
    "YAML folded block": f"secret: >-\n  {_PIECES[0]}\n\n  {_PIECES[1]}\nnext: 1\n",
    "YAML list under a secret key": f"api_keys:\n  - {_PIECES[0]}\n  - {_PIECES[1]}\nregion: eu\n",
    # name/value pairs in text
    "Kubernetes env": f"env:\n  - name: DB_PASSWORD\n    value: {NO_SPACE}\n  - name: MODE\n    value: prod\n",
    "Kubernetes env quoted": f'env:\n- name: "API_TOKEN"\n  value: "{_dq(HARD)}"\n',
    "pair dict repr in text": "env " + repr([{"name": "DB_PASSWORD", "value": HARD}]),
    "pair JSON cut short": f'{{"name": "DB_PASSWORD", "value": "{_dq(HARD)}"',
    "pair value first": f"{{'value': '{_sq(HARD)}', 'name': 'DB_PASSWORD'}} and more",
    "escaped JSON string": "sent body=" + json.dumps(json.dumps({"user": "u", "password": HARD})),
    "escaped JSON fragment": "error: " + json.dumps(json.dumps({"user": "u", "password": HARD}))[1:-1],
    "escaped JSON pair": "env=" + json.dumps(json.dumps([{"name": "DB_PASSWORD", "value": HARD}])),
    # hash rockets and PHP
    "Ruby hash": f"{{'password' => '{_sq(HARD)}', 'user' => 'u'}}",
    "Ruby symbol": f"login(:password => '{_sq(HARD)}', :user => 'u')",
    "PHP array": f"$config['password'] = '{_sq(HARD)}';",
    "PHP double-quoted": f'$config["db_password"] = "{_dq(HARD)}";',
    "INI with spaces": f"[db]\npassword = {_PIECES[0]} {_PIECES[1]} {_PIECES[2]}\nhost = db\n",
    # session cookies
    "curl cookie": f"curl -b 'sessionid={PLAIN}; csrftoken={_PIECES[3]}{_PIECES[4]}' https://example.com",
    "Cookie header": f"Cookie: JSESSIONID={PLAIN}; Path=/",
    "PHP session": f"set PHPSESSID={PLAIN} for the run",
    "connect.sid": f"connect.sid={PLAIN}; HttpOnly",
    "session dict": {"cookies": {"sessionid": HARD, "theme": "dark"}},
    # XML
    "XML element": f"<config><password>{PLAIN}</password><user>u</user></config>",
    "XML element with attributes": f'<ns:apiKey type="x">{PLAIN}</ns:apiKey>',
    "XML add key": f'<add key="ApiKey" value="{PLAIN}" />',
    "XML add value first": f'<add value="{PLAIN}" key="DbPassword"/>',
}

# A long JSON answer: redacted as JSON before it's cut, so its structure rules hold (stored)
_POD = json.dumps({
    "kind": "Pod",
    "spec": {"containers": [{
        "name": "app",
        "env": [{"name": "DB_PASSWORD", "value": HARD}, {"name": "MODE", "value": "prod"}],
        "args": ["--token", HARD, "--verbose"],
    }]},
    "status": {"log": "x" * 20_000},
})
_BODY = json.dumps({
    "api_keys": [HARD, PLAIN],
    "headers": [["Authorization", f"Bearer {PLAIN}"], ["X-Api-Key", HARD]],
    "padding": "y" * 5_000,
})
STORED = {"pod spec answer": _POD, "body with keys and headers": _BODY, "answer under a key": {"answer": _POD}}

# Credentials known by their shape, with no key naming them; built here so no whole one sits in this file
KNOWN = {
    "JWT": f"eyJ{PLAIN}.eyJ{_PIECES[3]}{_PIECES[4]}.{_PIECES[5]}{_PIECES[6]}",
    "GitHub token": f"ghp_{PLAIN}{PLAIN}{_PIECES[3]}",
    "GitHub fine-grained token": f"github_pat_{PLAIN}_{PLAIN}{PLAIN}",
    "Slack token": f"xoxb-{'1' * 11}-{PLAIN}",
    "AWS access key id": f"AKIA{(PLAIN + _PIECES[3]).upper()[:16]}",
    "AWS session key id": f"ASIA{(PLAIN + _PIECES[4]).upper()[:16]}",
    "OpenAI key": f"sk-{PLAIN}{PLAIN}",
    "Anthropic key": f"sk-ant-api03-{PLAIN}{PLAIN}",
    "live key": f"sk-live-{PLAIN}{PLAIN}",
    "Stripe key": f"sk_live_{PLAIN}{PLAIN}",
}


# Formats in CORPUS that the rules don't reach yet (GAP): values that open a bracket, YAML blocks, values with
# spaces after =, name/value pairs and keys in text written out of JSON, XML, escaped JSON, Ruby and PHP keys
FORMAT_GAPS = frozenset({
    "INI with spaces", "Kubernetes env", "Kubernetes env quoted", "PHP array", "PHP double-quoted", "Ruby hash",
    "Ruby symbol", "XML add key", "XML add value first", "XML element", "XML element with attributes",
    "YAML folded block", "YAML list under a secret key", "YAML literal block", "auth tuple", "credentials tuple",
    "env value opening a bracket", "env value with brackets and a comma", "escaped JSON fragment",
    "escaped JSON pair", "escaped JSON string", "flag value in braces", "keyword argument tuple",
    "list of keys in a dict", "pair JSON cut short", "pair dict repr in text", "pair value first", "password list",
})


def _corpus(names):
    return [pytest.param(name, marks=GAP) if name in FORMAT_GAPS else name for name in names]


@pytest.mark.parametrize("name", _corpus(sorted(CORPUS)))
def test_no_piece_of_the_secret_survives_any_format(name):
    left = json.dumps(redact(CORPUS[name]), ensure_ascii=False)
    assert [piece for piece in _PIECES if piece in left] == [], left


@pytest.mark.parametrize("name", _corpus(sorted(CORPUS) + sorted(STORED)))
def test_no_piece_of_the_secret_survives_what_is_stored(name):
    """What's kept, cut to 4 KiB: redacted before it's cut, so a long JSON answer is still read as JSON."""
    from agenttel_server.platform.redaction import stored

    left = json.dumps(stored({**CORPUS, **STORED}[name], 4096), ensure_ascii=False)
    assert [piece for piece in _PIECES if piece in left] == [], left


@pytest.mark.parametrize("name", sorted(KNOWN))
@pytest.mark.parametrize("shape", ["{} failed", "auth {}.", '{{"note": "{}"}}', "x={}"])
def test_a_credential_known_by_its_shape_goes_with_no_key_naming_it(name, shape):
    token = KNOWN[name]
    left = json.dumps(redact(shape.format(token)), ensure_ascii=False)
    assert token not in left and token[8:] not in left, left


# --- a value on the next line, and one cut before it closes ------------------------------------------------------------

def _next_line_texts():
    for key in ("password", "token", "api_key", "Secret", "DB_PASSWORD"):
        for separator in (":", "=", " = ", " :", ": "):
            for indent in ("", "  "):
                for value_indent in (indent, ""):
                    for value in (f"{PLAIN}", f"{_PIECES[3]}{_PIECES[4]}!", f"sk_{_PIECES[5]}"):
                        yield f"{indent}{key}{separator}\n{value_indent}{value}\n{indent}next: 1\n"


def test_a_value_on_the_line_after_its_key_goes():
    """A prompt and its answer, or a key whose value was put on the next line: the next line is the value."""
    leaked = [text for text in _next_line_texts() if any(p in redact(text) for p in _PIECES)]
    assert leaked == []


@pytest.mark.parametrize("text", [
    "Password:\nhunter2",
    "token:\nabc123def456",
    "Enter API key:\nsk_abcdef",
    "password=\nhunter2",
    "  api_key:\n  sk_abcdef123\n",
    "  api_key:\nsk_abcdef123\n",
    "password:\n    hunter2 more\n",
    pytest.param("password:\n\nhunter2", marks=GAP),  # only the line right after the key is read
])
def test_the_value_after_an_empty_key_line_goes(text):
    value = text.split("\n")[-1] or text.split("\n")[-2]
    assert value not in redact(text)


@pytest.mark.parametrize(("text", "secret"), [
    ('Authorization: "Bearer abc123def456ghi', "abc123def456ghi"),
    ("password: 'my secret phrase", "secret phrase"),
    ("password: [abc def ghi", "def ghi"),
    ('password: "abc" def', "def"),
    ("connect(token=(Bearer abc123def456", "abc123def456"),
    ('x Authorization: "Bearer abc123def456ghi', "abc123def456ghi"),
    pytest.param("password='my secret phrase", "secret phrase", marks=GAP),
])
def test_a_value_cut_before_its_quote_or_bracket_closes_goes(text, secret):
    """A log line cut short: at the start of a line the rest of it goes; mid-line, a scheme takes its credential."""
    assert secret not in redact(text)


@GAP
def test_only_a_replaced_value_changes_in_a_literal():
    """A secret inside a literal in text: its value goes, and everything else stays as written."""
    assert redact("got {'password': 'Zq7', 'n': 1e5, 't': (1, 2)} end") == (
        "got {'password': '[redacted]', 'n': 1e5, 't': (1, 2)} end"
    )
    assert redact('got {"auth": {"token": "Zq7"}, "n": 1e5, "x": [1.50]} end') == (
        'got {"auth": "[redacted]", "n": 1e5, "x": [1.50]} end'
    )
    assert redact('{"password": "Zq7",  "n": 1e5}') == '{"password": "[redacted]",  "n": 1e5}'


# --- stored() costs about what it keeps --------------------------------------------------------------------------------

_HOSTILE_ITEM = repr("[" * 200 + "'a' b" + "]" * 200)


_ANSWERS = {
    "hostile list": lambda size: [_HOSTILE_ITEM] * (size // len(_HOSTILE_ITEM)),
    "hostile content": lambda size: {
        "content": [{"type": "text", "text": _HOSTILE_ITEM} for _ in range(size // len(_HOSTILE_ITEM))],
    },
    "prose list": lambda size: ["The service answered normally and nothing was wrong with it. "] * (size // 62),
    "prose": lambda size: "The service answered normally and nothing was wrong with it. " * (size // 62),
    "hostile text": lambda size: _HOSTILE_ITEM * (size // len(_HOSTILE_ITEM)),
    "keys list": lambda size: [f"password={PLAIN} token: abc"] * (size // 40),
    "JSON texts": lambda size: [json.dumps({"password": PLAIN, "rows": ["x" * 60] * 3000})] * (size // 200_000),
}


@pytest.mark.parametrize("name", sorted(_ANSWERS))
def test_stored_takes_time_in_line_with_the_answers_size(name):
    """A 5 MB answer (the largest a tool may send) is redacted and stored inline in the call: the work grows with
    its size, no faster, and stays under a fixed bound. Locally the slowest takes under a second."""
    import time

    from agenttel_server.platform.redaction import stored

    def timed(size: int) -> float:
        answer = _ANSWERS[name](size)
        started = time.perf_counter()
        kept = stored(answer, 16 * 1024)
        took = time.perf_counter() - started
        assert kept["truncated"] is True and len(kept["preview"].encode()) <= 16 * 1024
        assert kept["bytes"] >= size * 0.9  # what was cut off before reading still counts
        assert PLAIN not in kept["preview"]
        return took

    small, large = timed(1024 * 1024), timed(5 * 1024 * 1024)
    assert large < 5
    assert large < 10 * small + 0.25  # five times the size: about five times the time


def test_stored_reports_the_utf8_size_of_what_it_cut():
    from agenttel_server.platform.redaction import stored

    answer = ["é" * 10_000, "ok"]
    kept = stored(answer, 1024)
    assert kept["bytes"] == len(json.dumps(answer, ensure_ascii=False).encode("utf-8"))


def test_a_json_text_is_redacted_whole_before_it_is_cut():
    """A JSON answer longer than what's kept is read as JSON, so a secret deep in it goes, and what's kept starts
    as the answer did."""
    from agenttel_server.platform.redaction import stored

    body = json.dumps({"rows": ["x" * 100] * 200, "auth": {"token": PLAIN}})
    kept = stored({"answer": body}, 1024)
    assert PLAIN not in json.dumps(kept) and kept["preview"].startswith('{"answer": "{\\"rows\\"')


def test_a_text_longer_than_what_is_read_is_cut_not_parsed():
    from agenttel_server.platform.redaction import MAX_TEXT_CHARS

    huge = json.dumps({"password": PLAIN, "rows": ["x"] * MAX_TEXT_CHARS})
    assert PLAIN not in redact(huge)[:1000]  # read as text: the key and its value still go


def test_stored_keeps_a_secret_out_of_what_it_kept_and_counts_the_rest():
    from agenttel_server.platform.redaction import stored

    answer = [f"password={PLAIN}"] + ["filler text " * 100] * 200 + [f"password={PLAIN}"]
    kept = stored(answer, 4096)
    assert PLAIN not in kept["preview"] and kept["preview"].startswith('["password=[redacted]"')


@pytest.mark.parametrize(("text", "secret"), [
    ("x=a1,api_key:Bearer abc123def456", "abc123def456"),
    ("password=hunter2,token:\n  abc123def456", "abc123def456"),
    ('secret = "hunter2}[Authorization: \nabc123def456', "abc123def456"),
    ("https://h/p?sessionid=Bearer abc123def456", "abc123def456"),
    ("x sessionid=>Bearer abc123def456", "abc123def456"),
    ("     password:\n  hunter2", "hunter2"),
    ("password: x\nTOKEN=\nabc123def456", "abc123def456"),
])
def test_a_key_inside_or_after_another_value_still_takes_its_own(text, secret):
    """A value runs to whitespace, so a key glued to it ("x,api_key:…") is read inside it, with its scheme's
    credential and its next line; a scheme in a URL's parameter takes its token too."""
    assert secret not in redact(text)


@pytest.mark.parametrize(("text", "secret"), [
    ("password: x\r", "x"),
    ("token = abc123\rnext", "abc123"),
    ("a\rpassword: hunter2\r\nb", "hunter2"),
    ('{"password": "hunter2"}\r', "hunter2"),
    ("password:\r\nhunter2\r\n", "hunter2"),
])
def test_a_bare_carriage_return_is_read_without_error(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(("text", "secret"), [
    ('{"pass\\/word": "hunter2", "n": 1}', "hunter2"),
    ('{"auth": {"pass\\/word": "hunter2"}, "rows": [1]}', "hunter2"),
    ('{"token\\ud800": "hunter2"}', "hunter2"),
    ('{"\\ud83d\\ude00token": "hunter2", "x": "\\ud800"}', "hunter2"),
    ('{"to\\u006ben": "hunter2"}', "hunter2"),
])
def test_json_keys_with_escapes_are_read_as_keys(text, secret):
    """JSON escapes in a key (\\/, \\u, a lone surrogate) are undone by the parser, so the key is matched as
    written, and nothing raises when what's left is stored."""
    from agenttel_server.platform.redaction import stored

    assert secret not in redact(text)
    assert secret not in json.dumps(stored(text, 4096))
    padded = text[:-1] + ', "pad": "' + "x" * 8000 + '"}'  # longer than what's kept: read as JSON first
    assert secret not in json.dumps(stored({"answer": padded}, 4096))


@pytest.mark.parametrize("text", [
    'got {"pass\\/word": "hunter2"} back',  # escapes in a key inside text: no parse there
    "password: [\n  hunter2\n]",  # a bracket's lines after the first
    "token:\rhunter2",  # a bare carriage return ends no line
])
@GAP
def test_formats_text_patterns_dont_reach_yet(text):
    assert "hunter2" not in redact(text)


def test_nesting_too_deep_to_parse_is_read_as_text():
    """json.loads raises RecursionError, not ValueError, on nesting too deep for it (how deep depends on the Python
    version): the text is read as text and kept, and a secret beside it still goes."""
    deep = "[" * 100_000 + "]" * 100_000
    assert redact(deep) == deep
    assert redact(f"got {deep} back") == f"got {deep} back"
    shallower = "[" * 1000 + "]" * 1000  # parsed by some versions (deeper than 32 levels reads "[too deep]")
    assert redact(f"with password=x {shallower}").startswith("with password=[redacted] [")


PROSE = [
    "Bearer authentication is required",
    "Bearer instruments",
    "The token expired.",
    "Basic Settings",
    "basic monitoring",
    "password reset email sent",
    "please pass through the gate",
    {"pass_through": True, "compass": "north"},
    "ask-me anything",
    "sk-1 is too short",
    "the eyJ prefix marks a JWT",
    "risk-management-framework-2026-review",
    "the session ended at noon",
    "<name>MODE</name><value>prod</value>",
    "name: MODE\nvalue: prod",
    "[INFO] started (pid 42) {ok}",
    "it's [not] {json}, 'is it'?",
    "rows: [('a', 1), ('b', 2)] loaded",
    "{'shape': (3, 4), 'name': 'x'}",
    "frames [b'abc', b'def'] read",
    "x " + "[" * 40 + "1" + "]" * 40,
    "[" * 40 + "]" * 40,
    '{"n": 1e5, "ok": true, "list": [1.50, -0]}',
    "password:\nhost: db",
    "db:\n  password:\n  host: x",
    "[auth]\ntoken =\n[db]\nhost = x",
    "[auth]\ntoken:\n[db]",
    "switch (kind) {\ncase TOKEN:\n    return parse(line);\ncase SECRET:\n    return 0;\n}",
    "settings:\n  token:\n  - first\n  - second\n",
    "steps:\n  password:\n  * one\n  1. two\n",
    "config = {\n  token:\n}\n",
    "auth:\n  token:\n  # set it later\n",
    "password:\n// not set\n",
    "tokens:\n  api_key:\nHOST=db\n",
    "plain\rtext\r",
    '{"path\\/to": "a\\/b", "n": [1, 2], "e": "\\u00e9"}',
    '{"name": "x", "nested": {"rows": [1, 2.5e3]}}',
    "[" * 40 + '{"a": 1}' + "]" * 40,
]


@pytest.mark.parametrize("text", PROSE, ids=str)
def test_prose_comes_back_unchanged(text):
    assert redact(text) == text


# --- no pattern runs away on pathological text -------------------------------------------------------------------------

_PATHOLOGICAL = {
    "a-": "a-" * 100_000,
    "a. then =": "a." * 100_000 + "=",
    "digits": "1" * 200_000,
    "word then colon": "a" * 200_000 + ":",
    "key and spaces": "password:" + " " * 200_000 + "x",
    "header and spaces": "X-Api-Key: b" + " " * 200_000 + "c",
    "schemes": "a+" * 100_000 + "://",
    "quotes": '"' + "\\a" * 100_000,
    "bearer runs": "Bearer " + "a" * 200_000 + ".",
    "query": "?" + "a" * 200_000,
    "PEM begins": (_BEGIN + " PRIVATE KEY-----") * 6_000,
    "JWT runs": "eyJ-" * 50_000,
    "JWT segments": "eyJaaaaaaaa." * 16_000,
    "sk runs": "sk-" * 66_000,
    "open braces": "{" * 200_000,
    "nested lists": "[" * 100_000 + "]" * 100_000,
    "mixed brackets": "(" * 100_000 + "]" * 100_000,
    "bracket values": "password=(" * 20_000,
    "quoted brackets": "['a', " * 30_000,
    "XML opens": "<password a='b'>" * 12_000,
    "pair names": "- name: DB_PASSWORD\n" * 10_000,
    "pair spaces": "name: DB_PASSWORD" + " " * 200_000 + "value",
    "escaped quotes": '\\"' * 100_000,
    "escaped keys": '\\"password\\":\\"' * 15_000,
    "block heads": "password: |\n" * 20_000,
    "hash rockets": "'password' => " * 15_000,
    "line keys": "password = a\n" * 15_000,
    "pairs over deeper lines": "".join(" " * i + "name=password value=\n" for i in range(700)),
    "empty keys": "password:\n" * 20_000,
    "sibling lines": "token:\nhost: db\n" * 12_000,
    "unclosed openers": "\npassword: '" * 20_000,
    "unclosed mid-line": "x token=(Bearer " * 12_000,
    "section headers": "[" + "a" * 120 + "\n" + "[a]" * 60_000,
    "switch labels": "case case case " * 16_000,
    "spaces": " " * 250_000,
    "next lines over spaces": "token:\n" + " " * 250_000,
    "glued keys": "x=a,token:b" * 22_000,
    "empty keys over keys": "token:\npassword:\n" * 12_000,
}


@pytest.mark.parametrize("unit", [
    "password=hunter2 token: abc Authorization: Bearer abc123def456 https://u:p@h/x?api_key=1 ok\n",
    "the service answered normally, nothing was wrong with it\n",
    "token:\nhunter2\n[db]\npassword = x\ncase TOKEN:\n  return 1\n",
])
def test_redact_takes_time_in_line_with_the_text(unit):
    """A quarter of the text takes about a quarter of the time: no pattern grows faster than the text."""
    import time

    def timed(size: int) -> float:
        text = unit * (size // len(unit))
        started = time.perf_counter()
        redact(text)
        return time.perf_counter() - started

    small, large = timed(64 * 1024), timed(256 * 1024)
    assert large < 1
    assert large < 8 * small + 0.05


@pytest.mark.parametrize("name", sorted(_PATHOLOGICAL))
def test_every_pattern_finishes_quickly_on_pathological_text(name):
    import time

    from agenttel_server.platform import redaction

    text = _PATHOLOGICAL[name]
    patterns = [value for value in vars(redaction).values() if isinstance(value, re.Pattern)]
    for pattern in patterns:
        started = time.perf_counter()
        for _ in pattern.finditer(text):
            pass
        assert time.perf_counter() - started < 0.5, pattern.pattern
    started = time.perf_counter()
    redact(text)
    assert time.perf_counter() - started < 0.5


def test_stored_cuts_text_before_it_is_read():
    from agenttel_server.platform.redaction import stored

    sent = {"log": "x" * 5_000_000 + f" password={PLAIN}"}
    kept = stored(sent, 4096)
    assert kept["truncated"] is True and len(kept["preview"]) <= 4096
