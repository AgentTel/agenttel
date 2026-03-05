"""Platform storage package.

Re-exports the Storage class and singleton for backward compatibility.
"""

from app.platform.storage.base import StorageBackend
from app.platform.storage.sqlite import Storage, storage

__all__ = ["Storage", "StorageBackend", "storage"]
