"""Which k8s object a resource describes, its workload, where a span's service runs, and the k8s Event a log
carries (platform/telemetry_store/k8s.py). No database.

The resources are shaped as the OTel Collector's k8s_cluster and kubeletstats receivers send them, and the
events as its k8sobjects and k8s_events receivers do.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.telemetry_store import K8sEvent
from agenttel_server.platform.telemetry_store.k8s import (
    K8S_OBJECT_KEYS,
    K8S_WORKLOAD_KEYS,
    K8sObject,
    assemble_workloads,
    attributes_text,
    event_log_body,
    k8s_event,
    k8s_event_source,
    k8s_metric_object,
    k8s_object,
    k8s_workload,
    span_workload,
)

POD = {
    "k8s.cluster.name": "prod-eu", "k8s.namespace.name": "shop", "k8s.node.name": "node-1",
    "k8s.pod.name": "checkout-7d9f-abcde", "k8s.pod.uid": "uid-1",
}


@pytest.mark.parametrize(("resource", "expected"), [
    pytest.param(POD, K8sObject("prod-eu", "shop", "pod", "checkout-7d9f-abcde", "checkout-7d9f-abcde", "node-1", "", ""),
                 id="pod"),
    pytest.param(
        {**POD, "k8s.container.name": "app", "container.id": "c1", "container.image.name": "shop/checkout"},
        K8sObject("prod-eu", "shop", "container", "app", "checkout-7d9f-abcde", "node-1", "", ""), id="container",
    ),
    pytest.param(
        {**POD, "k8s.volume.name": "data", "k8s.volume.type": "persistentVolumeClaim",
         "k8s.persistentvolumeclaim.name": "data-claim"},
        K8sObject("prod-eu", "shop", "volume", "data", "checkout-7d9f-abcde", "node-1", "", ""), id="volume",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.deployment.name": "checkout", "k8s.deployment.uid": "d1"},
        K8sObject("", "shop", "deployment", "checkout", "", "", "deployment", "checkout"), id="deployment",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.replicaset.name": "checkout-7d9f"},
        K8sObject("", "shop", "replicaset", "checkout-7d9f", "", "", "replicaset", "checkout-7d9f"), id="replicaset",
    ),
    pytest.param(
        {"k8s.namespace.name": "ops", "k8s.job.name": "backup-123", "k8s.cronjob.name": "backup"},
        K8sObject("", "ops", "job", "backup-123", "", "", "cronjob", "backup"), id="job of a cronjob",
    ),
    pytest.param(
        {"k8s.namespace.name": "ops", "k8s.cronjob.name": "backup"},
        K8sObject("", "ops", "cronjob", "backup", "", "", "cronjob", "backup"), id="cronjob",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.statefulset.name": "db"},
        K8sObject("", "shop", "statefulset", "db", "", "", "statefulset", "db"), id="statefulset",
    ),
    pytest.param(
        {"k8s.namespace.name": "kube-system", "k8s.daemonset.name": "agent"},
        K8sObject("", "kube-system", "daemonset", "agent", "", "", "daemonset", "agent"), id="daemonset",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.hpa.name": "checkout", "k8s.hpa.uid": "h1"},
        K8sObject("", "shop", "hpa", "checkout", "", "", "", ""), id="hpa",
    ),
    pytest.param(
        {"k8s.node.name": "node-1", "k8s.node.uid": "n1"},
        K8sObject("", "", "node", "node-1", "", "node-1", "", ""), id="node",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.namespace.uid": "ns1"},
        K8sObject("", "shop", "namespace", "shop", "", "", "", ""), id="namespace",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.resourcequota.name": "compute", "k8s.node.name": "node-1"},
        K8sObject("", "shop", "resourcequota", "compute", "", "node-1", "", ""), id="another kind, before the node",
    ),
    pytest.param(
        {"k8s.namespace.name": "shop", "k8s.zeta.name": "z", "k8s.alpha.name": "a"},
        K8sObject("", "shop", "alpha", "a", "", "", "", ""), id="other kinds by key",
    ),
    pytest.param(
        {**POD, "k8s.pod.name": "", "k8s.container.name": ""},
        K8sObject("prod-eu", "shop", "node", "node-1", "", "node-1", "", ""), id="empty values are absent",
    ),
])
def test_the_object_a_resource_describes(resource, expected):
    assert k8s_object(resource) == expected


@pytest.mark.parametrize("resource", [
    {},
    {"k8s.cluster.name": "prod-eu"},
    {"k8s.pod.uid": "uid-1", "k8s.pod.labels.name": "x", "k8s.container.status.last_terminated_reason": "OOMKilled"},
    {"k8s.namespace.name": "", "k8s.pod.name": ""},
    {"host.name": "vm-1", "os.type": "linux"},
], ids=["nothing", "a cluster only", "no name key", "empty names", "not k8s"])
def test_a_resource_naming_no_object_is_none(resource):
    assert k8s_object(resource) is None


def test_a_pods_workload_is_its_owner():
    """k8sattributes can name a pod's ReplicaSet and Deployment, or its Job and CronJob."""
    assert k8s_workload({**POD, "k8s.replicaset.name": "checkout-7d9f", "k8s.deployment.name": "checkout"}) == (
        "deployment", "checkout",
    )
    assert k8s_workload({**POD, "k8s.job.name": "backup-1", "k8s.cronjob.name": "backup"}) == ("cronjob", "backup")
    assert k8s_workload({**POD, "k8s.replicaset.name": "checkout-7d9f"}) == ("replicaset", "checkout-7d9f")
    assert k8s_workload({**POD, "k8s.deployment.name": "", "k8s.statefulset.name": "db"}) == ("statefulset", "db")
    assert k8s_workload(POD) == ("", "")
    container = k8s_object({**POD, "k8s.container.name": "app", "k8s.deployment.name": "checkout"})
    assert (container.kind, container.workload_kind, container.workload_name) == ("container", "deployment", "checkout")


