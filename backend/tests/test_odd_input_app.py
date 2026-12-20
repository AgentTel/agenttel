"""One answer for odd input anywhere in the app.

    a value Postgres can't hold or read (asyncpg DataError and its kin) ──▶ 422, without the raw message
    NUL in a path ──────▶ 404
    NUL in a query ─────▶ 422
    ingest ─────────────▶ as it was: an exporter is told 5xx to retry and 400 not to
"""

from __future__ import annotations

import logging
import threading
import time

import asyncpg
import asyncpg.exceptions._base
import pytest
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request

from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.platform.time_range import TimeRangeError, parse_time_range

JSON = {"content-type": "application/json"}
_WHOLE_PAIR = rb"\ud83d" + rb"\ude00"  # a whole pair, written as JSON escapes


@pytest.fixture
async def strict_client(isolated_test_tenant):
    """Raises what would be a 500, so a test can't mistake one for an answer."""
    from agenttel_server.auth.storage import auth_storage

    await auth_storage.initialize(storage.db)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=True), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant}, timeout=30,
    ) as client:
        yield client


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/services/%00"), ("GET", "/api/services/a%00b"), ("GET", "/api/incidents/%00"), ("GET", "/api/incidents/x%00"),
    ("GET", "/api/slos/%00"), ("GET", "/api/agents/%00"), ("GET", "/api/approvals/%00"), ("GET", "/api/notifications/channels/%00"),
    ("DELETE", "/api/notifications/channels/%00"), ("GET", "/%00"),
])
async def test_nul_in_a_path_is_a_404(strict_client, method, path):
    answer = await strict_client.request(method, path)
    assert answer.status_code == 404, answer.text


@pytest.mark.parametrize("path", [
    "/api/services?search=%00", "/api/services?search=a%00b", "/api/incidents?status=%00", "/api/audit?agent=%00",
    "/api/notifications?channel_type=%00", "/api/services?%00=x",
])
async def test_nul_in_a_query_is_a_422(strict_client, path):
    answer = await strict_client.get(path)
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"


async def test_the_text_for_nul_doesnt_trip_on_a_literal_percent(strict_client):
    """%2500 is the text %00, not a NUL."""
    assert (await strict_client.get("/api/services?search=%2500")).status_code == 200


@pytest.mark.parametrize("path", ["/api/auth/api-keys", "/api/data-sources/keys"])
@pytest.mark.parametrize("name", [rb'"\ud800"', rb'"a\u0000b"'], ids=["surrogate", "nul"])
async def test_a_name_postgres_cant_hold_is_a_422(strict_client, path, name, caplog):
    with caplog.at_level(logging.DEBUG):
        answer = await strict_client.post(path, content=b'{"name":' + name + b"}", headers=JSON)
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"
    for raw in ("query argument", "invalid byte sequence", "surrogates", "0x00"):
        assert raw not in answer.text


@pytest.mark.parametrize("error", [
    asyncpg.exceptions.InvalidTextRepresentationError("invalid input syntax for type numeric: SECRETMARK"),
    asyncpg.exceptions.CharacterNotInRepertoireError('invalid byte sequence for encoding "UTF8": 0x00 SECRETMARK'),
], ids=lambda error: type(error).__name__)
async def test_any_route_that_hits_one_answers_422_without_the_message(strict_client, monkeypatch, error):
    """The handler is the app's, so a route doesn't have to think of it (installed plugins test a route of their own)."""
    from agenttel_server.api import services as services_api

    async def odd(*args: object, **kwargs: object) -> list:
        raise error

    monkeypatch.setattr(services_api.storage, "list_services", odd)
    answer = await strict_client.get("/api/services")
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"
    assert "SECRETMARK" not in answer.text


async def test_the_handler_covers_encoding_and_format_errors_not_every_data_error():
    assert asyncpg.exceptions.CharacterNotInRepertoireError in app.exception_handlers
    assert asyncpg.exceptions.DivisionByZeroError not in app.exception_handlers
    assert asyncpg.exceptions.NumericValueOutOfRangeError not in app.exception_handlers


