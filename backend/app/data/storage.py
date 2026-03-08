"""Backward-compatible shim.

All storage implementation now lives in ``app.platform.storage``.
This module re-exports the StorageProxy singleton so that existing imports like
``from app.data.storage import storage`` always use the current backend.
"""

from app.platform.storage import Storage, StorageBackend, storage

__all__ = ["Storage", "StorageBackend", "storage"]
