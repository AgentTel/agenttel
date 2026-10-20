"""In-memory DDSketch store for streaming p50/p95/p99 latency aggregation.

Solves issue #58: SDK-reported `latency_p99_ms` stays stale relative to the
SDK's own baseline window, so a sudden 4-second latency spike doesn't surface
in the metric the SLO Agent reads. This module is the local (per-instance)
write side of the streaming pipeline — spans land here from the ingest hot
path, get bucketed per (tenant, service, operation, minute), and are flushed
periodically to Redis by `sketch_aggregator.py` for cross-instance merging.

Hot-path discipline:
    `SketchStore.add()` is called once per span, so it must stay O(1) and
    allocation-light. The cardinality cap check is the only branch that
    schedules async work, and that branch is dedup-gated to fire at most
    once per tenant per 5 minutes.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from ddsketch import DDSketch

logger = logging.getLogger(__name__)

PER_TENANT_SKETCH_CAP = 10_000
PER_INSTANCE_SKETCH_CAP = 100_000
DDSKETCH_ALPHA = 0.01
STALE_SPAN_THRESHOLD_MIN = 10
WARNING_DEDUP_WINDOW_SEC = 300


@dataclass(frozen=True)
class SketchKey:
    tenant_id: str
    service_name: str
    operation_name: str
    bucket: int  # unix minute (floor(timestamp / 60))


class SketchStore:
    """In-memory DDSketch store keyed by (tenant, svc, op, minute_bucket).

    Called by: TelemetryIngestion.ingest_spans / ingest_spans_batch (hot path)
    Calls: coordinator.publish_event + audit_logger.log_action (only on
        cap-exceeded, deduped at most 1 per tenant per 5 min)
    """

    def __init__(self) -> None:
        self._sketches: dict[SketchKey, DDSketch] = {}
        self._tenant_counts: dict[str, int] = {}
        self._last_warning_at: dict[str, float] = {}  # tenant_id -> monotonic epoch
        # Closed buckets taken out for a Redis write that hasn't finished yet.
        # Merges still see them, so a pass during the write doesn't miss the
        # minute (#156).
        self._flushing: dict[SketchKey, DDSketch] = {}

    def add(
        self,
        tenant_id: str,
        service_name: str,
        operation_name: str,
        bucket: int,
        value: float,
    ) -> bool:
        """Add a sample. Returns True if added, False if dropped (cap exceeded)."""
        key = SketchKey(tenant_id, service_name, operation_name, bucket)

        existing = self._sketches.get(key)
        if existing is not None:
            existing.add(value)
            return True

        if self._tenant_counts.get(tenant_id, 0) >= PER_TENANT_SKETCH_CAP:
            self._maybe_warn(tenant_id, "tenant_cap")
            return False

        if len(self._sketches) >= PER_INSTANCE_SKETCH_CAP:
            self._maybe_warn(tenant_id, "instance_cap")
            return False

        sketch = DDSketch(relative_accuracy=DDSKETCH_ALPHA)
        sketch.add(value)
        self._sketches[key] = sketch
        self._tenant_counts[tenant_id] = self._tenant_counts.get(tenant_id, 0) + 1
        return True

    def _maybe_warn(self, tenant_id: str, reason: str) -> None:
        """Emit CARDINALITY_WARNING event + audit entry, deduped per tenant per 5 min.

        Hot-path-safe: dedup check happens first (cheap monotonic compare).
        Event publish is fire-and-forget via asyncio.create_task; tenant_id
        is captured at call site because the ContextVar may not be set
        when the scheduled task eventually runs.
        """
        now = time.monotonic()
        last = self._last_warning_at.get(tenant_id)
        if last is not None and (now - last) < WARNING_DEDUP_WINDOW_SEC:
            return
        self._last_warning_at[tenant_id] = now

        current_count = self._tenant_counts.get(tenant_id, 0)
        cap = PER_TENANT_SKETCH_CAP if reason == "tenant_cap" else PER_INSTANCE_SKETCH_CAP

        logger.warning(
            "Sketch cardinality cap exceeded: tenant=%s reason=%s count=%d cap=%d",
            tenant_id, reason, current_count, cap,
        )

        try:
            import asyncio

            from agenttel_server.agents.coordinator import coordinator
            from agenttel_server.models.events import AgentEvent, EventType

            loop = asyncio.get_running_loop()
            event = AgentEvent(
                event_type=EventType.CARDINALITY_WARNING,
                source_agent="platform-telemetry",
                data={
                    "tenant_id": tenant_id,
                    "reason": reason,
                    "current_count": current_count,
                    "cap": cap,
                },
                tenant_id=tenant_id,
            )
            loop.create_task(coordinator.publish_event(event))

            try:
                from agenttel_server.core.audit import audit_logger

                loop.create_task(audit_logger.log_action(
                    agent_id="platform-telemetry",
                    action_type="cardinality_warning",
                    description=(
                        f"Tenant {tenant_id} exceeded sketch cardinality cap "
                        f"({reason}, count={current_count}/{cap})"
                    ),
                    input_data={
                        "tenant_id": tenant_id,
                        "reason": reason,
                        "count": current_count,
                        "cap": cap,
                    },
                    status="warning",
                ))
            except Exception:
                logger.debug("cardinality_warning audit log scheduling failed", exc_info=True)
        except RuntimeError:
            # No running loop (called from sync test) — log-only path.
            pass
        except Exception:
            logger.warning(
                "CARDINALITY_WARNING publish failed (tenant=%s reason=%s)",
                tenant_id, reason, exc_info=True,
            )

    def closed_buckets(self, current_minute: int) -> list[SketchKey]:
        """Return keys whose bucket is strictly less than current_minute.

        Current bucket is still receiving spans, so it stays in the store
        until the next flush cycle.
        """
        return [k for k in self._sketches if k.bucket < current_minute]

    def pop(self, key: SketchKey) -> DDSketch | None:
        """Remove and return a sketch. Decrements the owning tenant's count."""
        sketch = self._sketches.pop(key, None)
        if sketch is not None:
            cnt = self._tenant_counts.get(key.tenant_id, 0)
            if cnt <= 1:
                self._tenant_counts.pop(key.tenant_id, None)
            else:
                self._tenant_counts[key.tenant_id] = cnt - 1
        return sketch

    def take_for_flush(self, key: SketchKey) -> DDSketch | None:
        """Remove a closed bucket for flushing; it stays visible to ``local_sketches``.

        Call ``finish_flush`` once the Redis write has succeeded or failed.
        """
        sketch = self.pop(key)
        if sketch is not None:
            self._flushing[key] = sketch
        return sketch

    def finish_flush(self, key: SketchKey, ok: bool) -> None:
        """End a flush. A failed write puts the sketch back for the next flush."""
        sketch = self._flushing.pop(key, None)
        if sketch is None or ok:
            return
        current = self._sketches.get(key)
        if current is not None:
            # Late spans for this minute arrived during the write.
            current.merge(sketch)
            return
        self._sketches[key] = sketch
        self._tenant_counts[key.tenant_id] = self._tenant_counts.get(key.tenant_id, 0) + 1

    def local_sketches(
        self, tenant_id: str, service_name: str, operation_name: str, oldest_bucket: int,
    ) -> list[DDSketch]:
        """Every sketch this instance holds for one operation from ``oldest_bucket`` on.

        Covers the current minute, closed minutes not yet flushed, and minutes
        whose flush is in progress. Callers must not mutate the result.
        """
        return [
            sketch
            for store in (self._sketches, self._flushing)
            for k, sketch in store.items()
            if k.tenant_id == tenant_id
            and k.service_name == service_name
            and k.operation_name == operation_name
            and k.bucket >= oldest_bucket
        ]

    def active_keys(self) -> set[tuple[str, str, str]]:
        """Return unique (tenant, svc, op) tuples currently in the store."""
        return {(k.tenant_id, k.service_name, k.operation_name) for k in self._sketches}

    def tenant_sketch_count(self, tenant_id: str) -> int:
        return self._tenant_counts.get(tenant_id, 0)

    def total_count(self) -> int:
        return len(self._sketches)


def current_minute_bucket() -> int:
    """Return current unix minute (floor(now / 60))."""
    return int(datetime.now(timezone.utc).timestamp() // 60)


def bucket_for_iso(iso_timestamp: str) -> int | None:
    """Parse an ISO-8601 timestamp into a unix minute bucket; None if unparseable."""
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
        return int(dt.timestamp() // 60)
    except (ValueError, TypeError, AttributeError):
        return None


def is_stale(bucket: int, now_bucket: int) -> bool:
    """Return True if bucket is older than STALE_SPAN_THRESHOLD_MIN minutes."""
    return (now_bucket - bucket) > STALE_SPAN_THRESHOLD_MIN


sketch_store = SketchStore()