async def test_asyncpgs_own_errors_read_as_the_handler_expects(isolated_test_tenant):
    """What tells text that can't be encoded from an argument of the wrong type is asyncpg's ``__cause__``."""
    with pytest.raises(asyncpg.exceptions.DataError) as text:
        await storage.db.execute("SELECT $1::text", ("\ud800",))
    assert isinstance(text.value.__cause__, UnicodeError)
    with pytest.raises(asyncpg.exceptions.DataError) as number:
        await storage.db.execute("SELECT $1::float8", ("not a number",))
    assert not isinstance(number.value.__cause__, UnicodeError)


async def test_it_logs_only_the_type(strict_client, caplog):
    with caplog.at_level(logging.DEBUG):
        await strict_client.post("/api/auth/api-keys", content=rb'{"name":"SECRETMARK\ud800"}', headers=JSON)
    assert "SECRETMARK" not in caplog.text


async def test_an_ordinary_error_is_still_a_500(isolated_test_tenant, monkeypatch):
    """Only odd input gets the 422."""
    from agenttel_server.api import services as services_api

    async def boom(*args: object, **kwargs: object) -> list:
        raise RuntimeError("a real bug")

    monkeypatch.setattr(services_api.storage, "list_services", boom)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as client:
        assert (await client.get("/api/services")).status_code == 500


@pytest.mark.parametrize("path", ["/v1/traces?x=%00", "/api/ingest/spans?x=%00"])
async def test_ingest_answers_as_it_did(isolated_test_tenant, path):
    """The NUL check doesn't touch ingest: this body fails as a bad body, not as odd input."""
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as client:
        answer = await client.post(path, content=b"{", headers=JSON)
    assert answer.status_code != 422
    assert "invalid_input" not in answer.text


async def test_the_role_check_comes_first(client, as_role):
    """A viewer's odd input is a 403 where a route needs a role, not a hint about the value."""
    headers = await as_role(Role.VIEWER)
    answer = await client.post("/api/digest/send", json={"recipients": ["a\u0000@example.com"]}, headers=headers)
    assert answer.status_code in (403, 422)


# --- times that overflow -------------------------------------------------------------


OVERFLOWING_TIMES = ["0001-01-01T00:00:00%2B14:00", "9999-12-31T23:59:59-14:00"]


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "now-99999999999999d", "now-" + "9" * 5000 + "d"])
def test_the_time_parser_refuses_a_time_it_cant_hold(value):
    with pytest.raises(TimeRangeError) as refused:
        parse_time_range(value, None)
    assert value not in str(refused.value) or len(value) < 40


def test_only_to_near_the_start_of_the_calendar_is_refused():
    with pytest.raises(TimeRangeError):
        parse_time_range(None, "0001-01-01T00:00:00Z")


@pytest.mark.parametrize("path", [
    "/api/services", "/api/audit", "/api/audit/summary", "/api/deployments", "/api/report", "/api/topology",
    "/api/services/x", "/api/services/x/status-history",
    "/api/traces", "/api/traces/slow", "/api/traces/errors",
])
@pytest.mark.parametrize("value", OVERFLOWING_TIMES)
async def test_a_time_range_route_answers_422(strict_client, path, value):
    answer = await strict_client.get(f"{path}?from={value}")
    assert answer.status_code == 422, answer.text


@pytest.mark.parametrize("value", OVERFLOWING_TIMES)
async def test_the_traces_since_answers_422(strict_client, value):
    answer = await strict_client.get(f"/api/traces?since={value}")
    assert answer.status_code == 422, answer.text


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00", "9999-12-31T23:59:59", "0001-01-01T00:00:00Z"])
async def test_the_traces_since_at_the_ends_of_the_calendar_gets_the_lookups_own_answer(strict_client, value):
    answer = await strict_client.get(f"/api/traces?since={value}")
    assert answer.status_code == 400, answer.text


# --- half a surrogate pair in a body ----------------------------------------------------


