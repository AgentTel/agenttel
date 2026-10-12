"""Backward-compatible shim.

All storage implementation now lives in ``agenttel_server.platform.storage``.
This module re-exports the StorageProxy singleton so that existing imports like
``from agenttel_server.data.storage import storage`` always use the current backend.
"""

from agenttel_server.platform.storage import StorageBackend, storage

__all__ = ["StorageBackend", "storage"]
