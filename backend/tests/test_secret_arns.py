"""A setting given as a secret-store ARN holds the secret it names, or startup stops.

A secret that couldn't be read used to leave the ARN's own text as the value, so a JWT_SECRET_KEY
given as an ARN signed logins with a string that sits in the config. Answers come from the real
client library with its HTTP send replaced, or from a stand-in client that raises, so nothing here
leaves the machine.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import traceback
from pathlib import Path

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import EndpointConnectionError, NoCredentialsError
from pydantic import ValidationError

from agenttel_server.config import Settings, resolve_aws_secret

# The settings that take a secret-store ARN, as the configuration guide lists them.
SECRET_SETTINGS = ("database_url", "redis_url", "clickhouse_admin_password", "llm_api_key", "jwt_secret_key")
ACCOUNT = "123456789012"
NAME = "agenttel/jwt-AbCdEf"
ARN = f"arn:aws:secretsmanager:eu-west-1:{ACCOUNT}:secret:{NAME}"
SECRET = "the-real-jwt-secret-0123456789abcdef"
OTHER_SECRET = "sk-another-setting-must-not-appear"
# What the store says on a refusal, with the caller's own ARN in it: never repeated.
STORE_SAYS = f"User: arn:aws:sts::{ACCOUNT}:assumed-role/agenttel/i-0abc is not authorized"
LAST_LINE = "Startup stops rather than use an ARN as the value."


class _Body:
    def __init__(self, data: bytes):
        self.data = data

    def stream(self, **_):
        yield self.data


class _Raising:
    """A client whose every call raises, as the library does with no credentials or no route."""

    def __init__(self, error: Exception):
        self.error = error

    def get_secret_value(self, **_):
        raise self.error


@pytest.fixture
def store(monkeypatch, tmp_path):
    """``store(reply)`` makes the next client answer ``reply``: (status, JSON body) or an exception.

    Returns the (service, region, SecretId) of each request. A (status, body) reply goes through the
    real client, signing and parsing included, with only the HTTP send replaced.
    """
    for name in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                 "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    asked: list[tuple] = []

    def answer(reply):
        def client(service, region_name=None, **kwargs):
            if isinstance(reply, Exception):
                asked.append((service, region_name, None))
                return _Raising(reply)
            status, body = reply
            session = boto3.session.Session(aws_access_key_id="testing", aws_secret_access_key="testing")
            real = session.client(service, region_name=region_name, **kwargs)

            def send(request, **_):
                asked.append((service, region_name, json.loads(request.body)["SecretId"]))
                return AWSResponse(request.url, status, {}, _Body(json.dumps(body).encode()))

            real.meta.events.register("before-send", send)
            return real

        monkeypatch.setattr(boto3, "client", client)
        return asked

    return answer


def _shown(err: pytest.ExceptionInfo, caplog) -> str:
    """Everything a failed start prints: the error, its traceback and chain, and the logs."""
    return str(err.value) + "".join(traceback.format_exception(err.value)) + caplog.text


# --- Values that aren't a secret-store ARN ------------------------------------


# Each at least 32 bytes, as a JWT_SECRET_KEY must be.
@pytest.mark.parametrize("value", [
    "",
    "plain-operator-secret-of-32-bytes",
    "postgresql://agenttel:pw@db:5432/agenttel",
    "arn:aws:s3:::a-bucket-with-a-longer-name",
    f"prefix-{ARN}",
    '"plain-operator-secret-of-32-bytes"',
    f'"prefix-{ARN}"',
])
def test_a_value_that_isnt_a_secret_arn_is_left_as_it_is(value, monkeypatch):
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("the store was asked"))
    assert resolve_aws_secret(value) == value
    settings = Settings(_env_file=None, **{name: value for name in SECRET_SETTINGS})
    assert {name: getattr(settings, name) for name in SECRET_SETTINGS} == dict.fromkeys(SECRET_SETTINGS, value)


# --- A secret that can be read ------------------------------------------------


def test_a_readable_secret_is_the_value_and_never_logged(store, caplog):
    caplog.set_level(logging.DEBUG)
    asked = store((200, {"ARN": ARN, "Name": NAME, "SecretString": SECRET}))

    settings = Settings(_env_file=None, jwt_secret_key=ARN)

    assert settings.jwt_secret_key == SECRET
    assert asked == [("secretsmanager", "eu-west-1", ARN)]
    # The library logs every response body at DEBUG; this one is the secret.
    assert SECRET not in caplog.text
    assert "Read JWT_SECRET_KEY from the secret its ARN names (agenttel/jwt-AbCdEf)" in caplog.text


CN_ARN = f"arn:aws-cn:secretsmanager:cn-north-1:{ACCOUNT}:secret:{NAME}"
GOV_ARN = f"arn:aws-us-gov:secretsmanager:us-gov-west-1:{ACCOUNT}:secret:{NAME}"


@pytest.mark.parametrize("given, region, arn", [
    pytest.param(f"  {ARN}\n", "eu-west-1", ARN, id="spaces"),
    # A compose environment list entry, - JWT_SECRET_KEY="arn:...", keeps its quotes.
    pytest.param(f'"{ARN}"', "eu-west-1", ARN, id="double-quotes"),
    pytest.param(f"'{ARN}'", "eu-west-1", ARN, id="single-quotes"),
    pytest.param(f' " {ARN} "\n', "eu-west-1", ARN, id="spaces-and-quotes"),
    pytest.param(CN_ARN, "cn-north-1", CN_ARN, id="aws-cn"),
    pytest.param(GOV_ARN, "us-gov-west-1", GOV_ARN, id="aws-us-gov"),
])
def test_an_arn_with_spaces_or_quotes_round_it_or_in_another_partition_is_read(given, region, arn, store):
    asked = store((200, {"Name": NAME, "SecretString": SECRET}))
    assert Settings(_env_file=None, jwt_secret_key=given).jwt_secret_key == SECRET
    assert asked == [("secretsmanager", region, arn)]


def test_each_secret_setting_reads_its_arn(store):
    store((200, {"Name": NAME, "SecretString": SECRET}))
    settings = Settings(_env_file=None, **dict.fromkeys(SECRET_SETTINGS, ARN))
    assert [getattr(settings, name) for name in SECRET_SETTINGS] == [SECRET] * len(SECRET_SETTINGS)


# --- A secret that can't be read stops startup --------------------------------


def _store_error(code: str) -> tuple[int, dict]:
    return 400, {"__type": code, "Message": STORE_SAYS}


@pytest.mark.parametrize("reply, reason", [
    pytest.param(NoCredentialsError(), "no credentials were found to read it with", id="no-credentials"),
    pytest.param(_store_error("ResourceNotFoundException"), "there's no such secret in that region", id="not-found"),
    pytest.param(_store_error("AccessDeniedException"), "access was denied", id="access-denied"),
    pytest.param(_store_error("DecryptionFailure"), "the store answered DecryptionFailure", id="other-store-error"),
    pytest.param(_store_error("not a code at all"), "the store answered with an error", id="code-thats-not-a-code"),
    pytest.param(EndpointConnectionError(endpoint_url="https://store.invalid"),
                 "the request failed (EndpointConnectionError)", id="unreachable"),
    pytest.param((200, {"Name": NAME, "SecretString": ""}), "it's empty", id="empty"),
    pytest.param((200, {"Name": NAME, "SecretString": " \n"}), "it's empty", id="blank"),
    pytest.param((200, {"Name": NAME, "SecretBinary": base64.b64encode(SECRET.encode()).decode()}),
                 "it's a binary secret, and a setting takes text", id="binary"),
])
def test_a_secret_that_cant_be_read_stops_startup_with_the_reason(reply, reason, store, caplog):
    caplog.set_level(logging.DEBUG)
    store(reply)

    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, jwt_secret_key=ARN, llm_api_key=OTHER_SECRET)

    assert f"Can't read the secret JWT_SECRET_KEY names ({NAME}): {reason}.\n{LAST_LINE}" in str(err.value)
    shown = _shown(err, caplog)
    for secret in (SECRET, base64.b64encode(SECRET.encode()).decode(), OTHER_SECRET):
        assert secret not in shown
    # The error names the secret, not the account in its ARN or what the store said.
    error = str(err.value) + "".join(traceback.format_exception(err.value))
    assert ACCOUNT not in error
    assert "not authorized" not in error


def test_no_client_library_stops_startup(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, jwt_secret_key=ARN, llm_api_key=OTHER_SECRET)
    assert f"Can't read the secret JWT_SECRET_KEY names ({NAME}): boto3 isn't installed (pip install boto3)." in str(err.value)
    assert ARN not in _shown(err, caplog) and OTHER_SECRET not in _shown(err, caplog)


@pytest.mark.parametrize("given", [
    "arn:aws:secretsmanager:eu-west-1",
    f"arn:aws:secretsmanager:eu-west-1:{ACCOUNT}:secret:",
    f"arn:aws:secretsmanager::{ACCOUNT}:secret:{NAME}",
    f"arn:aws:secretsmanager:eu-west-1:{ACCOUNT}:other:{NAME}",
    # A quote that isn't one of a pair round it.
    f'"{ARN}',
    f'"  {ARN}',
    f"{ARN}'",
    f"\"{ARN}'",
])
def test_a_broken_arn_stops_startup_without_asking_the_store(given, monkeypatch, caplog):
    monkeypatch.setattr(boto3, "client", lambda *a, **k: pytest.fail("the store was asked"))
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, jwt_secret_key=given)
    assert "JWT_SECRET_KEY starts like a Secrets Manager ARN but isn't a whole one" in str(err.value)
    assert ACCOUNT not in _shown(err, caplog)


def test_every_unreadable_setting_is_named_at_once(store):
    store(_store_error("ResourceNotFoundException"))
    with pytest.raises(ValidationError) as err:
        Settings(_env_file=None, llm_api_key=ARN, jwt_secret_key=ARN)
    lines = str(err.value).splitlines()
    assert any("Can't read the secret LLM_API_KEY names" in line for line in lines)
    assert any("Can't read the secret JWT_SECRET_KEY names" in line for line in lines)


def test_the_error_is_a_value_error_naming_the_setting():
    with pytest.raises(ValueError, match="^REDIS_URL starts like"):
        resolve_aws_secret("arn:aws:secretsmanager:eu-west-1", "REDIS_URL")


def test_a_process_whose_secret_cant_be_read_doesnt_start(tmp_path):
    """Importing the settings is how every process starts: the server, ingest, the CLI, migrations."""
    backend = Path(__file__).resolve().parents[1]
    env = {
        **os.environ,
        "JWT_SECRET_KEY": ARN,
        "LLM_API_KEY": OTHER_SECRET,
        "PYTHONPATH": os.pathsep.join(filter(None, [str(backend), os.environ.get("PYTHONPATH")])),
    }
    code = "import sys; sys.modules['boto3'] = None; import agenttel_server.config"
    result = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode != 0
    assert f"Can't read the secret JWT_SECRET_KEY names ({NAME}): boto3 isn't installed" in result.stderr
    assert LAST_LINE in result.stderr
    for leak in (ACCOUNT, OTHER_SECRET):
        assert leak not in result.stdout + result.stderr
