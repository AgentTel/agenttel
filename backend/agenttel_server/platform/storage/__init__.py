"""Platform storage package.

Re-exports the StorageProxy singleton for backward compatibility.
Provides a factory for creating the PostgreSQL backend.

Uses a StorageProxy so that ``from agenttel_server.data.storage import storage``
always delegates to the *current* backend after ``set_backend()`` is called.
"""

from __future__ import annotations

from typing import Any

from agenttel_server.platform.storage.base import StorageBackend


class _UninitializedBackend:
    """Placeholder backend that raises on any attribute access.

    Ensures clear error messages if code tries to use storage before
    ``set_backend()`` is called during startup.
    """

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            "Storage not initialized — call create_storage() and set_backend() first. "
            "Set STORAGE_BACKEND=postgres and DATABASE_URL=postgresql://..."
        )


class StorageProxy:
    """Transparent proxy that delegates to the active storage backend.

    When code does ``from agenttel_server.data.storage import storage``, it gets
    this proxy.  The lifespan calls ``storage.set_backend(pg)``
    and all existing references automatically use the new backend.
    """

    def __init__(self, backend: Any) -> None:
        object.__setattr__(self, "_backend", backend)

    def set_backend(self, backend: Any) -> None:
        object.__setattr__(self, "_backend", backend)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_backend"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_backend":
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_backend"), name, value)

    def __delattr__(self, name: str) -> None:
        # The other half of __setattr__: a value set through the proxy lives on the
        # backend, so deleting it does too (pytest 9.2's monkeypatch undo deletes).
        delattr(object.__getattribute__(self, "_backend"), name)

    def __repr__(self) -> str:
        backend = object.__getattribute__(self, "_backend")
        return f"StorageProxy(backend={type(backend).__name__})"


# Module-level proxy — starts with an uninitialized stub
storage: Any = StorageProxy(_UninitializedBackend())

__all__ = ["StorageBackend", "StorageProxy", "create_storage", "storage"]


def create_storage() -> StorageBackend:
    """Create a PostgreSQL storage backend based on configuration."""
    from agenttel_server.config import settings
    from agenttel_server.platform.storage.postgres import PostgresStorage

    db_url = settings.database_url
    if db_url.startswith("sqlite"):
        raise RuntimeError(
            "DATABASE_URL is SQLite but only PostgreSQL is supported. "
            "Set DATABASE_URL=postgresql://user:pass@host:5432/dbname"
        )
    return PostgresStorage(
        db_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
    )