def test_every_workload_kind_is_an_object_kind_too():
    assert [kind for _, kind in K8S_WORKLOAD_KEYS] == [
        "deployment", "statefulset", "daemonset", "cronjob", "job", "replicaset",
    ]
    for key, kind in K8S_WORKLOAD_KEYS:
        assert k8s_object({key: "x"}).kind == kind


def test_a_span_names_where_its_service_runs_by_namespace_or_workload():
    assert span_workload({**POD, "k8s.replicaset.name": "checkout-7d9f", "k8s.deployment.name": "checkout"}) == (
        "prod-eu", "shop", "deployment", "checkout",
    )
    assert span_workload(POD) == ("prod-eu", "shop", "", "")
    assert span_workload({"k8s.statefulset.name": "db"}) == ("", "", "statefulset", "db")
    for nowhere in ({}, {"service.name": "checkout"}, {"k8s.cluster.name": "prod-eu", "k8s.pod.name": "p"},
                    {"k8s.namespace.name": "", "k8s.deployment.name": ""}):
        assert span_workload(nowhere) is None, nowhere


def test_workloads_keep_each_places_newest_time_in_byte_order():
    t0 = datetime(2026, 1, 5, tzinfo=timezone.utc)
    shop = {"k8s.namespace.name": "shop", "k8s.deployment.name": "checkout"}
    found = assemble_workloads([
        ("checkout", {**shop, "k8s.pod.name": "a"}, t0 + timedelta(minutes=2)),
        ("checkout", {**shop, "k8s.pod.name": "b", "k8s.replicaset.name": "checkout-1"}, t0 + timedelta(minutes=5)),
        ("checkout", shop, t0),
        ("api", {"k8s.namespace.name": "shop"}, t0),
        ("Zed", shop, t0),
        ("plain", {}, t0),
    ])
    assert [(w.service_name, w.workload_name, w.last_seen) for w in found] == [
        ("Zed", "checkout", t0), ("api", "", t0), ("checkout", "checkout", t0 + timedelta(minutes=5)),
    ]


# Every object kind named at once, as no real resource is: each k8s.<kind>.* metric finds its own.
EVERY_KIND = {**POD, **{key: f"{kind}-1" for key, kind in K8S_OBJECT_KEYS if key not in POD}}


@pytest.mark.parametrize(("key", "kind"), K8S_OBJECT_KEYS)
def test_a_k8s_metric_describes_the_object_its_name_says(key, kind):
    found = k8s_metric_object(EVERY_KIND, f"k8s.{kind}.something")
    assert (found.kind, found.name) == (kind, EVERY_KIND[key])
    assert found.pod == (POD["k8s.pod.name"] if kind in ("container", "volume", "pod") else "")
    assert (found.cluster, found.namespace, found.node) == ("prod-eu", "shop", "node-1")
    assert (found.workload_kind, found.workload_name) == ("deployment", "deployment-1")


