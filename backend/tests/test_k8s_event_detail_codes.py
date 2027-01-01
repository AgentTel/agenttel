"""Which of Kubernetes' own fixed phrases a k8s Event's message held, kept as codes on the event
(platform/telemetry_store/k8s.py): the phrases of a closed list, each under the reason Kubernetes writes it with,
matched exactly as Kubernetes writes them. The text itself is kept nowhere. No database.

The Events are built as the OpenTelemetry Collector's k8sobjects and k8s_events receivers send them
(tests/kit/otlp_k8s_collector.py), read as log ingest reads a record, and given to ``k8s_event``. Messages are
Kubernetes' format strings with names of the tests' own.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest

from agenttel_server.api.otlp_values import any_value, flat_attributes, resource_as_text
from agenttel_server.models.otlp import ExportLogsServiceRequest
from agenttel_server.models.telemetry_store import K8sEvent
from agenttel_server.platform.telemetry_store.k8s import k8s_event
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

AT = datetime(2026, 12, 20, 15, 50, tzinfo=timezone.utc)
POD = "checkout-98d569fc7-bcgnq"
PREEMPTION = "preemption: 0/3 nodes are available: 3 Preemption is not helpful for scheduling."


def _events(payload: dict) -> list[K8sEvent | None]:
    """Each record of an OTLP JSON logs payload read as log ingest reads it, and the k8s Event it carries."""
    found = []
    for resource_logs in ExportLogsServiceRequest.model_validate(payload).resource_logs:
        resource = resource_as_text(resource_logs.resource.attributes)
        for scope_logs in resource_logs.scope_logs:
            for record in scope_logs.log_records:
                body = any_value(record.body) if record.body is not None else None
                found.append(k8s_event(
                    body, flat_attributes(record.attributes), resource, record.severity_text or "",
                    record.severity_number or 0, AT,
                ))
    return found


def _received(reason: str, message: object, uid: str = "e-recv") -> tuple[dict, dict]:
    """The k8s_events receiver's (resource, record) for an Event of ``reason``: the kit's, its reason set."""
    resource, record = k8s_events_record(uid, message=message, at=AT, severity=("Warning", 13))
    attributes = [
        {"key": a["key"], "value": {"stringValue": reason}} if a["key"] == "k8s.event.reason" else a
        for a in record["attributes"]
    ]
    return resource, {**record, "attributes": attributes}


def _codes(event: K8sEvent | None) -> object:
    assert event is not None
    return event.model_dump().get("detail_codes")


def _received_codes(reason: str, message: object) -> object:
    resource, record = _received(reason, message)
    [event] = _events(logs((resource, [record])))
    return _codes(event)


def _body_codes(body: dict) -> object:
    [event] = _events(logs((CLUSTER, [body_record(body, at=AT)])))
    return _codes(event)


# --- each listed phrase ----------------------------------------------------------------------------------------

# (reason, message as Kubernetes writes it, the codes it holds). One case a row of the list; the code of
# ``connection_refused`` comes with the probe's own, since the kubelet writes it only in a probe's output.
LISTED = [
    ("ScalingReplicaSet", "Scaled up replica set checkout-98d569fc7 from 0 to 3", ["scaled_up_from_zero"]),
    ("FailedScheduling", f"0/3 nodes are available: 3 Insufficient cpu. {PREEMPTION}", ["insufficient_cpu"]),
    ("FailedScheduling", f"0/3 nodes are available: 3 Insufficient memory. {PREEMPTION}", ["insufficient_memory"]),
    ("FailedScheduling", "0/3 nodes are available: 1 Insufficient ephemeral-storage, 2 node(s) had untolerated "
     "taint(s).", ["insufficient_ephemeral_storage"]),
    ("FailedScheduling", f"0/3 nodes are available: 3 Too many pods. {PREEMPTION}", ["too_many_pods"]),
    ("FailedScheduling", f"0/1 nodes are available: 1 node(s) were unschedulable. {PREEMPTION}",
     ["nodes_unschedulable"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't match Pod's node affinity/selector.",
     ["node_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't match scheduler-enforced node affinity.",
     ["scheduler_node_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: pod affinity terms conflict.", ["pod_affinity_terms_conflict"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't match pod affinity rules.",
     ["pod_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't match pod anti-affinity rules.",
     ["pod_anti_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't satisfy existing pods anti-affinity rules.",
     ["pod_anti_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't have free ports for the requested pod ports.",
     ["no_free_ports"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't match PersistentVolume's node affinity.",
     ["volume_node_affinity_not_matched"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) didn't find available persistent volumes to bind.",
     ["no_persistent_volumes_to_bind"]),
    ("FailedScheduling", "0/3 nodes are available: 3 node(s) unavailable due to PersistentVolumeClaim with "
     "ReadWriteOncePod access mode already in-use by another pod.", ["read_write_once_pod_claim_in_use"]),
    ("FailedScheduling", f"0/3 nodes are available: pod has unbound immediate PersistentVolumeClaims. {PREEMPTION}",
     ["unbound_persistent_volume_claims"]),
    ("FailedScheduling", '0/3 nodes are available: persistentvolumeclaim "data" not found.',
     ["persistent_volume_claim_not_found"]),
    ("FailedScheduling", '0/3 nodes are available: persistentvolumeclaim "data" is being deleted.',
     ["persistent_volume_claim_being_deleted"]),
    ("FailedScheduling", '0/3 nodes are available: persistentvolumeclaim "data" bound to non-existent '
     'persistentvolume "pv-data".', ["persistent_volume_claim_bound_to_non_existent_volume"]),
    ("FailedScheduling", "0/3 nodes are available: waiting for ephemeral volume controller to create the "
     'persistentvolumeclaim "checkout-1-scratch".', ["waiting_for_ephemeral_volume_claim"]),
    ("Evicted", "The node was low on resource: memory. Threshold quantity: 100Mi, available: 80Ki. Container app "
     "was using 900Ki, request is 64Mi, has larger consumption of memory. ", ["node_low_on_memory"]),
    ("Evicted", "The node was low on resource: ephemeral-storage. Threshold quantity: 1Gi, available: 512Mi. ",
     ["node_low_on_ephemeral_storage"]),
    ("FailedCreate", f'Error creating: pods "{POD}" is forbidden: exceeded quota: shop-quota, requested: '
     "limits.memory=2Gi, used: limits.memory=7Gi, limited: limits.memory=8Gi", ["exceeded_quota"]),
    ("BackOff", 'Back-off pulling image "registry.example/shop/checkout:1.4.3"', ["back_off_pulling_image"]),
    ("BackOff", f"Back-off restarting failed container app in pod {POD}_shop(0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b)",
     ["back_off_restarting_failed_container"]),
    ("Failed", 'Failed to pull image "registry.example/shop/checkout:1.4.3": rpc error: code = NotFound desc = '
     "failed to pull and unpack image", ["failed_to_pull_image"]),
    ("Failed", "Error: ErrImagePull", ["err_image_pull"]),
    ("Failed", "Error: ImagePullBackOff", ["image_pull_back_off"]),
    ("Failed", "Error: ErrImageNeverPull", ["err_image_never_pull"]),
    ("Failed", "Error: CreateContainerConfigError", ["create_container_config_error"]),
    ("Failed", "Error: couldn't find key LOG_LEVEL in ConfigMap shop/checkout-config", ["key_not_found"]),
    ("Failed", 'Error: configmap "checkout-config" not found', ["configmap_not_found"]),
    ("Failed", 'Error: secret "checkout-db" not found', ["secret_not_found"]),
    ("ErrImageNeverPull", 'Container image "registry.example/shop/checkout:1.4.3" is not present with pull policy '
     "of Never", ["err_image_never_pull"]),
    ("ErrImageNeverPull", "Error: ErrImageNeverPull", ["err_image_never_pull"]),
    ("Unhealthy", "Readiness probe failed: HTTP probe failed with statuscode: 503", ["readiness_probe_failed"]),
    ("Unhealthy", "Readiness probe errored and resulted in unknown state: rpc error: code = Unknown",
     ["readiness_probe_errored"]),
    ("Unhealthy", "Liveness probe failed: HTTP probe failed with statuscode: 500", ["liveness_probe_failed"]),
    ("Unhealthy", "Liveness probe errored and resulted in unknown state: rpc error: code = Unknown",
     ["liveness_probe_errored"]),
    ("Unhealthy", "Startup probe failed: HTTP probe failed with statuscode: 503", ["startup_probe_failed"]),
    ("Unhealthy", "Startup probe errored and resulted in unknown state: rpc error: code = Unknown",
     ["startup_probe_errored"]),
    ("Unhealthy", 'Readiness probe failed: Get "http://10.1.2.3:8080/ready": dial tcp 10.1.2.3:8080: connect: '
     "connection refused", ["connection_refused", "readiness_probe_failed"]),
    ("Killing", "Stopping container app", ["stopping_container"]),
    ("Killing", "Container app failed liveness probe, will be restarted", ["liveness_probe_failed"]),
    ("Killing", "Container app failed startup probe, will be restarted", ["startup_probe_failed"]),
]


@pytest.mark.parametrize(("reason", "message", "codes"), LISTED, ids=[f"{r}-{'+'.join(c)}" for r, _, c in LISTED])
def test_each_listed_phrase_gives_its_code(reason, message, codes):
    assert len({code for _, _, listed in LISTED for code in listed}) == 41  # a case for each of the 41 codes
    assert _received_codes(reason, message) == codes


# --- which text -----------------------------------------------------------------------------------------------

SCHEDULER = f"0/3 nodes are available: 1 Insufficient memory, 2 Insufficient cpu. {PREEMPTION}"
SCHEDULER_CODES = ["insufficient_cpu", "insufficient_memory"]


def test_the_codes_come_from_each_events_own_text_field():
    core = core_event("e-core", message=SCHEDULER, reason="FailedScheduling", pod=POD)
    v1 = events_v1("e-v1", note=SCHEDULER, reason="FailedScheduling", type_="Warning")
    assert _body_codes(watched(core)) == SCHEDULER_CODES  # core/v1 ``message``, watch mode
    assert _body_codes(pulled(core)) == SCHEDULER_CODES  # pull mode
    assert _body_codes(watched(v1)) == SCHEDULER_CODES  # events.k8s.io/v1 ``note``
    assert _body_codes(pulled(v1)) == SCHEDULER_CODES
    assert _received_codes("FailedScheduling", SCHEDULER) == SCHEDULER_CODES  # the k8s_events receiver's body

    # Each shape's own field only: a core/v1 Event's ``note``, an events.k8s.io/v1 Event's ``message``.
    core_with_a_note = {k: v for k, v in core.items() if k != "message"} | {"note": SCHEDULER}
    v1_with_a_message = {k: v for k, v in v1.items() if k != "note"} | {"message": SCHEDULER}
    assert _body_codes(watched(core_with_a_note)) == []
    assert _body_codes(watched(v1_with_a_message)) == []

    # A listed phrase in another field of the Event, none in its text.
    elsewhere = core_event(
        "e-else", message="Scheduling", reason="FailedScheduling", pod=POD, action="Insufficient cpu",
        related={"kind": "Node", "name": "Insufficient cpu"},
    )
    elsewhere["involvedObject"] = {**elsewhere["involvedObject"], "fieldPath": "spec.containers{Insufficient cpu}"}
    elsewhere["metadata"] = {**elsewhere["metadata"], "annotations": {"note": f"3 Insufficient cpu. {PREEMPTION}"}}
    assert _body_codes(watched(elsewhere)) == []
    assert _body_codes(pulled(elsewhere)) == []
    resource, record = _received("FailedScheduling", "Scheduling")
    record["attributes"] = [*record["attributes"], {"key": "k8s.event.action", "value": {"stringValue":
                            "Insufficient cpu"}}]
    [event] = _events(logs((resource, [record])))
    assert _codes(event) == []


def test_one_message_gives_every_code_it_holds_sorted_and_once():
    taints = (
        "0/5 nodes are available: 1 Insufficient memory, 1 node(s) had untolerated taint(s), "
        "1 node(s) were unschedulable, 2 Insufficient cpu. no new claims to deallocate, preemption: 0/5 nodes are "
        "available: 2 No preemption victims found for incoming pod, 3 Preemption is not helpful for scheduling."
    )
    assert _received_codes("FailedScheduling", taints) == [
        "insufficient_cpu", "insufficient_memory", "nodes_unschedulable",
    ]
    twice = "0/3 nodes are available: 3 Insufficient cpu. preemption: 0/3 nodes are available: 3 Insufficient cpu."
    assert _received_codes("FailedScheduling", twice) == ["insufficient_cpu"]
    # client-go's aggregator prefix, once, before a "starts" phrase and a "has" one.
    assert _received_codes("Killing", "(combined from similar events): Stopping container x") == [
        "stopping_container",
    ]
    assert _received_codes("Unhealthy", "(combined from similar events): Readiness probe failed: Get "
                           '"http://10.1.2.3:8080/": dial tcp 10.1.2.3:8080: connect: connection refused') == [
        "connection_refused", "readiness_probe_failed",
    ]
    assert _received_codes("FailedCreate", '(combined from similar events): Error creating: pods "x" is forbidden: '
                           "exceeded quota: q, requested: pods=1, used: pods=10, limited: pods=10") == ["exceeded_quota"]


# --- nothing but the list -------------------------------------------------------------------------------------

NOTHING = [
    pytest.param("Failed", "0/3 nodes are available: 3 Insufficient cpu.", id="scheduler-phrase-under-Failed"),
    pytest.param("NoRoom", "0/3 nodes are available: 3 Insufficient cpu.", id="scheduler-phrase-under-a-custom-reason"),
    pytest.param("failedScheduling", "0/3 nodes are available: 3 Insufficient cpu.", id="reason-in-another-case"),
    pytest.param("Unhealthy", "Back-off restarting failed container app in pod x", id="BackOff-phrase-under-Unhealthy"),
    pytest.param("Failed", 'Readiness probe failed: Get "http://x/": connect: connection refused',
                 id="probe-phrases-under-Failed"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 insufficient cpu.", id="insufficient-lower-case"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 Insufficient CPU.", id="cpu-upper-case"),
    pytest.param("BackOff", "back-off restarting failed container app in pod x", id="back-off-lower-case"),
    pytest.param("Unhealthy", "readiness probe failed: HTTP probe failed with statuscode: 503",
                 id="readiness-lower-case"),
    pytest.param("Failed", "Error: errimagepull", id="errimagepull-lower-case"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 Insufficient cpu.example.com/gpu.",
                 id="extended-resource-starting-cpu-dot"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 Insufficient cpu.example.com/gpu, 1 node(s) had "
                 "untolerated taint(s).", id="extended-resource-then-a-comma"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 Insufficient nvidia.com/gpu.",
                 id="another-extended-resource"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 Insufficient cpus.", id="insufficient-cpus"),
    pytest.param("ScalingReplicaSet", "Scaled up replica set x from 10 to 11", id="scaled-up-from-10"),
    pytest.param("ScalingReplicaSet", "Scaled up replica set x from 0 to 0", id="scaled-up-from-0-to-0"),
    pytest.param("ScalingReplicaSet", "Scaled up replica set x from 0 to 03", id="scaled-to-a-leading-zero"),
    pytest.param("ScalingReplicaSet", "Scaled down replica set x from 1 to 0", id="scaled-down"),
    pytest.param("ScalingReplicaSet", "Scaled up replica set x to 3", id="older-scaled-up-form"),
    pytest.param("ScalingReplicaSet", "Scaled up replica set  from 0 to 3", id="scaled-up-no-name"),
    pytest.param("FailedScheduling", "0/3 nodes are available: 3 node(s) had volume node affinity conflict.",
                 id="older-volume-affinity-form"),
    pytest.param("Failed", "Error: NotErrImagePull", id="ErrImagePull-with-a-letter-before"),
    pytest.param("Failed", "Error: ErrImagePullX", id="ErrImagePull-with-a-letter-after"),
    pytest.param("Failed", "Error: ErrImagePull_2", id="ErrImagePull-with-an-underscore-after"),
    pytest.param("Failed", "Error: 1ImagePullBackOff", id="ImagePullBackOff-with-a-digit-before"),
    pytest.param("Failed", "Error: CreateContainerConfigErrors", id="CreateContainerConfigError-plural"),
    pytest.param("Failed", 'Error: configmaps "checkout-config" not found', id="the-api-servers-plural-configmaps"),
    pytest.param("Failed", 'Error: secret "" not found', id="secret-with-no-name"),
    pytest.param("FailedScheduling", '0/3 nodes are available: persistentvolumeclaim "a"b" not found.',
                 id="claim-name-with-a-quote"),
    pytest.param("Killing", "Container app: Stopping container app", id="stopping-container-not-at-the-start"),
    pytest.param("Unhealthy", "Container app: Readiness probe failed: HTTP probe failed with statuscode: 503",
                 id="probe-phrase-not-at-the-start"),
    pytest.param("Unhealthy", "(combined from similar events): (combined from similar events): Readiness probe "
                 "failed: x", id="two-aggregator-prefixes"),
    pytest.param("Unhealthy", "Readiness probe failed:x", id="probe-phrase-without-its-space"),
    pytest.param("BackOff", "Back-off restarting failed container", id="kits-default-no-container-name"),
    pytest.param("BackOff", "the queue is full, try again later", id="free-text"),
    pytest.param("BackOff", "", id="empty-text"),
    pytest.param("BackOff", {"text": "Back-off restarting failed container app in pod x"}, id="a-map-body"),
    pytest.param("BackOff", ["Back-off restarting failed container app in pod x"], id="a-list-body"),
    pytest.param("BackOff", 7, id="a-number-body"),
]


@pytest.mark.parametrize(("reason", "text"), NOTHING)
def test_nothing_but_the_list_gives_a_code(reason, text):
    """A phrase under another reason, in another case, close to a listed one, or not where the list says; an
    empty or non-string text: no code."""
    assert _received_codes(reason, text) == []
    if isinstance(text, str):
        assert _body_codes(watched(core_event("e-core", message=text, reason=reason, pod=POD))) == []


def test_an_event_with_no_text_has_no_code():
    no_message = {k: v for k, v in core_event("e-core", reason="BackOff", pod=POD).items() if k != "message"}
    assert _body_codes(watched(no_message)) == []
    resource, record = _received("BackOff", "x")
    [event] = _events(logs((resource, [{k: v for k, v in record.items() if k != "body"}])))
    assert _codes(event) == []


# --- the text itself is kept nowhere ---------------------------------------------------------------------------


def _marked(mark: str) -> list[tuple[str, str, list[str]]]:
    """Messages that hold listed phrases and ``mark`` as a name, a key and a value."""
    return [
        ("FailedCreate", f'Error creating: pods "{mark}" is forbidden: exceeded quota: {mark}, requested: '
         f"{mark}=2Gi, used: limits.memory={mark}, limited: limits.memory=8Gi", ["exceeded_quota"]),
        ("Failed", f"Error: couldn't find key {mark} in ConfigMap shop/{mark}", ["key_not_found"]),
        ("Failed", f'Error: secret "{mark}" not found', ["secret_not_found"]),
        ("FailedScheduling", f'0/3 nodes are available: 1 Insufficient cpu, 2 node(s) had untolerated taint(s) '
         f'{{{mark}: {mark}}}. persistentvolumeclaim "{mark}" bound to non-existent persistentvolume "{mark}".',
         ["insufficient_cpu", "persistent_volume_claim_bound_to_non_existent_volume"]),
        ("BackOff", f'Back-off pulling image "registry.example/{mark}:1.4.3"', ["back_off_pulling_image"]),
        ("Unhealthy", f'Readiness probe failed: Get "http://{mark}:8080/ready?{mark}={mark}": dial tcp '
         "10.1.2.3:8080: connect: connection refused", ["connection_refused", "readiness_probe_failed"]),
        ("Killing", f"Container {mark} failed liveness probe, will be restarted", ["liveness_probe_failed"]),
    ]


def test_a_marked_text_is_in_no_field_of_the_event():
    mark = f"mark-{uuid.uuid4().hex}"
    for i, (reason, message, codes) in enumerate(_marked(mark)):
        core = core_event(f"e-{i}", message=message, reason=reason, pod=POD)
        v1 = events_v1(f"e-v1-{i}", note=message, reason=reason, type_="Warning")
        resource, record = _received(reason, message, uid=f"e-recv-{i}")
        events = _events(logs(
            (CLUSTER, [body_record(watched(core), at=AT), body_record(pulled(v1), at=AT)]), (resource, [record]),
        ))
        assert len(events) == 3
        for event in events:
            assert _codes(event) == codes, (reason, event)
            assert mark not in event.model_dump_json(), (reason, event)


# --- the model -------------------------------------------------------------------------------------------------


def test_an_event_holds_only_listed_codes():
    fields = {"uid": "u1", "reason": "FailedScheduling", "seen_at": AT}
    given = ["zzz", "insufficient_cpu", "exceeded_quota", "insufficient_cpu", "Insufficient cpu"]
    assert K8sEvent(**{**fields, "detail_codes": given}).model_dump().get("detail_codes") == [
        "exceeded_quota", "insufficient_cpu",
    ]
    assert K8sEvent(**fields).model_dump().get("detail_codes") == []
    assert K8sEvent(**{**fields, "detail_codes": [" insufficient_cpu", "", 3, None]}).model_dump().get(
        "detail_codes",
    ) == []
    # As read back from JSON, the same.
    event = K8sEvent(**{**fields, "detail_codes": ["insufficient_memory", "insufficient_cpu"]})
    assert K8sEvent.model_validate_json(event.model_dump_json()).model_dump().get("detail_codes") == [
        "insufficient_cpu", "insufficient_memory",
    ]
