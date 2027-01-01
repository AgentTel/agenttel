"""A k8s Event's message text is kept out of the log record that carries it, as it is out of the events tables.

    k8sobjects receiver (watch or pull) ──▶ the body as JSON text, without the Event's message and note
    k8s_events receiver ─────────────────▶ the body "" (it is the message); attributes, severity and time kept
    any other log ───────────────────────▶ as before, whatever its body holds

An Event's message can hold anything a probe or a controller prints, image and secret names among them. The rest of
the record is stored as any log is. Each case runs on every store (memory, Postgres, ClickHouse).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.models.telemetry_store import LogQuery
from tests.kit.otlp_k8s_collector import (
    CLUSTER,
    body_record,
    core_event,
    events_v1,
    k8s_events_record,
    logs,
    pulled,
    watched,
)
from tests.kit.stores import each_store  # noqa: F401 - a fixture

TEXT_KEYS = ("message", "note")


def _mark() -> str:
    return f"Readiness probe failed: secret db-password-{uuid.uuid4().hex}"


def _bodies(mark: str) -> list[dict]:
    """The k8sobjects receiver's bodies whose text is ``mark``: core/v1 in watch mode (added, modified, deleted,
    and one with no uid and no name), in pull mode with no uid, and events.k8s.io/v1."""
    nameless = core_event(None, message=mark, pod="checkout-4")
    nameless["metadata"] = {"namespace": "shop"}
    return [
        watched(core_event("e-add", message=mark), "ADDED"),
        watched(core_event("e-mod", message=mark, count=2, pod="checkout-2"), "MODIFIED"),
        watched(core_event("e-del", message=mark, pod="checkout-3"), "DELETED"),
        watched(nameless, "MODIFIED"),
        pulled(core_event(None, message=mark, pod="checkout-5")),
        pulled(events_v1("e-v1", note=mark, count=4)),
    ]


def _without_text(body: dict) -> dict:
    """The body as it should be stored: the Event (the watch's ``object``) without its message and note."""
    if "object" in body:
        return {**body, "object": _without_text(body["object"])}
    return {k: v for k, v in body.items() if k not in TEXT_KEYS}


async def _stored(store, tenant: str, now: datetime) -> list:
    return await store.search_logs(tenant, LogQuery(start=now - timedelta(hours=1), end=now, limit=100))


async def _post(client: AsyncClient, mark: str, at: datetime) -> dict[str, object]:
    """Every Event shape, its text ``mark``; returns the k8s_events record's attributes as sent."""
    resource, record = k8s_events_record("e-recv", message=mark, at=at, severity=("Warning", 13))
    response = await client.post("/v1/logs", json=logs(
        (CLUSTER, [body_record(body, at=at) for body in _bodies(mark)]), (resource, [record]),
    ))
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"processed": 7, "rejected": 0}
    return {a["key"]: a["value"] for a in record["attributes"]}


async def test_an_events_message_is_in_no_stored_log(
    each_store, isolated_test_tenant, client: AsyncClient,  # noqa: F811
):
    mark = _mark()
    now = datetime.now(timezone.utc)
    await _post(client, mark, now - timedelta(minutes=5))

    stored = await _stored(each_store, isolated_test_tenant, now)
    assert len(stored) == 7  # every record is stored
    for log in stored:
        assert mark not in log.model_dump_json(), log.body


async def test_an_events_other_fields_stay_in_its_log(
    each_store, isolated_test_tenant, client: AsyncClient,  # noqa: F811
):
    mark = _mark()
    now = datetime.now(timezone.utc)
    at = (now - timedelta(minutes=5)).replace(microsecond=0)
    sent = await _post(client, mark, at)

    stored = await _stored(each_store, isolated_test_tenant, now)
    [received] = [log for log in stored if "k8s.event.uid" in log.attributes]
    objects = [log for log in stored if log is not received]
    assert sorted(json.dumps(json.loads(log.body), sort_keys=True) for log in objects) == sorted(
        json.dumps(_without_text(body), sort_keys=True) for body in _bodies(mark)
    )
    assert received.body == ""
    assert (received.severity_text, received.severity_number, received.timestamp) == ("Warning", 13, at)
    assert sorted(received.attributes) == sorted(sent)
    assert received.attributes["k8s.event.uid"] == "e-recv"
    assert received.attributes["k8s.event.reason"] == "ScalingReplicaSet"
    assert received.resource_attributes["k8s.object.name"] == "checkout"


async def test_other_logs_keep_their_text(each_store, isolated_test_tenant, client: AsyncClient):  # noqa: F811
    """A Pod whose condition has a message, a map with a message and a note that is no Event, and a string that
    names an Event: each stored as before."""
    now = datetime.now(timezone.utc)
    at = now - timedelta(minutes=5)
    pod = watched({
        "kind": "Pod", "apiVersion": "v1", "metadata": {"name": "checkout-1", "namespace": "shop", "uid": "p-1"},
        "status": {"phase": "Pending", "conditions": [
            {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/3 nodes are available"},
        ]},
    }, "MODIFIED")
    plain_map = {"message": "order 7 placed", "note": "gift wrap", "kind": "Order"}
    text = "Event BackOff: Back-off restarting failed container"
    response = await client.post("/v1/logs", json=logs((CLUSTER, [
        body_record(pod, at=at), body_record(plain_map, at=at), body_record(text, at=at),
    ])))
    assert response.status_code == 200, response.text

    stored = await _stored(each_store, isolated_test_tenant, now)
    as_text = [json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=False) for body in (pod, plain_map)]
    assert sorted(log.body for log in stored) == sorted([*as_text, text])
