"""Fixtures for the conformance suite: the kit's stores and receivers, the time, and a plugin's trial."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

import pytest

from agenttel_server.agents.slo import alert_delivery
from agenttel_server.platform import approval_delivery
from agenttel_server.platform.telemetry_store.series import present
from tests.kit.receivers import receivers  # noqa: F401 - a fixture
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.conformance.plugins import FAKE, Plugin, load_fake, loaded
from tests.telemetry_store.conformance.trial import Trial


@pytest.fixture
def now() -> datetime:
    """The wall clock, read once. Nothing is pinned to it: the stores and the agents read the clock again, a moment
    on, so a case's figures may hang on the minute it runs in (traffic.so_far builds a scenario to end then)."""
    return present(None)


@pytest.fixture
def trial(receivers, client, monkeypatch) -> Iterator[Callable[[Plugin], Trial]]:  # noqa: F811
    """``trial(plugin)``: its agents registered, in place of any of the same id, until the test ends. Its turns
    are moments apart, so a channel that missed an alert is due it again at once."""
    for delivery in (alert_delivery, approval_delivery):
        monkeypatch.setattr(delivery, "_LONGEST_WAIT", timedelta(0))
    started: list[Trial] = []

    def start(plugin: Plugin) -> Trial:
        started.append(Trial(plugin, receivers, client))
        return started[-1]

    yield start
    for one in reversed(started):
        one.end()


@pytest.fixture
def plugin(request, monkeypatch) -> Plugin:
    """The plugin a case names (``EVERY_PLUGIN``)."""
    return load_fake(monkeypatch) if request.param == FAKE else loaded(request.param)


@pytest.fixture
def broken(request, monkeypatch) -> Plugin:
    """The fake plugin that breaks the rule a case names."""
    return load_fake(monkeypatch, f"register_{request.param}")
