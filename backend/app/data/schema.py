"""Backward-compatible shim.

Schema definitions now live in ``app.platform.storage.schema``.
This module re-exports everything so that existing imports like
``from app.data.schema import target_metadata`` continue to work.
"""

from app.platform.storage.schema import *  # noqa: F401, F403
from app.platform.storage.schema import target_metadata

__all__ = ["target_metadata"]
