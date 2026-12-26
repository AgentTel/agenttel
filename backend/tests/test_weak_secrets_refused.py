"""A JWT_SECRET_KEY or DEFAULT_ADMIN_PASSWORD the operator sets must be strong enough, or the backend
won't start. Left empty, each is generated, as before.

A short JWT secret can be found offline from one login token, which then forges any user's; the same
secret also derives the key that encrypts the saved LLM key. The first admin is always "admin", so a
weak password on it is the first thing guessed.
"""

from __future__ import annotations

import pytest

from agenttel_server.config import MIN_ADMIN_PASSWORD_LENGTH, MIN_JWT_SECRET_BYTES, Settings


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_empty_secrets_are_generated_as_before():
    built = _settings(jwt_secret_key="", default_admin_password="")
    assert built.jwt_secret_key == "" and built.default_admin_password == ""


@pytest.mark.parametrize("secret", ["secret", "x" * (MIN_JWT_SECRET_BYTES - 1), "   ", " " * 40])
def test_a_short_or_blank_jwt_secret_is_refused(secret):
    with pytest.raises(ValueError, match="JWT_SECRET_KEY") as refused:
        _settings(jwt_secret_key=secret)
    message = str(refused.value)
    assert f"{MIN_JWT_SECRET_BYTES}" in message and "openssl rand -hex 32" in message
    assert secret.strip() == "" or secret not in message  # the value itself isn't printed


def test_a_long_enough_jwt_secret_is_used():
    secret = "k" * (MIN_JWT_SECRET_BYTES + 8)
    assert _settings(jwt_secret_key=secret).jwt_secret_key == secret


@pytest.mark.parametrize("password", [
    "short",
    "p" * (MIN_ADMIN_PASSWORD_LENGTH - 1),
    "a" * 20,  # one character, repeated
    " " * 20,
    "é" * 40,  # over bcrypt's 72 bytes
])
def test_a_weak_admin_password_is_refused(password):
    with pytest.raises(ValueError, match="DEFAULT_ADMIN_PASSWORD") as refused:
        _settings(default_admin_password=password)
    assert password.strip() == "" or password not in str(refused.value)


def test_a_strong_admin_password_is_used():
    assert _settings(default_admin_password="correct horse battery").default_admin_password == "correct horse battery"


def test_admin_is_still_refused():
    with pytest.raises(ValueError, match="DEFAULT_ADMIN_PASSWORD=admin is not allowed"):
        _settings(default_admin_password="admin")
