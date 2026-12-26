"""The redaction corpus: formats, prose and costs for platform/redaction.py beyond tests/test_redaction.py.

The target for a follow-up redaction change. Every case here runs against the rules as they are: one they reach
is a normal test, and one they don't is listed in GAPS, where it runs as an xfail, strict, so reaching it fails
the run until its name comes off the list. Prose here must stay unchanged, gaps or not.
"""

from __future__ import annotations

import json
import re

import pytest

from agenttel_server.platform.redaction import (
    redact,
    stored,
)

# A format the redaction rules don't reach yet: kept here as the target for the follow-up that adds it. strict, so
# a case that starts passing is noticed and its mark taken off.
GAP = pytest.mark.xfail(strict=True, reason="format gap: follow-up")
# The cases the rules don't reach yet, by test name (with its parameters, as pytest names it)
GAPS: frozenset[str] = frozenset({
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-AWS access key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-AWS session key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-Anthropic key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-GitHub fine-grained token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-GitHub token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-JWT]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-OpenAI key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-Slack token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-Stripe key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[auth {}.-live key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-AWS access key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-AWS session key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-Anthropic key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-GitHub fine-grained token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-GitHub token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-JWT]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-OpenAI key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-Slack token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-Stripe key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[x={}-live key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-AWS access key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-AWS session key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-Anthropic key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-GitHub fine-grained token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-GitHub token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-JWT]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-OpenAI key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-Slack token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-Stripe key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{{"note": "{}"}}-live key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-AWS access key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-AWS session key id]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-Anthropic key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-GitHub fine-grained token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-GitHub token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-JWT]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-OpenAI key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-Slack token]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-Stripe key]',
    'test_a_credential_known_by_its_shape_goes_with_no_key_naming_it[{} failed-live key]',
    'test_a_secret_found_by_an_earlier_attempt_goes[Bearer beside Authorization]',
    'test_a_secret_found_by_an_earlier_attempt_goes[JSON padded past 256 KiB]',
    'test_a_secret_found_by_an_earlier_attempt_goes[bracket over lines]',
    'test_a_secret_found_by_an_earlier_attempt_goes[duplicate keys]',
    'test_a_secret_found_by_an_earlier_attempt_goes[pair name a DSN]',
    'test_a_secret_found_by_an_earlier_attempt_goes[pair name a query key]',
    "test_a_value_cut_before_its_quote_or_bracket_closes_goes[password='my secret phrase-secret phrase]",
    'test_a_value_cut_before_its_quote_or_bracket_closes_goes[x Authorization: "Bearer abc123def456ghi-abc123def456ghi]',
    'test_an_unquoted_value_at_the_start_of_a_line_takes_the_rest_of_it[DB_PASSWORD=Xk9;pQ&2zz next-DB_PASSWORD=[redacted]]',
    'test_an_unquoted_value_at_the_start_of_a_line_takes_the_rest_of_it[password = my secret phrase-password = [redacted]]',
    'test_every_pattern_finishes_quickly_on_pathological_text[nested lists]',
    'test_formats_text_patterns_dont_reach_yet[got {"pass\\\\/word": "hunter2"} back]',
    'test_formats_text_patterns_dont_reach_yet[password: [\\n  hunter2\\n]]',
    'test_formats_text_patterns_dont_reach_yet[token:\\rhunter2]',
    'test_json_keys_with_escapes_are_read_as_keys[{"\\\\ud83d\\\\ude00token": "hunter2", "x": "\\\\ud800"}-hunter2]',
    'test_json_keys_with_escapes_are_read_as_keys[{"auth": {"pass\\\\/word": "hunter2"}, "rows": [1]}-hunter2]',
    'test_json_keys_with_escapes_are_read_as_keys[{"pass\\\\/word": "hunter2", "n": 1}-hunter2]',
    'test_json_keys_with_escapes_are_read_as_keys[{"to\\\\u006ben": "hunter2"}-hunter2]',
    'test_json_keys_with_escapes_are_read_as_keys[{"token\\\\ud800": "hunter2"}-hunter2]',
    'test_names_that_only_hold_a_secret_word_stay[switch label]',
    'test_nesting_too_deep_to_parse_is_read_as_text',
    'test_no_piece_of_the_secret_survives_any_format[DSN value with a comma]',
    'test_no_piece_of_the_secret_survives_any_format[DSN value with brackets inside]',
    'test_no_piece_of_the_secret_survives_any_format[INI with spaces]',
    'test_no_piece_of_the_secret_survives_any_format[Kubernetes env quoted]',
    'test_no_piece_of_the_secret_survives_any_format[Kubernetes env]',
    'test_no_piece_of_the_secret_survives_any_format[PEM alone]',
    'test_no_piece_of_the_secret_survives_any_format[PEM cut short]',
    'test_no_piece_of_the_secret_survives_any_format[PEM in JSON in text]',
    'test_no_piece_of_the_secret_survives_any_format[PEM under a YAML key]',
    'test_no_piece_of_the_secret_survives_any_format[PHP array]',
    'test_no_piece_of_the_secret_survives_any_format[PHP double-quoted]',
    'test_no_piece_of_the_secret_survives_any_format[PHP session]',
    'test_no_piece_of_the_secret_survives_any_format[Ruby hash]',
    'test_no_piece_of_the_secret_survives_any_format[Ruby symbol]',
    'test_no_piece_of_the_secret_survives_any_format[XML add key]',
    'test_no_piece_of_the_secret_survives_any_format[XML add value first]',
    'test_no_piece_of_the_secret_survives_any_format[XML element with attributes]',
    'test_no_piece_of_the_secret_survives_any_format[XML element]',
    'test_no_piece_of_the_secret_survives_any_format[YAML folded block]',
    'test_no_piece_of_the_secret_survives_any_format[YAML list under a secret key]',
    'test_no_piece_of_the_secret_survives_any_format[YAML literal block]',
    'test_no_piece_of_the_secret_survives_any_format[auth tuple]',
    'test_no_piece_of_the_secret_survives_any_format[credentials tuple]',
    'test_no_piece_of_the_secret_survives_any_format[curl cookie]',
    'test_no_piece_of_the_secret_survives_any_format[env value opening a bracket]',
    'test_no_piece_of_the_secret_survives_any_format[env value with brackets and a comma]',
    'test_no_piece_of_the_secret_survives_any_format[escaped JSON fragment]',
    'test_no_piece_of_the_secret_survives_any_format[escaped JSON pair]',
    'test_no_piece_of_the_secret_survives_any_format[escaped JSON string]',
    'test_no_piece_of_the_secret_survives_any_format[flag value in braces]',
    'test_no_piece_of_the_secret_survives_any_format[keyword argument tuple]',
    'test_no_piece_of_the_secret_survives_any_format[list of keys in a dict]',
    'test_no_piece_of_the_secret_survives_any_format[pair JSON cut short]',
    'test_no_piece_of_the_secret_survives_any_format[pair dict repr in text]',
    'test_no_piece_of_the_secret_survives_any_format[pair value first]',
    'test_no_piece_of_the_secret_survives_any_format[password list]',
    'test_no_piece_of_the_secret_survives_what_is_stored[DSN value with a comma]',
    'test_no_piece_of_the_secret_survives_what_is_stored[DSN value with brackets inside]',
    'test_no_piece_of_the_secret_survives_what_is_stored[INI with spaces]',
    'test_no_piece_of_the_secret_survives_what_is_stored[Kubernetes env quoted]',
    'test_no_piece_of_the_secret_survives_what_is_stored[Kubernetes env]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PEM alone]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PEM cut short]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PEM in JSON in text]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PEM under a YAML key]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PHP array]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PHP double-quoted]',
    'test_no_piece_of_the_secret_survives_what_is_stored[PHP session]',
    'test_no_piece_of_the_secret_survives_what_is_stored[Ruby hash]',
    'test_no_piece_of_the_secret_survives_what_is_stored[Ruby symbol]',
    'test_no_piece_of_the_secret_survives_what_is_stored[XML add key]',
    'test_no_piece_of_the_secret_survives_what_is_stored[XML add value first]',
    'test_no_piece_of_the_secret_survives_what_is_stored[XML element with attributes]',
    'test_no_piece_of_the_secret_survives_what_is_stored[XML element]',
    'test_no_piece_of_the_secret_survives_what_is_stored[YAML folded block]',
    'test_no_piece_of_the_secret_survives_what_is_stored[YAML list under a secret key]',
    'test_no_piece_of_the_secret_survives_what_is_stored[YAML literal block]',
    'test_no_piece_of_the_secret_survives_what_is_stored[answer under a key]',
    'test_no_piece_of_the_secret_survives_what_is_stored[auth tuple]',
    'test_no_piece_of_the_secret_survives_what_is_stored[body with keys and headers]',
    'test_no_piece_of_the_secret_survives_what_is_stored[credentials tuple]',
    'test_no_piece_of_the_secret_survives_what_is_stored[curl cookie]',
    'test_no_piece_of_the_secret_survives_what_is_stored[env value opening a bracket]',
    'test_no_piece_of_the_secret_survives_what_is_stored[env value with brackets and a comma]',
    'test_no_piece_of_the_secret_survives_what_is_stored[escaped JSON fragment]',
    'test_no_piece_of_the_secret_survives_what_is_stored[escaped JSON pair]',
    'test_no_piece_of_the_secret_survives_what_is_stored[escaped JSON string]',
    'test_no_piece_of_the_secret_survives_what_is_stored[flag value in braces]',
    'test_no_piece_of_the_secret_survives_what_is_stored[keyword argument tuple]',
    'test_no_piece_of_the_secret_survives_what_is_stored[list of keys in a dict]',
    'test_no_piece_of_the_secret_survives_what_is_stored[pair JSON cut short]',
    'test_no_piece_of_the_secret_survives_what_is_stored[pair dict repr in text]',
    'test_no_piece_of_the_secret_survives_what_is_stored[pair value first]',
    'test_no_piece_of_the_secret_survives_what_is_stored[password list]',
    'test_no_piece_of_the_secret_survives_what_is_stored[pod spec answer]',
    'test_only_a_replaced_value_changes_in_a_literal',
    'test_prose_comes_back_unchanged[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]',
    'test_prose_comes_back_unchanged[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[{"a": 1}]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]]',
    'test_prose_comes_back_unchanged[auth:\\n  token:\\n  # set it later\\n]',
    'test_prose_comes_back_unchanged[db:\\n  password:\\n  host: x]',
    'test_prose_comes_back_unchanged[password:\\n// not set\\n]',
    'test_prose_comes_back_unchanged[password:\\nhost: db]',
    'test_prose_comes_back_unchanged[settings:\\n  token:\\n  - first\\n  - second\\n]',
    'test_prose_comes_back_unchanged[steps:\\n  password:\\n  * one\\n  1. two\\n]',
    'test_prose_comes_back_unchanged[switch (kind) {\\ncase TOKEN:\\n    return parse(line);\\ncase SECRET:\\n    return 0;\\n}]',
    'test_prose_comes_back_unchanged[tokens:\\n  api_key:\\nHOST=db\\n]',
    'test_stored_reports_the_utf8_size_of_what_it_cut',
    'test_stored_takes_time_in_line_with_the_answers_size[JSON texts]',
    'test_stored_takes_time_in_line_with_the_answers_size[hostile text]',
    'test_stored_takes_time_in_line_with_the_answers_size[prose]',
    'test_the_value_after_an_empty_key_line_goes[password:\\n\\nhunter2]',
    'test_what_is_stored_of_a_long_answer_keeps_no_secret[JSON padded past 256 KiB]',
})


