"""Platform storage package.

Re-exports the Storage class and singleton for backward compatibility.
Provides a factory for creating the appropriate backend.
"""

from __future__ import annotations

from typing import Union

from app.platform.storage.base import StorageBackend
from app.platform.storage.sqlite import Storage, storage

__all__ = ["Storage", "StorageBackend", "create_storage", "storage"]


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

    return storage