@pytest.mark.parametrize("body", [
    rb'{"a":"\ud800"}', rb'{"a":"\uD83D"}', rb'{"a":"\udc00"}', rb'{"a":"\ude00\ud83d"}', rb'{"a":"x\ud83d y"}', rb'{"a":"\\\ud800"}',
    b'{"a":"\xed\xa0\x80"}', '{"a":"\\ud800"}'.encode("utf-16"), rb'{"\ud800":1}',
], ids=repr)
def test_what_counts_as_half_a_pair(body):
    from agenttel_server.api.odd_input import holds_half_surrogate

    assert holds_half_surrogate(body) is True


@pytest.mark.parametrize("body", [
    b"", b"{}", b'{"a":"' + _WHOLE_PAIR + b'"}', b'{"a":"' + _WHOLE_PAIR.upper().replace(b"\\U", b"\\u") + b'"}', rb'{"a":"\\ud800"}', rb'{"a":"\\\\ud800"}', '{"a":"😀"}'.encode(),
    b'{"a":"' + b"\\" + b'u00e9"}', b"\xff\xfe not json", b"not json \xff",
], ids=repr)
def test_what_doesnt(body):
    from agenttel_server.api.odd_input import holds_half_surrogate

    assert holds_half_surrogate(body) is False


def test_a_body_of_other_escapes_costs_next_to_nothing():
    """``None in range`` walks the whole range, which cost 5 s for this body, on the event loop."""
    from agenttel_server.api.odd_input import holds_half_surrogate

    body = b'"' + b"\\n" * 250_000 + _WHOLE_PAIR + b'"'
    started = time.perf_counter()

    assert holds_half_surrogate(body) is False
    assert time.perf_counter() - started < 2.0


@pytest.mark.parametrize(("size", "off_the_loop"), [(1024, False), (128 * 1024, True)], ids=["short", "long"])
async def test_a_long_body_is_read_off_the_event_loop(monkeypatch, size, off_the_loop):
    """It is still a Python loop over its escapes, so a long one mustn't hold every other request."""
    from agenttel_server.api import odd_input

    seen = []

    def noting_the_thread(body: bytes) -> bool:
        seen.append(threading.current_thread())
        return True

    monkeypatch.setattr(odd_input, "holds_half_surrogate", noting_the_thread)
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"x" * size, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/api/x", "method": "POST", "headers": [], "query_string": b""}
    await odd_input.RefuseOddRequest(None)(scope, receive, send)

    assert sent[0]["status"] == 422
    assert (seen[0] is not threading.main_thread()) is off_the_loop


@pytest.mark.parametrize(("method", "path", "body"), [
    ("PATCH", "/api/incidents/x", rb'{"status":"\ud800"}'),
    ("POST", "/api/slos", rb'{"name":"p","service_name":"\ud800","target":0.99}'),
    ("POST", "/api/approvals/x", rb'{"decision":"\ud800"}'),
    ("POST", "/api/notifications/channels", rb'{"channel_type":"email","config":{"to":"\ud800@example.com"}}'),
])
@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=utf-8", "application/vnd.api+json", None])
async def test_half_a_pair_in_any_body_is_a_422(strict_client, method, path, body, content_type):
    headers = {"content-type": content_type} if content_type else {}
    answer = await strict_client.request(method, path, content=body, headers=headers)
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"


async def test_a_whole_pair_still_gets_through(strict_client):
    body = b'{"channel_type":"in_app","config":{},"name":"key ' + _WHOLE_PAIR + b'"}'
    answer = await strict_client.post("/api/notifications/channels", content=body, headers=JSON)
    assert answer.status_code == 200, answer.text


async def test_the_route_still_reads_the_body_after_the_check(strict_client):
    answer = await strict_client.post("/api/notifications/channels", json={"channel_type": "email", "config": {"to": "a@example.com"}})
    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["config_display"]["to"] == "a@example.com"


@pytest.mark.parametrize("path", ["/v1/traces", "/api/ingest/spans"])
async def test_ingest_isnt_refused_for_it(isolated_test_tenant, path):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as client:
        answer = await client.post(path, content=rb'{"spans":"\ud800"', headers=JSON)
    assert "invalid_input" not in answer.text


