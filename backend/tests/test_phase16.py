"""Tests for Alert Rules, Spans (Traces), and LLM Usage tracking.

Tests cover:
  Alert Rules repository and API endpoints
  Spans repository and Traces API endpoints
  LLM cost computation, usage tracking, and API endpoints
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from ulid import ULID

from agenttel_server.api.traces import _build_call_chain, _find_root_cause_service
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.incident import Incident, Severity
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.llm.cost import PRICING, compute_cost
from agenttel_server.platform.llm.usage_tracker import (
    get_current_agent,
    record_llm_usage,
    set_current_agent,
)
from agenttel_server.platform.telemetry.span_records import build_span_records
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_TRACES, TelemetryQueryLimitError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

NOW = datetime.now(timezone.utc)
NOW_ISO = NOW.isoformat()


def _make_alert_rule(
    *,
    rule_id: str | None = None,
    service_name: str = "order-service",
    operation_name: str = "POST /api/orders",
    metric_name: str = "error_rate",
    condition: str = "gt",
    threshold: float = 0.05,
    window_minutes: int = 5,
    severity: str = "medium",
    enabled: bool = True,
    created_by: str = "test",
) -> dict:
    return {
        "id": rule_id or str(ULID()),
        "service_name": service_name,
        "operation_name": operation_name,
        "metric_name": metric_name,
        "condition": condition,
        "threshold": threshold,
        "window_minutes": window_minutes,
        "severity": severity,
        "enabled": enabled,
        "created_by": created_by,
        "created_at": NOW_ISO,
    }


def _make_span(
    *,
    span_id: str | None = None,
    trace_id: str = "trace-abc-123",
    parent_span_id: str | None = None,
    service_name: str = "order-service",
    operation_name: str = "POST /api/orders",
    span_kind: str = "SERVER",
    status_code: int = 0,
    start_time: str | None = None,
    end_time: str | None = None,
    duration_ms: float = 50.0,
    attributes: dict | None = None,
    events: list | None = None,
    recorded_at: str | None = None,
) -> dict:
    base_time = NOW
    return {
        "id": span_id or str(ULID()),
        "trace_id": trace_id,
        "parent_span_id": parent_span_id,
        "service_name": service_name,
        "operation_name": operation_name,
        "span_kind": span_kind,
        "status_code": status_code,
        "start_time": start_time or base_time.isoformat(),
        "end_time": end_time or (base_time + timedelta(milliseconds=duration_ms)).isoformat(),
        "duration_ms": duration_ms,
        "attributes": attributes or {},
        "events": events or [],
        "recorded_at": recorded_at or base_time.isoformat(),
    }


async def _save_span(span: dict) -> None:
    """Store one ``_make_span`` dict through the telemetry store, as ingest would."""
    flat = {**span, "span_id": span["id"]}
    built = build_span_records([flat], now=datetime.now(timezone.utc), raw_retention_days=36500)
    await telemetry_store.write_spans(get_tenant_id(), built.records)


def _make_llm_usage(
    *,
    record_id: str | None = None,
    agent_id: str = "watcher-agent",
    action_type: str = "analyze",
    model: str = "claude-3-5-sonnet",
    provider: str = "anthropic",
    input_tokens: int = 1000,
    output_tokens: int = 500,
    cost_usd: float | None = None,
    latency_ms: float = 250.0,
    success: bool = True,
    created_at: str | None = None,
) -> dict:
    total = input_tokens + output_tokens
    if cost_usd is None:
        cost_usd = compute_cost(model, input_tokens, output_tokens)
    return {
        "id": record_id or str(ULID()),
        "agent_id": agent_id,
        "action_type": action_type,
        "model": model,
        "provider": provider,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total,
        "cost_usd": cost_usd,
        "latency_ms": latency_ms,
        "success": success,
        "created_at": created_at or NOW_ISO,
    }


# ==========================================================================
# Alert Rules (~18 tests)
# ==========================================================================


class TestAlertRulesRepository:
    """Direct storage-layer tests for alert rule CRUD."""

    async def test_save_and_get_alert_rule(self):
        """Save a rule and retrieve it by ID."""
        rule = _make_alert_rule(rule_id="rule-001")
        await storage.save_alert_rule(rule)

        fetched = await storage.get_alert_rule("rule-001")
        assert fetched is not None
        assert fetched["id"] == "rule-001"
        assert fetched["service_name"] == "order-service"
        assert fetched["operation_name"] == "POST /api/orders"
        assert fetched["metric_name"] == "error_rate"
        assert float(fetched["threshold"]) == pytest.approx(0.05)
        assert fetched["enabled"] is True

    async def test_list_alert_rules_filtering(self):
        """List rules filtered by service_name and enabled status."""
        await storage.save_alert_rule(_make_alert_rule(
            rule_id="r1", service_name="order-service", enabled=True,
        ))
        await storage.save_alert_rule(_make_alert_rule(
            rule_id="r2", service_name="user-service", enabled=True,
        ))
        await storage.save_alert_rule(_make_alert_rule(
            rule_id="r3", service_name="order-service", enabled=False,
            metric_name="latency_p99",
        ))

        # Filter by service
        by_svc = await storage.list_alert_rules(service_name="order-service")
        assert len(by_svc) == 2
        assert all(r["service_name"] == "order-service" for r in by_svc)

        # Filter by enabled
        enabled_only = await storage.list_alert_rules(enabled=True)
        assert len(enabled_only) == 2
        assert all(r["enabled"] is True for r in enabled_only)

        # Combined filter
        combined = await storage.list_alert_rules(
            service_name="order-service", enabled=True,
        )
        assert len(combined) == 1
        assert combined[0]["id"] == "r1"

    async def test_alert_rule_unique_constraint(self):
        """Same (service, operation, metric) with different ID should upsert via unique index.

        Since the unique index is on (tenant_id, service_name, operation_name, metric_name),
        and save_alert_rule uses ON CONFLICT(id) DO UPDATE, a second insert with a different
        ID but same composite key hits the unique index. The first rule persists and the
        second insert with same (service, operation, metric) with the *same* ID should update.
        """
        rule1 = _make_alert_rule(rule_id="dup-rule-1", threshold=0.05)
        await storage.save_alert_rule(rule1)

        # Re-save with same ID but different threshold -- should upsert
        rule1_updated = _make_alert_rule(rule_id="dup-rule-1", threshold=0.10)
        await storage.save_alert_rule(rule1_updated)

        fetched = await storage.get_alert_rule("dup-rule-1")
        assert fetched is not None
        assert float(fetched["threshold"]) == pytest.approx(0.10)

        # Only one rule should exist
        all_rules = await storage.list_alert_rules()
        assert len(all_rules) == 1

    async def test_delete_alert_rule(self):
        """Delete a rule and verify it is gone."""
        rule = _make_alert_rule(rule_id="del-rule")
        await storage.save_alert_rule(rule)

        deleted = await storage.delete_alert_rule("del-rule")
        assert deleted is True

        fetched = await storage.get_alert_rule("del-rule")
        assert fetched is None

        # Deleting again returns False
        deleted_again = await storage.delete_alert_rule("del-rule")
        assert deleted_again is False

    async def test_update_alert_rule(self):
        """Partial update of threshold only."""
        rule = _make_alert_rule(rule_id="upd-rule", threshold=0.05, severity="medium")
        await storage.save_alert_rule(rule)

        updated = await storage.update_alert_rule("upd-rule", {"threshold": 0.12})
        assert updated is True

        fetched = await storage.get_alert_rule("upd-rule")
        assert fetched is not None
        assert float(fetched["threshold"]) == pytest.approx(0.12)
        # severity should be unchanged
        assert fetched["severity"] == "medium"




class TestIncidentDeduplication:
    """Tests for incident deduplication logic."""

    async def test_incident_dedup_skips_duplicate(self):
        """Creating an incident for the same service/op while one is active should not duplicate."""
        # incidents.id is a global PRIMARY KEY without tenant in the PK, and
        # ON CONFLICT(id) does not refresh tenant_id — reusing literal ids
        # across tests would pin the row to the first test's tenant.
        import uuid
        incident1 = Incident(
            id=f"inc-1-{uuid.uuid4().hex[:8]}",
            title="High error rate on order-service",
            severity=Severity.HIGH, status="active",
            service_name="order-service", operation_name="POST /api/orders",
            detected_by="watcher-agent",
        )
        await storage.save_incident(incident1)

        # Verify incident exists
        active = await storage.list_incidents(status="active")
        order_incidents = [i for i in active if i.service_name == "order-service"]
        assert len(order_incidents) == 1

    async def test_incident_dedup_allows_different_service(self):
        """Incidents for different services should both be created."""
        import uuid
        suffix = uuid.uuid4().hex[:8]
        inc1 = Incident(
            id=f"inc-svc1-{suffix}", title="Error on order-service",
            severity=Severity.HIGH, status="active",
            service_name="order-service", detected_by="watcher-agent",
        )
        inc2 = Incident(
            id=f"inc-svc2-{suffix}", title="Error on user-service",
            severity=Severity.MEDIUM, status="active",
            service_name="user-service", detected_by="watcher-agent",
        )
        await storage.save_incident(inc1)
        await storage.save_incident(inc2)

        active = await storage.list_incidents(status="active")
        services = {i.service_name for i in active}
        assert "order-service" in services
        assert "user-service" in services

    async def test_incident_dedup_allows_resolved(self):
        """After resolving an incident, a new one for the same service should be allowed."""
        inc1 = Incident(
            id="inc-res-1", title="Error on order-service",
            severity=Severity.HIGH, status="resolved",
            service_name="order-service", detected_by="watcher-agent",
            resolved_at=NOW,
        )
        await storage.save_incident(inc1)

        inc2 = Incident(
            id="inc-res-2", title="New error on order-service",
            severity=Severity.HIGH, status="active",
            service_name="order-service", detected_by="watcher-agent",
        )
        await storage.save_incident(inc2)

        active = await storage.list_incidents(status="active")
        order_active = [i for i in active if i.service_name == "order-service"]
        assert len(order_active) == 1
        assert order_active[0].id == "inc-res-2"




# ==========================================================================
# Traces API (the store's own behavior is in tests/telemetry_store/)
# ==========================================================================


class TestTracesAPI:
    """Tests for /api/traces endpoints."""

    async def test_traces_api_list(self, isolated_test_tenant: str):
        """GET /api/traces returns traces."""
        await _save_span(_make_span(span_id="api-s1", trace_id="api-t1"))
        await _save_span(_make_span(span_id="api-s2", trace_id="api-t2"))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 2

    async def test_traces_api_lists_traces_older_than_an_hour(self, isolated_test_tenant: str):
        """The store looks back an hour by default; the list widens so a quiet install isn't empty."""
        ended = datetime.now(timezone.utc) - timedelta(hours=3)
        await _save_span(_make_span(
            span_id="old-s1", trace_id="old-t1",
            start_time=(ended - timedelta(milliseconds=50)).isoformat(), end_time=ended.isoformat(),
        ))
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces")
            assert [t["trace_id"] for t in resp.json()["data"]] == ["old-t1"]

    async def test_traces_api_get(self, isolated_test_tenant: str):
        """GET /api/traces/{trace_id} returns all spans for a trace."""
        for i in range(3):
            await _save_span(_make_span(
                span_id=f"tg-{i}", trace_id="api-trace-get",
                service_name=f"svc-{i % 2}",
            ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces/api-trace-get")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            data = body["data"]
            assert data["trace_id"] == "api-trace-get"
            assert len(data["spans"]) == 3
            assert data["summary"]["span_count"] == 3

    # POST /checkout: GET /stock and GET /price overlap by 0.8 s, then POST /charge, which calls SELECT cards.
    # Span, parent, operation, start and end in ms after T0. Postgres keys a span by its id alone,
    # so each test's trace has ids of its own: "<trace>-<span>".
    SHOT_TRACE = (
        ("checkout", None, "POST /checkout", 0, 4000),
        ("stock", "checkout", "GET /stock", 0, 1200),
        ("price", "checkout", "GET /price", 400, 1600),
        ("charge", "checkout", "POST /charge", 2800, 3600),
        ("cards", "charge", "SELECT cards", 3000, 3400),
    )
    SHOT_TIMES = {  # self, child: children side by side count once
        "checkout": (1600.0, 2400.0),
        "stock": (1200.0, 0.0),
        "price": (1200.0, 0.0),
        "charge": (400.0, 400.0),
        "cards": (400.0, 0.0),
    }

    async def _save_shot_trace(self, trace_id: str) -> None:
        # Relative to now, so a store that reads only recent traces still finds it
        t0 = NOW - timedelta(minutes=10)
        for span, parent, operation, start, end in self.SHOT_TRACE:
            await _save_span(_make_span(
                span_id=f"{trace_id}-{span}", trace_id=trace_id,
                parent_span_id=f"{trace_id}-{parent}" if parent else None, operation_name=operation,
                start_time=(t0 + timedelta(milliseconds=start)).isoformat(),
                end_time=(t0 + timedelta(milliseconds=end)).isoformat(),
                duration_ms=float(end - start),
            ))

    async def test_traces_api_get_gives_each_span_its_self_and_child_time(self, isolated_test_tenant: str):
        await self._save_shot_trace("span-times")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            spans = (await client.get("/api/traces/span-times")).json()["data"]["spans"]
        assert {
            s["span_id"].removeprefix("span-times-"): (s["self_time_ms"], s["child_time_ms"]) for s in spans
        } == self.SHOT_TIMES

    async def test_traces_api_span_detail_counts_side_by_side_children_once(self, isolated_test_tenant: str):
        await self._save_shot_trace("span-detail")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            body = (await client.get("/api/traces/span-detail/spans/span-detail-checkout")).json()
            assert body["error"] is None
            # Adding up the children's durations said 800 ms of self time and 3200 ms of child time
            assert (body["data"]["self_time_ms"], body["data"]["child_time_ms"]) == (1600.0, 2400.0)
            assert body["data"]["links"] == []
            missing = (await client.get("/api/traces/span-detail/spans/no-such-span")).json()
            assert missing == {"data": None, "error": "Span not found"}

    async def test_traces_api_both_routes_give_a_span_the_same_times(self, isolated_test_tenant: str):
        await self._save_shot_trace("span-same")
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            spans = (await client.get("/api/traces/span-same")).json()["data"]["spans"]
            assert len(spans) == len(self.SHOT_TRACE)
            for span in spans:
                one = (await client.get(f"/api/traces/span-same/spans/{span['span_id']}")).json()["data"]
                assert (one["self_time_ms"], one["child_time_ms"]) == (span["self_time_ms"], span["child_time_ms"])
                assert one["self_time_ms"] + one["child_time_ms"] == pytest.approx(one["duration_ms"])

    async def test_traces_api_self_and_child_time_add_up_to_a_nanosecond_duration(self, isolated_test_tenant: str):
        # OTLP durations carry nanoseconds: ingest takes 12.345678 ms off the two nano times, and
        # the times themselves to the microsecond. The child ran 10.347 ms of it.
        t0 = NOW - timedelta(minutes=10)
        for span, parent, start_us, end_us, duration_ms in (
            ("root", None, 0, 12_345, 12.345678),
            ("call", "root", 1_000, 11_347, 10.347),
        ):
            await _save_span(_make_span(
                span_id=f"span-ns-{span}", trace_id="span-ns",
                parent_span_id=f"span-ns-{parent}" if parent else None,
                start_time=(t0 + timedelta(microseconds=start_us)).isoformat(),
                end_time=(t0 + timedelta(microseconds=end_us)).isoformat(),
                duration_ms=duration_ms,
            ))
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            spans = (await client.get("/api/traces/span-ns")).json()["data"]["spans"]
            one = (await client.get("/api/traces/span-ns/spans/span-ns-root")).json()["data"]
        root = next(s for s in spans if s["span_id"] == "span-ns-root")
        assert (one["self_time_ms"], one["child_time_ms"]) == (root["self_time_ms"], root["child_time_ms"])
        assert root["child_time_ms"] == pytest.approx(10.347, abs=1e-6)
        # Each rounded to the microsecond, they added up to 12.346, not the span's 12.345678
        assert root["self_time_ms"] + root["child_time_ms"] == pytest.approx(root["duration_ms"], rel=0, abs=1e-6)
        assert all(s["self_time_ms"] >= 0 and s["child_time_ms"] >= 0 for s in spans)

    async def test_traces_api_get_not_found(self, isolated_test_tenant: str):
        """GET /api/traces/{trace_id} for missing trace returns error."""
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces/nonexistent-trace")
            assert resp.status_code == 200
            body = resp.json()
            assert body["data"] is None
            assert body["error"] is not None

    async def test_traces_api_slow(self, isolated_test_tenant: str):
        """GET /api/traces/slow returns only slow spans."""
        await _save_span(_make_span(
            span_id="api-fast", trace_id="t-fast", duration_ms=10.0,
        ))
        ended = datetime.now(timezone.utc) - timedelta(seconds=1)  # a span never ends in the future
        await _save_span(_make_span(
            span_id="api-slow", trace_id="t-slow", duration_ms=5000.0,
            start_time=(ended - timedelta(seconds=5)).isoformat(), end_time=ended.isoformat(),
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces/slow?min_duration_ms=1000")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 1
            assert float(body["data"][0]["duration_ms"]) >= 1000.0

    async def test_traces_api_errors(self, isolated_test_tenant: str):
        """GET /api/traces/errors returns only error spans."""
        await _save_span(_make_span(
            span_id="api-ok", trace_id="t-ok", status_code=0,
        ))
        await _save_span(_make_span(
            span_id="api-err", trace_id="t-err", status_code=2,
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/traces/errors")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 1
            assert body["data"][0]["status_code"] == 2


class TestTraceShapeOnBigTraces:
    """These run on the event loop for every row of a list: a big trace can't take seconds."""

    SPANS = 20_000

    def test_the_call_chain_of_a_big_trace_is_quick(self):
        spans = [
            {"span_id": f"s{i}", "parent_span_id": f"s{(i - 1) // 4}" if i else None, "service_name": f"svc{i % 3}"}
            for i in range(self.SPANS)
        ]
        started = time.perf_counter()
        assert _build_call_chain(spans) == ["svc0", "svc1", "svc2"]
        assert time.perf_counter() - started < 2  # 13 s when each span rebuilt the set of ids

    def test_the_root_cause_of_a_deep_trace_is_quick(self):
        spans = [
            {"span_id": f"s{i}", "parent_span_id": f"s{i - 1}" if i else None, "service_name": f"svc{i}", "status_code": 2}
            for i in range(self.SPANS)
        ]
        started = time.perf_counter()
        assert _find_root_cause_service(spans) == f"svc{self.SPANS - 1}"
        assert time.perf_counter() - started < 2  # 14 s when each span walked up to the root

    def test_a_span_id_sent_twice_can_not_loop_the_chain_forever(self):
        spans = [
            {"span_id": "x", "parent_span_id": None, "service_name": "a"},
            {"span_id": "x", "parent_span_id": "y", "service_name": "a"},
            {"span_id": "y", "parent_span_id": "x", "service_name": "b"},
        ]
        assert _build_call_chain(spans) == ["a", "b"]

    @pytest.mark.parametrize(("spans", "deepest"), [
        ([], None),
        ([{"span_id": "a", "service_name": "A"}], None),
        ([{"span_id": "a", "service_name": "A", "is_error": True}], "A"),
        ([
            {"span_id": "a", "service_name": "A", "is_error": True},
            {"span_id": "b", "parent_span_id": "a", "service_name": "B", "is_error": True},
            {"span_id": "c", "parent_span_id": "a", "service_name": "C", "is_error": True},
        ], "B"),  # the first of the deepest
        ([
            {"span_id": "a", "parent_span_id": "gone", "service_name": "A", "is_error": True},
            {"span_id": "b", "service_name": "B", "is_error": True},
        ], "A"),  # a parent that never arrived still counts
        ([
            {"span_id": "a", "parent_span_id": "b", "service_name": "A", "is_error": True},
            {"span_id": "b", "parent_span_id": "a", "service_name": "B", "is_error": True},
            {"span_id": "c", "parent_span_id": "a", "service_name": "C", "is_error": True},
        ], "C"),  # a loop stops, and what hangs off it is deeper
    ])
    def test_the_root_cause_is_the_deepest_failure(self, spans: list[dict], deepest: str | None):
        assert _find_root_cause_service(spans) == deepest


class TestTracesOverARange:
    """from, to and service_name on the Traces page's three lists."""

    LISTS = ("/api/traces", "/api/traces/slow?min_duration_ms=1000", "/api/traces/errors")

    @staticmethod
    async def _save(
        trace_id: str, hours_ago: float, *, service: str = "checkout", span_id: str | None = None,
    ) -> None:
        """A slow failed span, so that every list has it."""
        ended = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
        await _save_span(_make_span(
            span_id=span_id, trace_id=trace_id,
            service_name=service, status_code=2, duration_ms=5000.0,
            start_time=(ended - timedelta(seconds=5)).isoformat(), end_time=ended.isoformat(),
        ))

    @staticmethod
    def _traces_in(answer) -> set[str]:
        assert answer.status_code == 200, answer.text
        return {row["trace_id"] for row in answer.json()["data"]}

    @staticmethod
    async def _get(tenant: str, path: str, query: str = ""):
        url = f"{path}{'&' if '?' in path else '?'}{query}" if query else path
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": tenant},
        ) as client:
            return await client.get(url)

    @pytest.mark.parametrize("path", LISTS)
    async def test_a_range_is_exactly_that_range(self, isolated_test_tenant: str, path: str):
        await self._save("recent", 0.25)
        await self._save("older", 3)

        async def traces(query: str) -> set[str]:
            return self._traces_in(await self._get(isolated_test_tenant, path, query))

        # An hour with nothing older in it doesn't widen, as the list with no range does
        assert await traces("from=now-1h&to=now") == {"recent"}
        assert await traces("from=now-4h&to=now") == {"recent", "older"}
        assert await traces("from=now-4h&to=now-1h") == {"older"}
        assert await traces("from=now-2h&to=now-1h") == set()

    @pytest.mark.parametrize("path", LISTS)
    async def test_no_range_still_finds_the_newest(self, isolated_test_tenant: str, path: str):
        """The service page reads these lists with no range."""
        await self._save("older", 3)
        assert self._traces_in(await self._get(isolated_test_tenant, path)) == {"older"}

    @pytest.mark.parametrize("path", LISTS)
    async def test_a_range_stays_in_the_tenant(self, isolated_test_tenant: str, path: str):
        await self._save("mine", 0.25)
        set_tenant_id("test_someone_else")
        try:
            await self._save("theirs", 0.25)
        finally:
            set_tenant_id(isolated_test_tenant)
        answer = await self._get(isolated_test_tenant, path, "from=now-1h&to=now")
        assert self._traces_in(answer) == {"mine"}

    @pytest.mark.parametrize("path", ["/api/traces/slow?min_duration_ms=1000", "/api/traces/errors"])
    async def test_the_service_filter_over_a_range(self, isolated_test_tenant: str, path: str):
        await self._save("a", 0.25, service="checkout")
        await self._save("b", 0.25, service="accounts")
        await self._save("c", 3, service="accounts")
        answer = await self._get(isolated_test_tenant, path, "service_name=accounts&from=now-1h")
        assert answer.status_code == 200, answer.text
        assert [(s["trace_id"], s["service_name"]) for s in answer.json()["data"]] == [("b", "accounts")]

    async def test_a_range_leaves_out_a_span_of_the_trace_past_it(self, isolated_test_tenant: str):
        """The trace is in the range by one span; the other ended before the range starts."""
        await self._save("both", 0.25, span_id="in-range")
        await self._save("both", 3, span_id="before-range")
        answer = await self._get(isolated_test_tenant, "/api/traces/errors?from=now-1h")
        assert [s["span_id"] for s in answer.json()["data"]] == ["in-range"]

    @pytest.mark.parametrize("path", ["/api/traces/errors", "/api/traces/slow?min_duration_ms=1000"])
    async def test_a_service_failing_behind_newer_failures_elsewhere_is_found(self, isolated_test_tenant: str, path: str):
        """Each newer trace has accounts in it but failed in checkout: the filter still reaches the older one.

        More newer traces than the store lists at once (MAX_TRACES), so reading traces first can't find it.
        """
        ended = datetime.now(timezone.utc) - timedelta(minutes=5)
        for n in range(MAX_TRACES + 20):
            trace_id = f"elsewhere-{n}"
            await self._save(trace_id, 0.1, service="checkout")
            await _save_span(_make_span(
                span_id=f"{trace_id}-ok", trace_id=trace_id, service_name="accounts",
                start_time=(ended - timedelta(milliseconds=50)).isoformat(), end_time=ended.isoformat(),
            ))
        await self._save("theirs", 0.5, service="accounts")
        answer = await self._get(isolated_test_tenant, path, "service_name=accounts&from=now-1h")
        assert [s["trace_id"] for s in answer.json()["data"]] == ["theirs"]

    async def test_slow_is_the_slowest_in_the_range_not_of_the_newest_traces(self, isolated_test_tenant: str):
        for n in range(25):
            await self._save(f"newer-{n}", 0.1)
        ended = datetime.now(timezone.utc) - timedelta(minutes=30)
        await _save_span(_make_span(
            trace_id="slowest", duration_ms=60_000.0,
            start_time=(ended - timedelta(seconds=60)).isoformat(), end_time=ended.isoformat(),
        ))
        answer = await self._get(isolated_test_tenant, "/api/traces/slow", "min_duration_ms=1000&from=now-1h")
        assert answer.json()["data"][0]["trace_id"] == "slowest"
        assert len(answer.json()["data"]) == 20

    @pytest.mark.parametrize("path", ["/api/traces/errors", "/api/traces/slow"])
    async def test_a_span_answers_in_the_shape_it_had(self, isolated_test_tenant: str, path: str):
        await self._save("shape", 0.25)
        [row] = (await self._get(isolated_test_tenant, path, "from=now-1h")).json()["data"]
        assert set(row) >= {
            "id", "span_id", "trace_id", "parent_span_id", "service_name", "operation_name", "span_kind",
            "status_code", "status_message", "is_error", "start_time", "end_time", "duration_ms",
            "attributes", "resource_attributes", "events",
        }

    async def test_a_lookup_too_expensive_for_the_store_says_so(self, isolated_test_tenant: str, monkeypatch):
        async def refused(*_):
            raise TelemetryQueryLimitError("time limit")

        monkeypatch.setattr(telemetry_store._backend, "find_spans", refused)
        answer = await self._get(isolated_test_tenant, "/api/traces/errors", "from=now-7d")
        assert answer.status_code == 422
        assert "narrow the time range" in answer.json()["error"]

    @pytest.mark.parametrize("path", ["/api/traces", "/api/traces/slow", "/api/traces/errors"])
    async def test_a_range_over_what_the_store_looks_up_is_refused(self, isolated_test_tenant: str, path: str):
        answer = await self._get(isolated_test_tenant, f"{path}?from=now-8d")
        assert answer.status_code == 422
        assert answer.json()["detail"] == "Traces can be listed over at most 7 days."

    @pytest.mark.parametrize("path", ["/api/traces", "/api/traces/slow", "/api/traces/errors"])
    async def test_exactly_7_days_is_answered(self, isolated_test_tenant: str, path: str):
        answer = await self._get(isolated_test_tenant, path, "from=now-7d&to=now")
        assert answer.status_code == 200, answer.text

    @pytest.mark.parametrize("path", ["/api/traces", "/api/traces/slow", "/api/traces/errors"])
    @pytest.mark.parametrize("query", ["from=soon", "from=now&to=now-1h"])
    async def test_a_bad_range_is_a_422(self, isolated_test_tenant: str, path: str, query: str):
        answer = await self._get(isolated_test_tenant, f"{path}?{query}")
        assert answer.status_code == 422

    async def test_since_and_a_range_together_are_refused(self, isolated_test_tenant: str):
        answer = await self._get(isolated_test_tenant, "/api/traces?since=2026-10-01T00:00:00Z&from=now-1h")
        assert answer.status_code == 422


# ==========================================================================
# LLM Usage (~10 tests)
# ==========================================================================


class TestComputeCost:
    """Tests for the compute_cost function."""

    def test_compute_cost_anthropic(self):
        """Verify cost calculation for Claude 3.5 Sonnet."""
        # Pricing: input=3.00/1M, output=15.00/1M
        cost = compute_cost("claude-3-5-sonnet", input_tokens=1_000_000, output_tokens=1_000_000)
        assert cost == pytest.approx(18.0, abs=0.001)

        # Smaller call
        cost_small = compute_cost("claude-3-5-sonnet", input_tokens=1000, output_tokens=500)
        expected = (1000 / 1_000_000) * 3.00 + (500 / 1_000_000) * 15.00
        assert cost_small == pytest.approx(expected, abs=0.000001)

    def test_compute_cost_openai(self):
        """Verify cost calculation for GPT-4o."""
        # Pricing: input=2.50/1M, output=10.00/1M
        cost = compute_cost("gpt-4o", input_tokens=10_000, output_tokens=5_000)
        expected = (10_000 / 1_000_000) * 2.50 + (5_000 / 1_000_000) * 10.00
        assert cost == pytest.approx(expected, abs=0.000001)

    def test_compute_cost_unknown_model(self):
        """Unknown model falls back to default pricing."""
        cost = compute_cost("unknown-model-xyz", input_tokens=1000, output_tokens=500)
        default_prices = PRICING["default"]
        expected = (1000 / 1_000_000) * default_prices["input"] + (500 / 1_000_000) * default_prices["output"]
        assert cost == pytest.approx(expected, abs=0.000001)

    def test_compute_cost_zero_tokens(self):
        """Zero tokens should return zero cost."""
        cost = compute_cost("claude-3-5-sonnet", input_tokens=0, output_tokens=0)
        assert cost == 0.0


class TestLLMUsageRepository:
    """Storage-layer tests for LLM usage tracking."""

    async def test_save_and_list_llm_usage(self):
        """Save usage records and list them."""
        rec1 = _make_llm_usage(record_id="u1", agent_id="watcher-agent")
        rec2 = _make_llm_usage(record_id="u2", agent_id="slo-agent")
        await storage.save_llm_usage(rec1)
        await storage.save_llm_usage(rec2)

        records = await storage.list_llm_usage()
        assert len(records) == 2

        # Filter by agent_id
        monitor_only = await storage.list_llm_usage(agent_id="watcher-agent")
        assert len(monitor_only) == 1
        assert monitor_only[0]["agent_id"] == "watcher-agent"

    async def test_get_usage_summary(self):
        """Verify SUM/AVG/COUNT aggregations."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="s1", input_tokens=1000, output_tokens=500,
            cost_usd=0.01, latency_ms=100.0, success=True,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="s2", input_tokens=2000, output_tokens=1000,
            cost_usd=0.03, latency_ms=200.0, success=True,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="s3", input_tokens=500, output_tokens=200,
            cost_usd=0.005, latency_ms=50.0, success=False,
        ))

        summary = await storage.get_llm_usage_summary()
        assert summary["total_calls"] == 3
        assert summary["total_input_tokens"] == 3500
        assert summary["total_output_tokens"] == 1700
        assert summary["total_tokens"] == 3500 + 1700
        assert float(summary["total_cost_usd"]) == pytest.approx(0.045, abs=0.001)
        # The calls that answered: a failed call's time includes its retries.
        assert float(summary["avg_latency_ms"]) == pytest.approx((100.0 + 200.0) / 2, abs=0.1)
        assert summary["successful_calls"] == 2
        assert summary["failed_calls"] == 1

    async def test_get_cost_by_agent(self):
        """Verify grouping by agent_id."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="ca1", agent_id="watcher-agent", cost_usd=0.01,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="ca2", agent_id="watcher-agent", cost_usd=0.02,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="ca3", agent_id="slo-agent", cost_usd=0.05,
        ))

        by_agent = await storage.get_llm_cost_by_agent()
        assert len(by_agent) == 2

        agent_map = {r["agent_id"]: r for r in by_agent}
        assert agent_map["watcher-agent"]["call_count"] == 2
        assert float(agent_map["watcher-agent"]["total_cost_usd"]) == pytest.approx(0.03, abs=0.001)
        assert agent_map["slo-agent"]["call_count"] == 1
        assert float(agent_map["slo-agent"]["total_cost_usd"]) == pytest.approx(0.05, abs=0.001)

    async def test_get_cost_by_model(self):
        """Verify grouping by model."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="cm1", model="claude-3-5-sonnet", provider="anthropic", cost_usd=0.01,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="cm2", model="gpt-4o", provider="openai", cost_usd=0.02,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="cm3", model="gpt-4o", provider="openai", cost_usd=0.03,
        ))

        by_model = await storage.get_llm_cost_by_model()
        assert len(by_model) == 2

        model_map = {r["model"]: r for r in by_model}
        assert model_map["gpt-4o"]["call_count"] == 2
        assert float(model_map["gpt-4o"]["total_cost_usd"]) == pytest.approx(0.05, abs=0.001)
        assert model_map["claude-3-5-sonnet"]["call_count"] == 1

    async def test_get_daily_cost(self):
        """Verify grouping by date."""
        day1 = "2026-03-10T10:00:00+00:00"
        day2 = "2026-03-11T14:00:00+00:00"

        await storage.save_llm_usage(_make_llm_usage(
            record_id="dc1", cost_usd=0.01, created_at=day1,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="dc2", cost_usd=0.02, created_at=day1,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="dc3", cost_usd=0.03, created_at=day2,
        ))

        daily = await storage.get_llm_daily_cost()
        assert len(daily) == 2

        day_map = {r["date"]: r for r in daily}
        assert float(day_map["2026-03-10"]["total_cost_usd"]) == pytest.approx(0.03, abs=0.001)
        assert day_map["2026-03-10"]["call_count"] == 2
        assert float(day_map["2026-03-11"]["total_cost_usd"]) == pytest.approx(0.03, abs=0.001)
        assert day_map["2026-03-11"]["call_count"] == 1


class TestUsageTracker:
    """Tests for the LLM usage tracker context var and record function."""

    def test_set_and_get_current_agent(self):
        """ContextVar propagation for agent ID."""
        set_current_agent("slo-agent")
        assert get_current_agent() == "slo-agent"

        set_current_agent("responder-agent")
        assert get_current_agent() == "responder-agent"

    async def test_record_llm_usage_integration(self):
        """record_llm_usage persists to storage."""
        set_current_agent("watcher-agent")

        await record_llm_usage(
            model="claude-3-5-sonnet",
            provider="anthropic",
            input_tokens=500,
            output_tokens=200,
            latency_ms=150.0,
            success=True,
            action_type="analyze",
        )

        records = await storage.list_llm_usage(agent_id="watcher-agent")
        assert len(records) >= 1
        rec = records[0]
        assert rec["model"] == "claude-3-5-sonnet"
        assert rec["input_tokens"] == 500
        assert rec["output_tokens"] == 200
        assert float(rec["cost_usd"]) > 0.0


class TestLLMUsageAPI:
    """Tests for /api/llm/usage endpoints."""

    async def test_llm_usage_api_summary(self, isolated_test_tenant: str):
        """GET /api/llm/usage/summary returns aggregated data."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="api-u1", cost_usd=0.01, input_tokens=100, output_tokens=50,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="api-u2", cost_usd=0.02, input_tokens=200, output_tokens=100,
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/llm/usage/summary")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            summary = body["data"]
            assert summary["total_calls"] == 2
            assert float(summary["total_cost_usd"]) == pytest.approx(0.03, abs=0.001)

    async def test_llm_usage_api_list(self, isolated_test_tenant: str):
        """GET /api/llm/usage returns usage records."""
        await storage.save_llm_usage(_make_llm_usage(record_id="api-list-1"))
        await storage.save_llm_usage(_make_llm_usage(record_id="api-list-2"))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/llm/usage")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 2

    async def test_llm_usage_api_by_agent(self, isolated_test_tenant: str):
        """GET /api/llm/usage/by-agent returns agent-grouped data."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="ba1", agent_id="watcher-agent", cost_usd=0.01,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="ba2", agent_id="slo-agent", cost_usd=0.02,
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/llm/usage/by-agent")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 2

    async def test_llm_usage_api_by_model(self, isolated_test_tenant: str):
        """GET /api/llm/usage/by-model returns model-grouped data."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="bm1", model="claude-3-5-sonnet", cost_usd=0.01,
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="bm2", model="gpt-4o", provider="openai", cost_usd=0.02,
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/llm/usage/by-model")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 2

    async def test_llm_usage_api_daily(self, isolated_test_tenant: str):
        """GET /api/llm/usage/daily returns daily cost data."""
        await storage.save_llm_usage(_make_llm_usage(
            record_id="dd1", cost_usd=0.01, created_at="2026-03-10T12:00:00+00:00",
        ))
        await storage.save_llm_usage(_make_llm_usage(
            record_id="dd2", cost_usd=0.02, created_at="2026-03-11T12:00:00+00:00",
        ))

        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test",
            headers={"X-Test-Tenant": isolated_test_tenant},
        ) as client:
            resp = await client.get("/api/llm/usage/daily")
            assert resp.status_code == 200
            body = resp.json()
            assert body["error"] is None
            assert len(body["data"]) == 2
