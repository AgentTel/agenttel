"""The latency histogram every store shares.

Durations are counted in OpenTelemetry exponential-histogram buckets at
scale 5: bucket ``i`` holds (base^i, base^(i+1)] milliseconds with
base = 2^(1/32), so each bucket is about 2.2 % wide. A percentile is the
geometric middle of the bucket where the cumulative weight reaches it, at
most ~1.1 % from the exact value (scale 4 missed the spike's 2 % bar). Buckets merge by adding counts, so any
step or window gets a true percentile, and stores that build the same
buckets (from raw spans or from rollups) return identical values.

ClickHouse computes the same index in SQL (``latency_bucket()``); the two
are checked against each other. ClickHouse persists the index, so changing
the scale needs a new rollup column and a migration.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping

SCALE = 5
BUCKETS_PER_DOUBLING = 2**SCALE  # 32
ZERO_BUCKET = -32768  # durations at or below ZERO_THRESHOLD_MS
ZERO_THRESHOLD_MS = 0.001


def bucket_index(duration_ms: float) -> int:
    """The bucket a duration falls in."""
    if duration_ms <= ZERO_THRESHOLD_MS:
        return ZERO_BUCKET
    return math.ceil(math.log2(duration_ms) * BUCKETS_PER_DOUBLING) - 1


def bucket_value(index: int) -> float:
    """The value reported for a bucket: its geometric middle."""
    if index == ZERO_BUCKET:
        return 0.0
    return 2 ** ((index + 0.5) / BUCKETS_PER_DOUBLING)


def bucket_upper(index: int) -> float:
    """A bucket's upper edge, which it holds: a duration over it is in a higher bucket, to float
    precision. 304.437 ms for the bucket holding 300 ms."""
    if index == ZERO_BUCKET:
        return ZERO_THRESHOLD_MS
    return 2 ** ((index + 1) / BUCKETS_PER_DOUBLING)


def add(buckets: dict[int, float], duration_ms: float, weight: float = 1.0) -> None:
    """Count one duration with its sampling weight."""
    index = bucket_index(duration_ms)
    buckets[index] = buckets.get(index, 0.0) + weight


def merge(parts: Iterable[Mapping[int, float]]) -> dict[int, float]:
    """One histogram from many, by adding counts."""
    merged: dict[int, float] = {}
    for part in parts:
        for index, weight in part.items():
            merged[index] = merged.get(index, 0.0) + weight
    return merged


def quantile_index(buckets: Mapping[int, float], q: float) -> int | None:
    """The bucket the ``q`` quantile (0 < q ≤ 1) of a histogram is in, or None when it's empty.
    Two quantiles are compared by this, not by their rounded values."""
    total = sum(buckets.values())
    if total <= 0:
        return None
    rank = q * total
    cumulative = 0.0
    last = ZERO_BUCKET
    for index in sorted(buckets):
        cumulative += buckets[index]
        last = index
        if cumulative >= rank:
            return index
    return last  # float rounding left the rank just above the total


def quantile(buckets: Mapping[int, float], q: float) -> float | None:
    """The ``q`` quantile (0 < q ≤ 1) of a histogram, or None when it's empty."""
    index = quantile_index(buckets, q)
    return None if index is None else bucket_value(index)


def weight_above_bucket(buckets: Mapping[int, float], limit: int) -> float:
    """The weight in buckets above bucket ``limit``."""
    return sum((weight for index, weight in buckets.items() if index > limit), 0.0)


def weight_above(buckets: Mapping[int, float], threshold_ms: float) -> float:
    """The weight slower than ``threshold_ms``, as far as buckets can tell: the bucket holding
    the threshold counts as under it, so a slow share of at most 1 - q agrees with a
    ``quantile(q)`` in that bucket or below."""
    return weight_above_bucket(buckets, bucket_index(threshold_ms))