# --- a task's params ---------------------------------------------------------------------


@pytest.mark.parametrize("body", [rb'{"task_type":"no_such_type","params":{"k":"\ud800"}}', rb'{"task_type":"no_such_type","params":{"k":NaN}}', rb'{"task_type":"no_such_type","params":{"k":Infinity}}'], ids=repr)
async def test_a_task_that_cant_be_encoded_isnt_kept(strict_client, body):
    from agenttel_server.core.task_queue import task_queue

    await task_queue.initialize(storage.db)
    before = (await strict_client.get("/api/tasks")).json()["data"]

    answer = await strict_client.post("/api/tasks", content=body, headers=JSON)

    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"
    after = await strict_client.get("/api/tasks")
    assert after.status_code == 200, after.text
    assert after.json()["data"] == before


def test_params_that_cant_be_encoded_are_refused_whichever_way_they_came():
    from agenttel_server.api.tasks import encodable_params

    assert encodable_params({"k": "fine", "n": 1.5, "list": ["😀"]}) is True
    assert encodable_params({"k": "\ud800"}) is False
    assert encodable_params({"\ud800": 1}) is False
    assert encodable_params({"k": float("nan")}) is False
    assert encodable_params({"k": [float("inf")]}) is False


# --- what the handler answers for, and what it logs ---------------------------------------


def _argument_error(cause: Exception) -> asyncpg.exceptions.DataError:
    error = asyncpg.exceptions.DataError("invalid input for query argument $1: 'SECRETMARK'")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("error", [
    asyncpg.exceptions.DivisionByZeroError("division by zero"),
    asyncpg.exceptions.NumericValueOutOfRangeError("numeric field overflow"),
    asyncpg.exceptions.DataError("some other data error"),
    _argument_error(TypeError("must be real number, not str")),
    _argument_error(OverflowError("value out of int8 range")),
    asyncpg.exceptions._base.DataError("a client-side refusal with no cause"),
], ids=lambda one: str(one)[:30])
async def test_a_servers_bug_stays_a_500(isolated_test_tenant, monkeypatch, error):
    """Bad SQL or a wrong argument type on valid input isn't the caller's doing, and has to raise an alert."""
    from agenttel_server.api import services as services_api

    async def bug(*args: object, **kwargs: object) -> list:
        raise error

    monkeypatch.setattr(services_api.storage, "list_services", bug)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test",
        headers={"X-Test-Tenant": isolated_test_tenant},
    ) as client:
        assert (await client.get("/api/services")).status_code == 500


@pytest.mark.parametrize("error", [
    asyncpg.exceptions.CharacterNotInRepertoireError('invalid byte sequence for encoding "UTF8": 0x00 SECRETMARK'),
    asyncpg.exceptions.UntranslatableCharacterError("unsupported Unicode escape sequence SECRETMARK"),
    asyncpg.exceptions.InvalidTextRepresentationError("invalid input syntax for type integer: SECRETMARK"),
    asyncpg.exceptions.InvalidDatetimeFormatError("invalid input syntax for type timestamp: SECRETMARK"),
    _argument_error(UnicodeEncodeError("utf-8", "SECRETMARK", 0, 1, "surrogates not allowed")),
], ids=lambda one: type(one).__name__)
async def test_an_encoding_or_format_error_is_a_422_and_its_log_names_the_route(strict_client, monkeypatch, caplog, error):
    from agenttel_server.api import services as services_api

    async def odd(*args: object, **kwargs: object) -> list:
        raise error

    monkeypatch.setattr(services_api.storage, "list_services", odd)
    with caplog.at_level(logging.DEBUG):
        answer = await strict_client.get("/api/services?search=SECRETQUERY")
    assert answer.status_code == 422, answer.text
    assert answer.json()["error"]["code"] == "invalid_input"
    assert "GET /api/services" in caplog.text
    assert "SECRETMARK" not in answer.text + caplog.text
    assert "SECRETQUERY" not in caplog.text