@pytest.fixture(autouse=True)
def _mark_gaps(request):
    if request.node.name in GAPS:
        request.applymarker(GAP)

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
    pytest.param("DB_PASSWORD=Xk9;pQ&2zz next", "DB_PASSWORD=[redacted]"),
    pytest.param("password = my secret phrase", "password = [redacted]"),
    ("password: my secret phrase", "password: [redacted]"),
    ("  db_pass: two words\nhost: db", "  db_pass: [redacted]\nhost: db"),
    ("API_TOKEN='ab cd;ef' next", "API_TOKEN=[redacted] next"),
])
def test_an_unquoted_value_at_the_start_of_a_line_takes_the_rest_of_it(text, kept):
    """A header, INI or YAML line with a colon: its value can hold spaces, so none of it is left looking redacted.
    After = the value runs to whitespace (a format gap, marked)."""
    assert redact(text) == kept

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

@pytest.mark.parametrize("name", sorted(CORPUS))
def test_no_piece_of_the_secret_survives_any_format(name):
    left = json.dumps(redact(CORPUS[name]), ensure_ascii=False)
    assert [piece for piece in _PIECES if piece in left] == [], left

@pytest.mark.parametrize("name", sorted(CORPUS) + sorted(STORED))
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
    pytest.param("password:\n\nhunter2"),  # only the line right after the key is read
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
    pytest.param("password='my secret phrase", "secret phrase"),
])
def test_a_value_cut_before_its_quote_or_bracket_closes_goes(text, secret):
    """A log line cut short: at the start of a line the rest of it goes; mid-line, a scheme takes its credential."""
    assert secret not in redact(text)

