"""A salted SHA-256 hash from before bcrypt (salt:hex) is compared in constant time.

Hashes written since March 2026 are bcrypt; an account older than that can still hold one of these.
"""

from __future__ import annotations

import hashlib

from agenttel_server.auth import jwt as jwt_module
from agenttel_server.auth.jwt import JWTManager

LEGACY = "salt1:" + hashlib.sha256(b"salt1old-password").hexdigest()


def test_a_legacy_hash_still_checks():
    assert JWTManager.verify_password("old-password", LEGACY)
    assert not JWTManager.verify_password("wrong", LEGACY)


def test_a_legacy_hash_is_compared_in_constant_time(monkeypatch):
    compared: list[tuple[str, str]] = []
    real = jwt_module.hmac.compare_digest

    def spy(a, b):
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(jwt_module.hmac, "compare_digest", spy)
    assert not JWTManager.verify_password("wrong", LEGACY)
    assert len(compared) == 1