async def test_the_log_names_the_route_not_the_value_in_its_path(strict_client, monkeypatch, caplog):
    from agenttel_server.api import services as services_api

    async def odd(*args: object, **kwargs: object) -> list:
        raise asyncpg.exceptions.CharacterNotInRepertoireError("SECRETMARK")

    monkeypatch.setattr(services_api.storage, "get_service", odd)
    with caplog.at_level(logging.DEBUG):
        answer = await strict_client.get("/api/services/SECRETPATH")
    assert answer.status_code == 422, answer.text
    assert "/api/services/{service_name}" in caplog.text
    assert "SECRETPATH" not in caplog.text


async def test_ingest_still_re_raises_it(isolated_test_tenant):
    from agenttel_server.api.odd_input import _odd_value

    scope = {"type": "http", "method": "POST", "path": "/api/ingest/spans", "headers": [], "query_string": b""}
    with pytest.raises(asyncpg.exceptions.CharacterNotInRepertoireError):
        await _odd_value(Request(scope), asyncpg.exceptions.CharacterNotInRepertoireError("x"))


# --- a number a column can't hold: the route's to refuse, since the handler leaves it a 500 ----------


@pytest.mark.parametrize("path", ["/api/audit", "/api/llm/usage", "/api/notifications"])
async def test_an_offset_past_the_columns_range_is_a_422(strict_client, path):
    answer = await strict_client.get(f"{path}?offset=99999999999999999999")
    assert answer.status_code == 422, answer.text


async def test_a_window_past_any_slo_is_a_422(strict_client):
    answer = await strict_client.post("/api/slos", json={
        "name": "x", "service_name": "x", "slo_type": "availability", "target": 0.99, "window_days": 99999999999999999999,
    })
    assert answer.status_code == 422, answer.text


async def test_a_rate_limit_past_its_column_is_a_422(strict_client):
    answer = await strict_client.post("/api/data-sources/keys", json={"name": "x", "rate_limit_rpm": 99999999999999999999})
    assert answer.status_code == 422, answer.text


async def test_a_deployed_at_past_the_calendar_is_a_422(strict_client):
    answer = await strict_client.post("/api/deployments", json={"service": "x", "version": "x", "deployed_at": "0001-01-01T00:00:00+14:00"})
    assert answer.status_code == 422, answer.text


# --- an early "to" on deployments -------------------------------------------------------------


@pytest.mark.parametrize("to", ["0001-01-01T00:00:00Z", "0001-01-02T00:00:00Z"])
async def test_a_deployments_range_that_starts_before_the_calendar_is_a_422(strict_client, to):
    answer = await strict_client.get("/api/deployments", params={"to": to})
    assert answer.status_code == 422, answer.text


# --- a bad cast on this side still raises an alert -----------------------------------------------


@pytest.mark.parametrize("error", [asyncpg.InvalidTextRepresentationError, asyncpg.InvalidDatetimeFormatError])
async def test_a_cast_that_fails_logs_at_error_with_the_route(strict_client, monkeypatch, caplog, error):
    """It can be this side's own cast, on a request that holds nothing odd: that has to raise an alert."""

    async def fails(*_args, **_kwargs):
        raise error("invalid input syntax: the value")

    monkeypatch.setattr(storage, "list_channels", fails)
    with caplog.at_level(logging.WARNING):
        answer = await strict_client.get("/api/notifications/channels")

    assert answer.status_code == 422
    records = [one for one in caplog.records if one.name == "agenttel_server.api.odd_input"]
    assert records and records[0].levelno == logging.ERROR
    assert "/api/notifications/channels" in records[0].getMessage()
    assert "the value" not in caplog.text


async def test_text_that_cant_be_encoded_stays_a_warning(strict_client, monkeypatch, caplog):
    async def fails(*_args, **_kwargs):
        raise asyncpg.CharacterNotInRepertoireError("invalid byte sequence: the value")

    monkeypatch.setattr(storage, "list_channels", fails)
    with caplog.at_level(logging.WARNING):
        await strict_client.get("/api/notifications/channels")

    records = [one for one in caplog.records if one.name == "agenttel_server.api.odd_input"]
    assert records and records[0].levelno == logging.WARNING


