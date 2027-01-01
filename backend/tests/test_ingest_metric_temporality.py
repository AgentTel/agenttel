"""What /v1/metrics stores from a cumulative stream sent twice, and from points with no aggregation temporality.

    a batch resent as is ─────────────▶ the same points, with the same dedup token: a store keeps it once
    a monotonic sum or a histogram
    with AGGREGATION_TEMPORALITY_UNSPECIFIED (metrics.proto: it "MUST not be used")
                              ─────────▶ refused, reported as OTLP partial success
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.config import settings
from tests.kit.otlp_metrics import (  # noqa: F401 - cumulative_state is a fixture
    CUMULATIVE,
    UNSPECIFIED,
    cumulative_state,
    duration_export,
    sum_export,
)

NO_TEMPORALITY = "sum and histogram points with no aggregation temporality were dropped"
TOO_OLD = "data points older than the raw retention were dropped"


@pytest.fixture
def writes(monkeypatch) -> list:
    """Each write ingest makes: (points, dedup token)."""
    found: list = []

    async def write(tenant_id, points, dedup_token=None):
        found.append((list(points), dedup_token))

    monkeypatch.setattr(ingest_metrics.telemetry_store.backend, "write_metric_points", write)
    return found


async def test_a_resent_batch_gives_the_same_points(client: AsyncClient, writes, cumulative_state):  # noqa: F811
    """Exports 1 and 2 of a counter, then 2 again (its write failed, say, and the SDK sent it once more): the
    third stores what the second did, the increase of 10, with the same dedup token."""
    start = datetime.now(timezone.utc) - timedelta(minutes=3)
    first, second = start + timedelta(minutes=1), start + timedelta(minutes=2)
    for total, at in ((10, first), (20, second), (20, second)):
        response = await client.post(
            "/v1/metrics", json=sum_export("shop", "orders.placed", total, temporality=CUMULATIVE, start=start, at=at),
        )
        assert response.status_code == 200, response.text

    assert len(writes) == 2  # the first export is the reference: nothing to write
    (points, token), (again, token_again) = writes
    assert [(p.metric_name, p.value) for p in points] == [("orders.placed", 10.0)]
    assert again == points and token_again == token


def _both_unspecified(at: datetime) -> dict:
    """A monotonic sum and a duration histogram, with no aggregation temporality, in one export."""
    body = sum_export("shop", "orders.placed", 42, temporality=UNSPECIFIED, start=at - timedelta(minutes=1), at=at)
    histogram = duration_export("shop", {200: 60}, temporality=UNSPECIFIED, start=at - timedelta(minutes=1), at=at)
    body["resourceMetrics"][0]["scopeMetrics"][0]["metrics"] += histogram["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    return body


async def test_a_sum_or_histogram_with_no_temporality_is_refused(client: AsyncClient, writes, cumulative_state):  # noqa: F811
    now = datetime.now(timezone.utc)

    body = (await client.post("/v1/metrics", json=_both_unspecified(now))).json()
    assert writes == []
    assert body["data"] == {"processed": 0, "dropped": 0, "rejected": 2}
    assert body["partialSuccess"] == {"rejectedDataPoints": 2, "errorMessage": NO_TEMPORALITY}

    # With a point past the raw retention too: both counted, both said, the retention's first.
    export = _both_unspecified(now)
    old = sum_export(
        "shop", "queue.depth", 3, temporality=UNSPECIFIED, monotonic=False,
        start=None, at=now - timedelta(days=settings.retention_raw_days + 1),
    )
    export["resourceMetrics"] += old["resourceMetrics"]
    body = (await client.post("/v1/metrics", json=export)).json()
    assert writes == []
    assert body["data"]["rejected"] == 3
    assert body["partialSuccess"] == {"rejectedDataPoints": 3, "errorMessage": f"{TOO_OLD}; {NO_TEMPORALITY}"}

    # A non-monotonic sum (an UpDownCounter) with no temporality is stored as before.
    body = (await client.post("/v1/metrics", json=sum_export(
        "shop", "queue.depth", 5, temporality=UNSPECIFIED, monotonic=False, start=None, at=now,
    ))).json()
    assert body["data"] == {"processed": 1, "dropped": 0, "rejected": 0} and "partialSuccess" not in body
    [(points, _)] = writes
    assert [(p.metric_name, p.value) for p in points] == [("queue.depth", 5.0)]


async def test_the_same_metric_in_another_unit_is_a_stream_of_its_own(client: AsyncClient, writes, cumulative_state):  # noqa: F811
    """The OpenTelemetry data model counts the unit in a metric's identity: ``job.time`` in ms and in s, with
    the same attributes, each keeps its own previous point."""
    start = datetime.now(timezone.utc) - timedelta(minutes=3)
    first, second = start + timedelta(minutes=1), start + timedelta(minutes=2)
    for unit, totals in (("ms", (1000, 1500)), ("s", (1, 3))):
        for total, at in zip(totals, (first, second), strict=True):
            response = await client.post("/v1/metrics", json=sum_export(
                "shop", "job.time", total, temporality=CUMULATIVE, start=start, at=at, unit=unit,
            ))
            assert response.status_code == 200, response.text
    assert [[p.value for p in points] for points, _ in writes] == [[500.0], [2.0]]
