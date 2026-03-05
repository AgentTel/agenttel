"""Backward-compatible shim.

All storage implementation now lives in ``app.platform.storage``.
This module re-exports everything so that existing imports like
``from app.data.storage import storage`` continue to work.
"""

from app.platform.storage import Storage, StorageBackend, storage

__all__ = ["Storage", "StorageBackend", "storage"]