def test_only_a_replaced_value_changes_in_a_literal():
    """A secret inside a literal in text: its value goes, and everything else stays as written."""
    assert redact("got {'password': 'Zq7', 'n': 1e5, 't': (1, 2)} end") == (
        "got {'password': '[redacted]', 'n': 1e5, 't': (1, 2)} end"
    )
    assert redact('got {"auth": {"token": "Zq7"}, "n": 1e5, "x": [1.50]} end') == (
        'got {"auth": "[redacted]", "n": 1e5, "x": [1.50]} end'
    )
    assert redact('{"password": "Zq7",  "n": 1e5}') == '{"password": "[redacted]",  "n": 1e5}'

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
    "non-ASCII literal": "x {" + "'\u00e9': '\u00e9', " * 20_000 + "}",
    "pairs over deeper lines": "".join(" " * i + "name=password value=\n" for i in range(700)),
    "empty keys": "password:\n" * 20_000,
    "sibling lines": "token:\nhost: db\n" * 12_000,
    "unclosed openers": "\npassword: '" * 20_000,
    "unclosed mid-line": "x token=(Bearer " * 12_000,
    "section headers": "[" + "a" * 120 + "\n" + "[a]" * 60_000,
    "switch labels": "case case case " * 16_000,
    "glued keys": "x=a,token:b" * 22_000,
    "empty keys over keys": "token:\npassword:\n" * 12_000,
}

