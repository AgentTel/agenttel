"""The storage proxy forwards attribute writes and deletes to the backend.

pytest 9.2's monkeypatch undoes a patch by deleting the attribute it set. The proxy
forwarded sets but not deletes, so every test that patched ``storage`` failed at
teardown ("'StorageProxy' object has no attribute ...").
"""

from __future__ import annotations

import pytest

from agenttel_server.platform.storage import StorageProxy


class _Backend:
    async def list_services(self) -> list[str]:
        return ["real"]


async def test_a_value_set_through_the_proxy_lives_on_the_backend_and_deletes_there():
    backend = _Backend()
    proxy = StorageProxy(backend)

    async def patched() -> list[str]:
        return ["patched"]

    proxy.list_services = patched
    assert await proxy.list_services() == ["patched"]
    assert "list_services" in vars(backend)

    del proxy.list_services
    assert await proxy.list_services() == ["real"]  # the class method again
    assert "list_services" not in vars(backend)


async def test_monkeypatch_through_the_proxy_undoes_cleanly():
    backend = _Backend()
    proxy = StorageProxy(backend)

    async def patched() -> list[str]:
        return ["patched"]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proxy, "list_services", patched)
        assert await proxy.list_services() == ["patched"]
    assert await proxy.list_services() == ["real"]
    assert "list_services" not in vars(backend)