def test_a_pod_metric_on_its_containers_resource_is_the_pods():
    """The k8s_cluster receiver sends a pod's phase on its container's resource."""
    container = {**POD, "k8s.container.name": "app", "k8s.deployment.name": "checkout"}
    assert k8s_metric_object(container, "k8s.pod.phase") == K8sObject(
        "prod-eu", "shop", "pod", "checkout-7d9f-abcde", "checkout-7d9f-abcde", "node-1", "deployment", "checkout",
    )
    assert k8s_metric_object(container, "k8s.container.ready") == k8s_object(container)
    assert k8s_metric_object(container, "k8s.node.cpu.time").kind == "node"


@pytest.mark.parametrize("metric", [
    pytest.param("k8s.job.active_pods", id="a-kind-the-resource-doesnt-name"),
    pytest.param("k8s.replication_controller.available", id="not-a-kind"),
    pytest.param("container.cpu.time", id="container-name"),
    pytest.param("queue.depth", id="an-apps-own"),
    pytest.param("k8s.pod", id="no-dot-after-the-kind"),
])
def test_any_other_metric_describes_the_most_specific_object(metric):
    container = {**POD, "k8s.container.name": "app"}
    assert k8s_metric_object(container, metric) == k8s_object(container)


def test_a_resource_quota_metric_falls_back_to_the_quota():
    """k8s.resource_quota.* is the receiver's word; the resource's key is k8s.resourcequota.name."""
    quota = {"k8s.cluster.name": "prod-eu", "k8s.namespace.name": "shop", "k8s.resourcequota.name": "compute"}
    found = k8s_metric_object(quota, "k8s.resource_quota.hard_limit")
    assert (found.kind, found.name) == ("resourcequota", "compute")
    assert k8s_metric_object({"k8s.cluster.name": "prod-eu"}, "k8s.pod.phase") is None


def test_attributes_text_is_the_same_for_the_same_attributes():
    assert attributes_text({}) == "{}"
    text = attributes_text({"interface": "eth0", "direction": "receive", "n": 2.0, "on": True, "none": None})
    assert text == '{"direction":"receive","interface":"eth0","n":2,"on":true}'
    assert attributes_text({"direction": "receive", "on": True, "n": 2, "interface": "eth0"}) == text
    assert attributes_text({"tags": ["a", "b"]}) == '{"tags":"[\\"a\\",\\"b\\"]"}'  # a list as its JSON text
    assert json.loads(attributes_text({"name": "café"})) == {"name": "café"}
    assert attributes_text({"name": "café"}).isascii()


# --- k8s events ----------------------------------------------------------------------------------------

AT = datetime(2024, 3, 5, 12, 0, tzinfo=timezone.utc)
CLUSTER = {"k8s.cluster.name": "prod-eu"}
# A core/v1 Event, as the k8sobjects receiver turns it into a body.
CORE_EVENT = {
    "apiVersion": "v1", "kind": "Event",
    "metadata": {"name": "checkout-1.17a2", "namespace": "shop", "uid": "e-1"},
    "involvedObject": {"kind": "Pod", "name": "checkout-1", "namespace": "shop", "uid": "p-1"},
    "reason": "BackOff", "message": "Back-off restarting failed container", "type": "Warning", "count": 7,
    "source": {"component": "kubelet"},
}
# The same as events.k8s.io/v1 has it.
EVENTS_V1 = {
    "apiVersion": "events.k8s.io/v1", "kind": "Event",
    "metadata": {"name": "checkout.17a3", "namespace": "shop", "uid": "e-2"},
    "regarding": {"kind": "Deployment", "name": "checkout", "namespace": "shop"},
    "reason": "ScalingReplicaSet", "note": "Scaled up replica set checkout-7d9f to 3", "type": "Normal",
    "deprecatedCount": 2,
}


def _event(body, attributes=None, resource=None, severity_text="", severity_number=0):
    return k8s_event(body, attributes or {}, resource if resource is not None else CLUSTER, severity_text,
                     severity_number, AT)


@pytest.mark.parametrize("watch_type", ["ADDED", "MODIFIED"])
def test_a_watched_core_event_is_an_event(watch_type):
    assert _event({"type": watch_type, "object": CORE_EVENT}) == K8sEvent(
        uid="e-1", cluster="prod-eu", namespace="shop", object_kind="pod", object_name="checkout-1",
        reason="BackOff", type="Warning", count=7, seen_at=AT, first_seen=AT,  # CORE_EVENT reports no first time
    )


