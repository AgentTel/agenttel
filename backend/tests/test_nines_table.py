"""The nines table gives each target's downtime per 30 days, the default SLO window, not per calendar month."""

from __future__ import annotations

import pytest

from agenttel_server.agents.slo.benchmarks import _downtime_for_target, nines_label
from agenttel_server.platform.benchmarks import NINES_TABLE


@pytest.mark.parametrize(
    ("target", "downtime"),
    [
        (0.99, "7h 12m"),
        (0.995, "3h 36m"),
        (0.999, "43m 12s"),
        (0.9995, "21m 36s"),
        (0.9999, "4m 19s"),
        (0.99999, "25s"),
    ],
)
def test_each_row_is_its_downtime_in_30_days(target: float, downtime: str) -> None:
    (row,) = [row for row in NINES_TABLE if row["target"] == target]
    assert row["downtime_month"] == downtime


@pytest.mark.parametrize("row", NINES_TABLE, ids=lambda row: row["label"])
def test_each_row_matches_the_computed_downtime(row: dict) -> None:
    """A row and a target between rows read the same: both from 30 days, rounded down."""
    assert row["downtime_month"] == _downtime_for_target(row["target"])
    assert row["pct"] == pytest.approx(row["target"] * 100)


def test_three_nines_label_reads_per_30_days() -> None:
    assert nines_label(0.999) == "3 nines (43m 12s of downtime per 30 days)"


def test_a_target_between_rows_reads_per_30_days() -> None:
    assert nines_label(0.97) == "~97.00% (21h 36m of downtime per 30 days)"
    assert nines_label(0.994) == "~99.40% (4h 19m of downtime per 30 days)"
