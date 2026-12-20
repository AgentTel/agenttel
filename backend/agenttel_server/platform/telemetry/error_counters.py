"""Per-minute error counters for the server-side error rate.

Every span adds its sampling weight to ``(total, errors)`` for its
(tenant, service, operation, minute) key, next to the p99 sketch for the same
key, so sampled traffic counts as what it stands for. ``sketch_aggregator``
flushes closed minutes to Redis with HINCRBYFLOAT, so instances sum into one hash
per key, and writes ``computed_error_rate`` = errors / total over the recent
window. Plain OpenTelemetry apps get an error rate this way; the SDK's
``agenttel.baseline.error_rate`` is no longer the only source.

Hot path: ``add()`` runs once per span, so it stays O(1). It shares the sketch
store's cardinality caps and its deduplicated warning.
"""

from __future__ import annotations

from agenttel_server.platform.telemetry.sketches import (
    PER_INSTANCE_SKETCH_CAP,
    PER_TENANT_SKETCH_CAP,
    SketchKey,
    sketch_store,
)


class ErrorCounterStore:
    """In-memory ``(total, errors)`` counters keyed like the sketches."""

    def __init__(self) -> None:
        self._counts: dict[SketchKey, list[float]] = {}  # key -> [total, errors], weighted
        self._tenant_counts: dict[str, int] = {}
        # Closed minutes taken out for a Redis write that hasn't finished yet;
        # counts_by_operation still includes them.
        self._flushing: dict[SketchKey, tuple[float, float]] = {}

    def add(
        self,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        bucket: int,
        is_error: bool,
        weight: float = 1.0,
    ) -> bool:
        """Count one span with its sampling weight. Returns False when dropped by a cardinality cap."""
        key = SketchKey(tenant_id, service_name, operation_name, bucket)
        counts = self._counts.get(key)
        if counts is None:
            if self._tenant_counts.get(tenant_id, 0) >= PER_TENANT_SKETCH_CAP:
                sketch_store._maybe_warn(tenant_id, "tenant_cap")
                return False
            if len(self._counts) >= PER_INSTANCE_SKETCH_CAP:
                sketch_store._maybe_warn(tenant_id, "instance_cap")
                return False
            counts = self._counts[key] = [0.0, 0.0]
            self._tenant_counts[tenant_id] = self._tenant_counts.get(tenant_id, 0) + 1
        counts[0] += weight
        if is_error:
            counts[1] += weight
        return True

    def closed_buckets(self, current_minute: int) -> list[SketchKey]:
        """Keys whose minute has ended (the current minute is still counting)."""
        return [k for k in self._counts if k.bucket < current_minute]

    def pop(self, key: SketchKey) -> tuple[float, float] | None:
        """Remove and return ``(total, errors)`` for a key."""
        counts = self._counts.pop(key, None)
        if counts is None:
            return None
        remaining = self._tenant_counts.get(key.tenant_id, 0) - 1
        if remaining <= 0:
            self._tenant_counts.pop(key.tenant_id, None)
        else:
            self._tenant_counts[key.tenant_id] = remaining
        return counts[0], counts[1]

    def take_for_flush(self, key: SketchKey) -> tuple[float, float] | None:
        """Remove a closed minute for flushing; ``counts_by_operation`` keeps counting it.

        Call ``finish_flush`` once the Redis write has succeeded or failed.
        """
        counts = self.pop(key)
        if counts is not None:
            self._flushing[key] = counts
        return counts

    def finish_flush(self, key: SketchKey, ok: bool) -> None:
        """End a flush. A failed write puts the counts back for the next flush."""
        counts = self._flushing.pop(key, None)
        if counts is None or ok:
            return
        current = self._counts.get(key)
        if current is None:
            self._counts[key] = [counts[0], counts[1]]
            self._tenant_counts[key.tenant_id] = self._tenant_counts.get(key.tenant_id, 0) + 1
        else:
            current[0] += counts[0]
            current[1] += counts[1]

    def counts_by_operation(self, oldest_bucket: int) -> dict[tuple[str, str, str], tuple[float, float]]:
        """Unflushed and flushing ``(total, errors)`` per (tenant, service, operation), from
        ``oldest_bucket`` on. One walk over the minutes held, however many operations there are."""
        found: dict[tuple[str, str, str], tuple[float, float]] = {}
        for store in (self._counts, self._flushing):
            for key, (total, errors) in store.items():
                if key.bucket >= oldest_bucket:
                    operation = (key.tenant_id, key.service_name, key.operation_name)
                    so_far = found.get(operation, (0.0, 0.0))
                    found[operation] = (so_far[0] + total, so_far[1] + errors)
        return found

    def active_keys(self) -> set[tuple[str, str, str]]:
        """Unique (tenant, service, operation) tuples with unflushed counts."""
        return {(k.tenant_id, k.service_name, k.operation_name) for k in self._counts}

    def clear(self) -> None:
        self._counts.clear()
        self._tenant_counts.clear()
        self._flushing.clear()


error_counter_store = ErrorCounterStore()
