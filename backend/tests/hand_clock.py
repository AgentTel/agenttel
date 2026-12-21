"""Time a test moves by hand, for code that waits: a clock that stands still, and sleeps that only say how long."""

from __future__ import annotations

import asyncio
from types import ModuleType, SimpleNamespace

import pytest


class HandClock:
    """Seconds that pass only when the test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def hand_clock(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> HandClock:
    """Give ``module`` this clock for its ``time.monotonic``. Only that module: asyncio needs the real one."""
    clock = HandClock()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock))
    return clock


def recorded_sleeps(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> list[float]:
    """The delays ``module`` passes to ``asyncio.sleep``, in order, none of them waited for. The rest of its
    asyncio stays real."""
    delays: list[float] = []

    async def sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": sleep}))
    return delays