def test_a_deleted_watch_event_is_none():
    """k8s deletes an Event when it expires: nothing happened."""
    assert _event({"type": "DELETED", "object": CORE_EVENT}) is None


def test_a_pulled_event_is_the_body_itself():
    assert _event(CORE_EVENT) == _event({"type": "ADDED", "object": CORE_EVENT})


def test_an_events_k8s_io_event_reads_regarding_note_and_its_count():
    event = _event({"type": "ADDED", "object": EVENTS_V1})
    assert (event.uid, event.namespace, event.object_kind, event.object_name) == ("e-2", "shop", "deployment", "checkout")
    assert (event.reason, event.type, event.count) == ("ScalingReplicaSet", "Normal", 2)
    series = {**EVENTS_V1, "deprecatedCount": None, "series": {"count": 9, "lastObservedTime": "x"}}
    assert _event(series).count == 9


def test_a_k8s_events_receiver_record_is_an_event():
    """The k8s_events receiver: the message in the body, the event in k8s.event.* attributes, the object in
    the resource, the type in the severity, the namespace on the record."""
    attributes = {
        "k8s.event.reason": "FailedScheduling", "k8s.event.action": "Scheduling", "k8s.event.name": "web-1.17a4",
        "k8s.event.uid": "e-3", "k8s.event.start_time": "2024-03-05 11:59:00 +0000 UTC",
        "k8s.namespace.name": "shop", "k8s.event.count": 4,
    }
    resource = {
        **CLUSTER, "k8s.object.kind": "Pod", "k8s.object.name": "web-1", "k8s.object.uid": "p-2",
        "k8s.object.fieldpath": "", "k8s.object.api_version": "v1",
    }
    event = _event("0/3 nodes are available", attributes, resource, "Warning", 13)
    assert event == K8sEvent(
        uid="e-3", cluster="prod-eu", namespace="shop", object_kind="pod", object_name="web-1",
        reason="FailedScheduling", type="Warning", count=4, seen_at=AT,
        first_seen=datetime(2024, 3, 5, 11, 59, tzinfo=timezone.utc),  # its k8s.event.start_time
    )
    assert _event("ok", attributes, resource, "Normal", 9).type == "Normal"
    assert _event("ok", attributes, resource, "", 13).type == "Warning"  # no text: a warning by its number
    assert _event("ok", attributes, resource, "", 0).type == ""
    no_count = {k: v for k, v in attributes.items() if k != "k8s.event.count"}
    assert _event("ok", no_count, resource).count == 1
    assert _event("ok", {}, resource) is None  # no k8s.event.* attributes
    assert _event("ok", attributes, CLUSTER) is None  # no involved object in the resource


@pytest.mark.parametrize("body", [
    pytest.param({"type": "ADDED", "object": {"kind": "Pod", "metadata": {"name": "web-1", "uid": "p-1"}}}, id="pod"),
    pytest.param({"kind": "Pod", "metadata": {"name": "web-1"}}, id="pulled-pod"),
    pytest.param({"type": "ADDED", "object": "Event"}, id="object-not-a-map"),
    pytest.param("BackOff: Back-off restarting failed container", id="plain-text"),
    pytest.param(["Event"], id="list"),
    pytest.param(None, id="no-body"),
])
def test_a_body_that_is_not_an_event_is_none(body):
    assert _event(body) is None


def test_an_event_without_a_uid_is_known_by_its_namespace_and_name():
    meta = {"name": "checkout-1.17a2", "namespace": "shop"}
    assert _event({**CORE_EVENT, "metadata": meta}).uid == "shop/checkout-1.17a2"
    assert _event({**CORE_EVENT, "metadata": {}}) is None


def test_the_namespace_is_the_involved_objects_then_the_events_then_the_resources():
    involved = {k: v for k, v in CORE_EVENT["involvedObject"].items() if k != "namespace"}
    assert _event({**CORE_EVENT, "involvedObject": involved}).namespace == "shop"
    node = {**CORE_EVENT, "involvedObject": {"kind": "Node", "name": "node-1"}, "metadata": {"uid": "e-4"}}
    assert _event(node).namespace == ""
    assert _event(node, resource={**CLUSTER, "k8s.namespace.name": "default"}).namespace == "default"


