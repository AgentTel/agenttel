"""Backward-compatible shim.

Schema definitions now live in ``agenttel_server.platform.storage.schema``.
This module re-exports everything so that existing imports like
``from agenttel_server.data.schema import target_metadata`` continue to work.
"""

from agenttel_server.platform.storage.schema import *  # noqa: F401, F403
from agenttel_server.platform.storage.schema import target_metadata

__all__ = ["target_metadata"]
