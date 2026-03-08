"""Platform storage package.

Re-exports the Storage class and singleton for backward compatibility.
Provides a factory for creating the appropriate backend.

Uses a StorageProxy so that ``from app.data.storage import storage``
always delegates to the *current* backend — even after swapping from
SQLite to PostgreSQL at startup.
"""

from __future__ import annotations

from typing import Any, Union

from app.platform.storage.base import StorageBackend
from app.platform.storage.sqlite import Storage
from app.platform.storage.sqlite import storage as _sqlite_storage


class StorageProxy:
    """Transparent proxy that delegates to the active storage backend.

    When code does ``from app.data.storage import storage``, it gets
    this proxy.  The lifespan can later call ``storage.set_backend(pg)``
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

    def __repr__(self) -> str:
        backend = object.__getattribute__(self, "_backend")
        return f"StorageProxy(backend={type(backend).__name__})"


# Module-level proxy — all imports get this single instance
storage: Any = StorageProxy(_sqlite_storage)

__all__ = ["Storage", "StorageBackend", "StorageProxy", "create_storage", "storage"]


def create_storage() -> Union[Storage, StorageBackend]:
    """Create a storage backend based on configuration.

    Returns PostgresStorage when STORAGE_BACKEND=postgres,
    otherwise falls back to SQLite.
    """
    from app.config import settings

    if settings.storage_backend == "postgres":
        from app.platform.storage.postgres import PostgresStorage

        # Strip SQLAlchemy-style prefix if present
        db_url = settings.database_url
        if db_url.startswith("sqlite"):
            # Misconfigured — using postgres backend but sqlite URL
            raise RuntimeError(
                "STORAGE_BACKEND=postgres but DATABASE_URL is SQLite. "
                "Set DATABASE_URL=postgresql://user:pass@host:5432/dbname"
            )
        return PostgresStorage(
            db_url,
            min_size=settings.db_pool_min_size,
            max_size=settings.db_pool_max_size,
        )

    return _sqlite_storage