@pytest.mark.parametrize("text", PROSE, ids=str)
def test_prose_comes_back_unchanged(text):
    assert redact(text) == text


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


# --- inputs from the checks of each attempt after these rules ------------------------------------------------------

_DSN = "postgres://app:hunter2@db:5432/x"
_PAD = "x" * 6000


@pytest.mark.parametrize(("value", "secret"), [
    pytest.param({"answer": json.dumps({"name": _DSN, "value": "1", "pad": _PAD})}, "hunter2",
                 id="long JSON pair name a DSN"),
    pytest.param({"answer": json.dumps({"name": "https://h/x?api_key=hunter2", "value": 1, "pad": _PAD})}, "hunter2",
                 id="long JSON pair name a query key"),
    pytest.param({"answer": '{"note": "password=hunter2", "pad": "' + _PAD + '", "note": "ok"}'}, "hunter2",
                 id="long JSON duplicate keys"),
    pytest.param({"answer": json.dumps({"field": "Authorization", "content": "Bearer abcdefgh", "pad": _PAD})},
                 "abcdefgh", id="long JSON Bearer beside Authorization"),
    pytest.param({"answer": "[" * 40 + json.dumps({"name": "DB_PASSWORD", "value": "hunter2"}) + "]" * 40}, "hunter2",
                 id="JSON nested past the depth limit"),
    pytest.param([repr({"password": "hunter2", "pad": "y" * 20_000})], "hunter2", id="long literal cut"),
    pytest.param({"answer": json.dumps({"name": "DB_PASSWORD", "value": "hunter2", "pad": "x" * 300_000})},
                 "hunter2", id="JSON padded past 256 KiB"),
])
def test_what_is_stored_of_a_long_answer_keeps_no_secret(value, secret):
    assert secret not in json.dumps(stored(value, 4096))


@pytest.mark.parametrize(("text", "secret"), [
    pytest.param(json.dumps({"name": _DSN, "value": "1"}), "hunter2", id="pair name a DSN"),
    pytest.param(json.dumps({"name": "https://h/x?api_key=hunter2", "value": 1}), "hunter2", id="pair name a query key"),
    pytest.param('{"note": "password=hunter2", "note": "ok"}', "hunter2", id="duplicate keys"),
    pytest.param(json.dumps({"field": "Authorization", "content": "Bearer abcdefgh"}), "abcdefgh",
                 id="Bearer beside Authorization"),
    pytest.param(json.dumps({"name": "DB_PASSWORD", "value": "hunter2", "pad": "x" * 300_000}), "hunter2",
                 id="JSON padded past 256 KiB"),
    pytest.param("password: s3cretToken=", "s3cretToken", id="header value ending like a key"),
    pytest.param("Authorization: abc:token=", "abc", id="header value ending in a colon and ="),
    pytest.param('password:\n"YWJjZGVmZ2g="', "YWJjZGVmZ2g", id="quoted base64 on the next line"),
    pytest.param("password:\nYWJjZGVmZ2g=", "YWJjZGVmZ2g", id="base64 on the next line"),
    pytest.param("default token:\n  hunter2", "hunter2", id="default before a key"),
    pytest.param("x token=Bearer abc!def456 \ue000", "def456", id="credential beside U+E000"),
    pytest.param("password: [\n  hunter2\n]", "hunter2", id="bracket over lines"),
])
def test_a_secret_found_by_an_earlier_attempt_goes(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize("value", [
    pytest.param({"possession_id": "p-1"}, id="possession_id"),
    pytest.param("enterprise_ssid=corp-wifi", id="enterprise_ssid"),
    pytest.param({"obsession_identifier": "x1"}, id="obsession_identifier"),
    pytest.param({"rows": [{"name": "MODE", "value": "prod"}], "n": 1e5}, id="pair with no secret"),
    pytest.param("case TOKEN:\n    return parse(line);", id="switch label"),
])
def test_names_that_only_hold_a_secret_word_stay(value):
    assert redact(value) == value


def test_a_long_json_text_is_read_in_bounded_time():
    """An 11 MB JSON text: no more than MAX_TEXT_CHARS of it is parsed or read."""
    import time

    text = json.dumps({"rows": ["x" * 100] * 110_000, "password": "hunter2"})
    started = time.perf_counter()
    redact(text)
    assert time.perf_counter() - started < 1