@pytest.mark.parametrize(("count", "stored"), [
    (0, 1), (-3, 1), (2**31 - 1, 2**31 - 1), (2**31, 2**31 - 1), (2**32, 2**31 - 1), (5.0, 5), (2.5, 1), ("7", 1), (True, 1), (None, 1),
])
def test_counts_are_whole_numbers_from_1_to_2_to_the_31_less_1(count, stored):
    assert _event({**CORE_EVENT, "count": count}).count == stored


# --- when an event first happened -----------------------------------------------------------------------------

BEFORE = datetime(2024, 3, 5, 11, 0, 0, 250000, tzinfo=timezone.utc)
RECEIVER = {"k8s.event.reason": "BackOff", "k8s.event.uid": "e-9"}
RECEIVER_RESOURCE = {**CLUSTER, "k8s.object.kind": "Pod", "k8s.object.name": "web-1"}


def _first(body=None, start_time=None) -> datetime:
    if body is not None:
        return _event(body).first_seen
    attributes = RECEIVER if start_time is None else {**RECEIVER, "k8s.event.start_time": start_time}
    return _event("message", attributes, RECEIVER_RESOURCE).first_seen


def _meta(created: str) -> dict:
    return {"metadata": {**CORE_EVENT["metadata"], "creationTimestamp": created}}


@pytest.mark.parametrize(("event", "expected"), [
    pytest.param({**CORE_EVENT, "firstTimestamp": "2024-03-05T11:00:00Z", "eventTime": "2024-03-05T11:30:00.000000Z",
                  **_meta("2024-03-05T11:45:00Z")}, AT - timedelta(hours=1), id="core-firstTimestamp-first"),
    pytest.param({**CORE_EVENT, "firstTimestamp": None, "eventTime": "2024-03-05T11:00:00.250000Z",
                  **_meta("2024-03-05T11:45:00Z")}, BEFORE, id="core-eventTime-next"),
    pytest.param({**CORE_EVENT, **_meta("2024-03-05T11:45:00Z")}, AT - timedelta(minutes=15), id="core-creationTimestamp"),
    pytest.param({**EVENTS_V1, "deprecatedFirstTimestamp": "2024-03-05T11:00:00Z",
                  "eventTime": "2024-03-05T11:30:00.000000Z"}, AT - timedelta(hours=1), id="v1-deprecatedFirstTimestamp"),
    pytest.param({**EVENTS_V1, "firstTimestamp": "2024-03-05T10:00:00Z", "eventTime": "2024-03-05T11:00:00.250000Z"},
                 BEFORE, id="v1-eventTime-not-core-field"),
    pytest.param({**EVENTS_V1, "eventTime": None, "metadata": {**EVENTS_V1["metadata"],
                  "creationTimestamp": "2024-03-05T11:45:00Z"}}, AT - timedelta(minutes=15), id="v1-creationTimestamp"),
])
def test_an_events_first_time_is_its_first_reported_field(event, expected):
    assert _first(event) == expected
    assert _first({"type": "MODIFIED", "object": event}) == expected


@pytest.mark.parametrize(("text", "expected"), [
    pytest.param("2024-03-05T11:00:00Z", AT - timedelta(hours=1), id="rfc3339"),
    pytest.param("2024-03-05T11:00:00.25Z", BEFORE, id="rfc3339-fraction"),
    pytest.param("2024-03-05T11:00:00.250000999Z", BEFORE, id="rfc3339-nanoseconds"),
    pytest.param("2024-03-05T12:00:00.25+01:00", BEFORE, id="rfc3339-offset"),
    pytest.param("2024-03-05t11:00:00z", AT - timedelta(hours=1), id="rfc3339-lower-case"),
    pytest.param("2024-03-05 11:00:00 +0000 UTC", AT - timedelta(hours=1), id="go"),
    pytest.param("2024-03-05 11:00:00.25 +0000 UTC", BEFORE, id="go-fraction"),
    pytest.param("2024-03-05 06:00:00.25 -0500 EST", BEFORE, id="go-offset"),
])
def test_each_text_form_is_read(text, expected):
    assert _first({**CORE_EVENT, "firstTimestamp": text}) == expected
    assert _first(start_time=text) == expected


