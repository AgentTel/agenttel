"""Redis-backed LLM response cache.

Caches LLM responses keyed by (agent_id, data_hash) so that identical
analysis requests can be served from cache instead of calling the LLM API.

Degrades gracefully when Redis is unavailable — all operations become no-ops.
"""

from __future__ import annotations

import hashlib
import json
import logging

from agenttel_server.platform.cache import Cache

logger = logging.getLogger(__name__)

# Singleton cache instance
_cache = Cache()


def _compute_hash(data: dict) -> str:
    """Compute a SHA-256 hash of the data dict for cache keying."""
    serialized = json.dumps(data, default=str, sort_keys=True)
    return hashlib.sha256(serialized.encode()).hexdigest()


async def get_cached_response(agent_id: str, data: dict) -> str | None:
    """Look up a cached LLM response for the given agent and data.

    Returns the cached response string, or None on cache miss.
    """
    data_hash = _compute_hash(data)
    result = await _cache.get(f"llm:{agent_id}:{data_hash}")
    if result is not None:
        logger.debug("LLM response cache hit for agent %s", agent_id)
        return str(result)
    return None


async def set_cached_response(
    agent_id: str, data: dict, response: str, ttl: int = 300
) -> None:
    """Store an LLM response in the cache.

    Args:
        agent_id: The agent that made the request.
        data: The data dict sent to the LLM (used for cache key).
        response: The LLM response content string.
        ttl: Cache TTL in seconds (default 5 minutes).
    """
    data_hash = _compute_hash(data)
    await _cache.set(f"llm:{agent_id}:{data_hash}", response, ttl=ttl)
