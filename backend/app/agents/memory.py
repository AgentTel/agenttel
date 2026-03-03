"""Agent memory — persistent state per agent."""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MEMORY_DIR = Path("data/agent_memory")


class AgentMemory:
    """Persistent key-value memory for a single agent.

    MVP: JSON files on disk.  Production: database-backed.
    """

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self._store: dict[str, object] = {}
        self._path = MEMORY_DIR / f"{agent_id}.json"

    async def load(self) -> None:
        if self._path.exists():
            self._store = json.loads(self._path.read_text())
            logger.debug("Loaded memory for %s (%d keys)", self.agent_id, len(self._store))

    async def save(self) -> None:
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(self._store, default=str, indent=2))

    def get(self, key: str, default: object = None) -> object:
        return self._store.get(key, default)

    async def set(self, key: str, value: object) -> None:
        self._store[key] = value
        await self.save()

    async def append_to_list(self, key: str, value: object, max_items: int = 100) -> None:
        lst = self._store.get(key, [])
        if not isinstance(lst, list):
            lst = []
        lst.append(value)
        if len(lst) > max_items:
            lst = lst[-max_items:]
        self._store[key] = lst
        await self.save()

    @property
    def all_keys(self) -> list[str]:
        return list(self._store.keys())