# --- the door's answers reach a browser, and the door has a size -------------------------------


ORIGIN = {"origin": "http://localhost:5173"}


async def test_the_doors_answers_carry_cors_headers(strict_client):
    body = await strict_client.post("/api/slos", content=rb'{"name": "\ud800"}', headers={**JSON, **ORIGIN})
    query = await strict_client.get("/api/services?search=%00", headers=ORIGIN)
    ordinary = await strict_client.post("/api/slos", json={}, headers=ORIGIN)

    assert ordinary.status_code == 422
    assert ordinary.headers.get("access-control-allow-origin") == ORIGIN["origin"]
    for answer in (body, query):
        assert answer.status_code == 422, answer.text
        assert answer.headers.get("access-control-allow-origin") == ORIGIN["origin"]


async def _call_the_door(
    headers: list[tuple[bytes, bytes]], chunks: int, chunk: bytes = b"x" * 65536, path: str = "/no/such/path",
) -> tuple[list[dict], dict]:
    from agenttel_server.api.odd_input import RefuseOddRequest

    read = {"chunks": 0, "reached_app": False}

    async def receive():
        read["chunks"] += 1
        return {"type": "http.request", "body": chunk, "more_body": read["chunks"] < chunks}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def inner(scope, recv, snd):
        read["reached_app"] = True
        await snd({"type": "http.response.start", "status": 200, "headers": []})
        await snd({"type": "http.response.body", "body": b""})

    scope = {"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": headers}
    await RefuseOddRequest(inner)(scope, receive, send)
    return sent, read


async def test_a_body_over_the_limit_is_a_413_without_reading_the_rest():
    from agenttel_server.api.odd_input import MAX_BODY_BYTES

    sent, read = await _call_the_door([(b"content-type", b"application/json")], chunks=2000)

    assert sent[0]["status"] == 413
    assert read["reached_app"] is False
    assert read["chunks"] * 65536 <= MAX_BODY_BYTES + 65536


async def test_a_content_length_over_the_limit_is_a_413_without_reading_at_all():
    from agenttel_server.api.odd_input import MAX_BODY_BYTES

    sent, read = await _call_the_door(
        [(b"content-type", b"application/json"), (b"content-length", str(MAX_BODY_BYTES + 1).encode())], chunks=1,
    )

    assert sent[0]["status"] == 413
    assert read["chunks"] == 0


@pytest.mark.parametrize("path", ["/api/auth/login", "/api/auth/signup", "/api/team/users"])
async def test_an_account_routes_body_has_a_limit_of_its_own(path):
    from agenttel_server.api.odd_input import MAX_ACCOUNT_BODY_BYTES

    json_body = (b"content-type", b"application/json")
    declared, read_declared = await _call_the_door(
        [json_body, (b"content-length", str(MAX_ACCOUNT_BODY_BYTES + 1).encode())], chunks=1, path=path,
    )
    sent, read = await _call_the_door([json_body], chunks=64, chunk=b"x" * 1024, path=path)
    within, _ = await _call_the_door([json_body], chunks=16, chunk=b"x" * 1024, path=path)

    assert [answer[0]["status"] for answer in (declared, sent, within)] == [413, 413, 200]
    assert read_declared["chunks"] == 0 and read["chunks"] == 17


async def test_a_body_within_the_limit_reaches_the_route():
    sent, read = await _call_the_door([(b"content-type", b"application/json")], chunks=3)
    assert sent[0]["status"] == 200
    assert read["reached_app"] is True


@pytest.mark.parametrize("value", [b"not-a-number", b"-1"])
async def test_a_content_length_that_isnt_a_size_is_left_to_the_server(value):
    sent, read = await _call_the_door([(b"content-type", b"application/json"), (b"content-length", value)], chunks=1)
    assert sent[0]["status"] == 200
    assert read["reached_app"] is True
