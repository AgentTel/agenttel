"""A plugin's budget maths read an SLO's objective, never its target, which is milliseconds for a latency SLO.
Every plugin this server has is checked in tests/test_slo_definition_guard.py; here, the check on the fake one."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.telemetry_store.conformance import fake_plugin, fake_plugin_on_target
from tests.telemetry_store.conformance.plugins import load_fake
from tests.test_slo_definition_guard import target_in_maths


def _on_a_target(module) -> list[str]:
    source = Path(module.__file__).read_text()
    return [source.splitlines()[line - 1].strip() for line in target_in_maths(ast.parse(source))]


def test_the_good_plugin_does_its_maths_on_the_objective():
    assert _on_a_target(fake_plugin) == []


def test_a_plugin_that_does_its_maths_on_a_target_is_caught(monkeypatch):
    assert len(load_fake(monkeypatch, module=fake_plugin_on_target.__name__).agents) == 1  # it loads, and runs, as any does
    assert _on_a_target(fake_plugin_on_target) == [
        'return {"sli": None if bad is None else 1 - bad, "burn_rate": burn_rate(counts, slo.target)}',
    ]