@pytest.mark.parametrize("value", [
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param("yesterday", id="not-a-time"),
    pytest.param("2024-03-05", id="a-date"),
    pytest.param("2024-13-05T11:00:00Z", id="no-such-month"),
    pytest.param("2024-03-05T11:00:00", id="no-zone"),
    pytest.param("0001-01-01 00:00:00 +0000 UTC", id="go-zero-time"),
    pytest.param("0001-01-01T00:00:00Z", id="zero-time"),
    pytest.param("1969-12-31T23:59:59Z", id="before-1970"),
    pytest.param(1709636400, id="a-number"),
    pytest.param("2024-03-05 11:00:00 +0000 UTC m=+0.5", id="go-monotonic-reading"),
])
def test_what_is_no_first_time_is_skipped(value):
    """Skipped for the next field; with none left, the record's own time."""
    assert _first({**CORE_EVENT, "firstTimestamp": value}) == AT
    assert _first({**CORE_EVENT, "firstTimestamp": value, "eventTime": "2024-03-05T11:00:00.25Z"}) == BEFORE
    assert _first(start_time=value) == AT


def test_no_first_time_at_all_is_the_records_time():
    assert _first(CORE_EVENT) == AT
    assert _first(EVENTS_V1) == AT
    assert _first() == AT


def test_a_first_time_after_the_records_time_is_held_to_it():
    later = "2024-03-05T12:30:00Z"
    assert _first({**CORE_EVENT, "firstTimestamp": later}) == AT
    assert _first(start_time="2024-03-05 12:30:00 +0000 UTC") == AT
    assert K8sEvent(uid="u", seen_at=AT, first_seen=AT + timedelta(seconds=1)).first_seen == AT
    assert K8sEvent(uid="u", seen_at=AT).first_seen == AT
    assert K8sEvent(uid="u", seen_at=AT, first_seen=BEFORE).first_seen == BEFORE


# --- an Event's text in its log ---------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [
    pytest.param({"type": "ADDED", "object": CORE_EVENT}, id="watched"),
    pytest.param({"type": "DELETED", "object": CORE_EVENT}, id="deleted"),
    pytest.param(CORE_EVENT, id="pulled"),
    pytest.param({**EVENTS_V1, "metadata": {}}, id="no-uid-no-name"),
])
def test_a_k8sobjects_event_is_stored_without_its_text(body):
    assert k8s_event_source(body, {}, CLUSTER) == "k8sobjects"
    stored = event_log_body(body, "k8sobjects")
    if "object" in body:  # watch mode: the watch event as sent, its object without the text
        assert stored == {**body, "object": {k: v for k, v in body["object"].items() if k not in ("message", "note")}}
    else:
        assert stored == {k: v for k, v in body.items() if k not in ("message", "note")}
    assert "Back-off restarting" not in json.dumps(stored) and "Scaled up" not in json.dumps(stored)


def test_a_k8s_events_receiver_record_is_stored_with_no_body():
    resource = {**CLUSTER, "k8s.object.kind": "Pod", "k8s.object.name": "web-1"}
    for attributes in ({"k8s.event.uid": "e-3"}, {"k8s.event.reason": "BackOff"}):
        assert k8s_event_source("0/3 nodes are available", attributes, resource) == "k8s_events"
    assert event_log_body("0/3 nodes are available", "k8s_events") == ""


@pytest.mark.parametrize(("body", "attributes", "resource"), [
    pytest.param({"type": "MODIFIED", "object": {"kind": "Pod", "status": {"conditions": [{"message": "0/3"}]}}},
                 {}, CLUSTER, id="a-pod"),
    pytest.param({"message": "order placed", "note": "card", "kind": "Order"}, {}, CLUSTER, id="a-map-that-isnt-one"),
    pytest.param({"type": "Warning", "object": {"note": None, "reason": "BackOff"}}, {}, CLUSTER, id="no-kind"),
    pytest.param("Event BackOff: Back-off restarting failed container", {}, CLUSTER, id="a-string"),
    pytest.param("message", {"k8s.event.uid": "e-3"}, CLUSTER, id="receiver-attributes-without-an-object"),
    pytest.param("message", {}, {**CLUSTER, "k8s.object.kind": "Pod"}, id="an-object-without-event-attributes"),
])
def test_other_logs_carry_no_event(body, attributes, resource):
    assert k8s_event_source(body, attributes, resource) is None
    assert k8s_event(body, attributes, resource, "", 0, AT) is None
