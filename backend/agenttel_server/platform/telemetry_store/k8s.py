"""k8s resources: which object a resource describes, and the workload it belongs to. Shared by ingest and the stores.

The OTel Collector's k8s_cluster and kubeletstats receivers send metrics whose resource names a k8s object by
its attributes (OTel's semantic conventions). Metrics ingest keeps them as k8s points: every metric of a resource
with no service.name, and a k8s.* or container.* gauge or sum of one with a service.name (the k8sattributes
processor gives a pod's and a container's metrics one; a histogram there is the service's). The object, the
most specific first:

    k8s.container.name ──▶ container    (with the pod's k8s.pod.name, k8s.namespace.name, k8s.node.name)
    k8s.volume.name ─────▶ volume       (kubeletstats, with the pod's attributes)
    k8s.pod.name ────────▶ pod
    k8s.replicaset.name, k8s.job.name, k8s.cronjob.name, k8s.deployment.name,
    k8s.statefulset.name, k8s.daemonset.name, k8s.hpa.name ──▶ that kind
    any other k8s.<kind>.name (k8s.resourcequota.name, ...) ──▶ <kind>, the first by key
    k8s.node.name ───────▶ node
    k8s.namespace.name ──▶ namespace
    none of these ───────▶ None: not a k8s object (k8s.cluster.name names none)

The *workload* is the owner, which can differ: a pod's resource from the k8sattributes processor can name
both its ReplicaSet and its Deployment (the Deployment is the workload), and a Job's pod its Job and its
CronJob (the CronJob is). Kinds are the words in the attribute keys, lower case. An empty value counts
as absent. Spans carry the same attributes when the k8sattributes processor adds them: their resource
names the namespace and workload a service runs in (span_workload).

k8s Events arrive as logs, in three shapes (k8s_event):

    k8sobjects receiver, watch mode ──▶ body {"type": "ADDED"|"MODIFIED"|"DELETED", "object": <Event>}
    k8sobjects receiver, pull mode ───▶ body <Event>
    k8s_events receiver ──────────────▶ body the message; k8s.event.* log attributes, k8s.object.* resource

An <Event> is core/v1 (involvedObject, message, count) or events.k8s.io/v1 (regarding, note,
deprecatedCount, series.count). An event's message text (message, note, or the k8s_events receiver's body)
is kept in neither place, the event or its log (event_log_body): it can hold anything a probe or a controller
prints. An event's object kind is its k8s Kind, lower case ("pod", "horizontalpodautoscaler"), not always the
word a metric's resource uses ("hpa").

The text is read once, at ingest, for a closed list of phrases (event_detail_codes), and only their codes are
kept, as the event's detail_codes:

    core/v1 Event (involvedObject) ───▶ its message
    events.k8s.io/v1 Event ───────────▶ its note
    k8s_events receiver ──────────────▶ the record's body, when it is a string

The list (K8S_EVENT_DETAIL_PHRASES) holds Kubernetes' own fixed phrases, each under the reason Kubernetes writes
it with, matched exactly as Kubernetes writes it: the reason and the phrase, case and all. Nothing else of the
text is kept. Each code is what Kubernetes wrote, not a judgement of it: insufficient_cpu says the scheduler's
message held "Insufficient cpu", not that CPU was the problem.

An event keeps when it first happened, as Kubernetes reports it (k8s keeps an Event about an hour, so its
observations only say when it was last seen), the first of these that is a time from 1970 on:

    core/v1 ───────────▶ firstTimestamp, eventTime, metadata.creationTimestamp
    events.k8s.io/v1 ──▶ deprecatedFirstTimestamp, eventTime, metadata.creationTimestamp
    k8s_events ────────▶ k8s.event.start_time (the Event's creationTimestamp, in Go's time.String() form,
                         such as "2026-12-20 15:48:51 +0000 UTC")

in RFC 3339 or Go's form, with or without a fraction. With none, or one after the record's time, it is the
record's time.

A Deployment's ReplicaSets and pods are named after it. The Deployment controller names each ReplicaSet it makes
after the Deployment and the hash of its pod template (kubernetes pkg/controller/deployment/sync.go
generateReplicaSetName, pkg/controller/controller_utils.go ComputeHash), and the ReplicaSet controller has the API
server name each pod after the ReplicaSet (controller_utils.go getPodsPrefix: generateName "<replicaset>-";
k8s.io/apiserver pkg/storage/names: a base cut to 58 characters, then 5 random ones):

    Deployment d ──▶ ReplicaSet d[:253 - 1 - len(hash)] + "-" + hash   (hash: SafeEncodeString of the decimal
                                                                       text of a 32-bit FNV-1a sum)
    ReplicaSet rs ─▶ pod (rs + "-")[:58] + 5 of GENERATED_NAME_CHARS

SafeEncodeString (k8s.io/apimachinery pkg/util/rand) maps each character c to GENERATED_NAME_CHARS[ord(c) % 27],
which makes the ten digits "4 5 6 7 8 9 b c d f": a pod-template-hash is 1 to 10 of those (POD_TEMPLATE_HASH_CHARS).
A last segment with any other character ("api-v2", "redis-master", "web-xyz", all digits) is no hash.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from agenttel_server.models.telemetry_store import (
    MAX_K8S_EVENT_COUNT,
    K8sBucket,
    K8sEvent,
    K8sEventDetailCode,
    K8sMetricPoint,
    K8sMetricSeries,
    K8sPodQuery,
    K8sPodWorkload,
    K8sPodWorkloads,
    K8sSeries,
    K8sSeriesQuery,
    K8sWorkloadEvent,
    K8sWorkloadEventQuery,
    ServiceCluster,
    ServiceWorkload,
)
from agenttel_server.platform.telemetry_store.attributes import read_back_all

CLUSTER_KEY = "k8s.cluster.name"
NAMESPACE_KEY = "k8s.namespace.name"
POD_KEY = "k8s.pod.name"
NODE_KEY = "k8s.node.name"

# The object a resource describes, the most specific first. Any other k8s.<kind>.name key goes after
# these and before the node and the namespace (_OBJECT_TAIL).
K8S_OBJECT_KEYS: tuple[tuple[str, str], ...] = (
    ("k8s.container.name", "container"),
    ("k8s.volume.name", "volume"),
    (POD_KEY, "pod"),
    ("k8s.replicaset.name", "replicaset"),
    ("k8s.job.name", "job"),
    ("k8s.cronjob.name", "cronjob"),
    ("k8s.deployment.name", "deployment"),
    ("k8s.statefulset.name", "statefulset"),
    ("k8s.daemonset.name", "daemonset"),
    ("k8s.hpa.name", "hpa"),
    (NODE_KEY, "node"),
    (NAMESPACE_KEY, "namespace"),
)
_OBJECT_TAIL = 2  # the node and the namespace come after any other k8s.<kind>.name
# The workload a pod belongs to: the owner first.
K8S_WORKLOAD_KEYS: tuple[tuple[str, str], ...] = (
    ("k8s.deployment.name", "deployment"),
    ("k8s.statefulset.name", "statefulset"),
    ("k8s.daemonset.name", "daemonset"),
    ("k8s.cronjob.name", "cronjob"),
    ("k8s.job.name", "job"),
    ("k8s.replicaset.name", "replicaset"),
)
# Kinds whose object is in a pod: their points name the pod.
POD_KINDS = frozenset({"container", "volume", "pod"})

_OTHER_NAME_KEY = re.compile(r"^k8s\.([a-z0-9_]+)\.name$")
_METRIC_KIND = re.compile(r"^k8s\.([a-z0-9_]+)\.")  # k8s.pod.phase: "pod"
_KNOWN_KEYS = frozenset({key for key, _ in K8S_OBJECT_KEYS} | {CLUSTER_KEY})


class K8sObject(NamedTuple):
    """The k8s object a resource describes, and where it is."""

    cluster: str
    namespace: str
    kind: str
    name: str
    pod: str  # the pod of a container, volume or pod; "" otherwise
    node: str
    workload_kind: str  # "" when the resource names no workload
    workload_name: str


def _value(resource: Mapping[str, str], key: str) -> str:
    value = resource.get(key)
    return value if isinstance(value, str) else ""


def _object_kind(resource: Mapping[str, str]) -> tuple[str, str] | None:
    """(kind, name) of the most specific object the resource names."""
    head, tail = K8S_OBJECT_KEYS[:-_OBJECT_TAIL], K8S_OBJECT_KEYS[-_OBJECT_TAIL:]
    for key, kind in head:
        if name := _value(resource, key):
            return kind, name
    for key in sorted(resource):
        match = _OTHER_NAME_KEY.match(key)
        if match and key not in _KNOWN_KEYS and (name := _value(resource, key)):
            return match.group(1), name
    for key, kind in tail:
        if name := _value(resource, key):
            return kind, name
    return None


def k8s_workload(resource: Mapping[str, str]) -> tuple[str, str]:
    """(kind, name) of the workload the resource belongs to (K8S_WORKLOAD_KEYS, the owner first), ("", "")
    for none."""
    for key, kind in K8S_WORKLOAD_KEYS:
        if name := _value(resource, key):
            return kind, name
    return "", ""


def span_workload(resource: Mapping[str, str]) -> tuple[str, str, str, str] | None:
    """(cluster, namespace, workload kind, workload name) a span's resource names, as the k8sattributes
    processor adds them; None when it names no namespace and no workload. ClickHouse's service_workloads
    view (migration 0008) is this rule in SQL."""
    namespace = _value(resource, NAMESPACE_KEY)
    workload_kind, workload_name = k8s_workload(resource)
    if not namespace and not workload_kind:
        return None
    return _value(resource, CLUSTER_KEY), namespace, workload_kind, workload_name


def assemble_workloads(seen: Iterable[tuple[str, Mapping[str, str], datetime]]) -> list[ServiceWorkload]:
    """Per (service, cluster, namespace, workload) the newest time among ``seen`` (service, span resource,
    time) whose resource names it (span_workload), ordered by service, cluster, namespace, workload kind and
    name, each in byte order."""
    newest: dict[tuple[str, str, str, str, str], datetime] = {}
    for service, resource, when in seen:
        place = span_workload(resource)
        if place is not None:
            key = (service, *place)
            newest[key] = max(newest.get(key, when), when)
    return [
        ServiceWorkload(
            service_name=service, cluster=cluster, namespace=namespace, workload_kind=kind, workload_name=name,
            last_seen=when,
        )
        for (service, cluster, namespace, kind, name), when in sorted(newest.items())
    ]


def k8s_object(resource: Mapping[str, str]) -> K8sObject | None:
    """The k8s object a resource's attributes (as text) describe; None when they name none."""
    found = _object_kind(resource)
    if found is None:
        return None
    kind, name = found
    workload_kind, workload_name = k8s_workload(resource)
    return K8sObject(
        cluster=_value(resource, CLUSTER_KEY),
        namespace=_value(resource, NAMESPACE_KEY),
        kind=kind,
        name=name,
        pod=_value(resource, POD_KEY) if kind in POD_KINDS else "",
        node=_value(resource, NODE_KEY),
        workload_kind=workload_kind,
        workload_name=workload_name,
    )


def k8s_metric_object(resource: Mapping[str, str], metric_name: str) -> K8sObject | None:
    """The k8s object a metric's points describe: a metric named ``k8s.<kind>.…``, where <kind> is one of
    K8S_OBJECT_KEYS' kinds and the resource names that kind's object, describes that object (a ``k8s.pod.*``
    metric its pod, though the k8s_cluster receiver sends a pod's phase on its container's resource; a
    ``k8s.node.*`` metric its node). Any other describes the resource's most specific object (k8s_object).
    The cluster, namespace, node and workload are the resource's either way; None when it names no object."""
    target = k8s_object(resource)
    match = _METRIC_KIND.match(metric_name)
    if target is None or match is None or match.group(1) == target.kind:
        return target
    kind = match.group(1)
    for key, known in K8S_OBJECT_KEYS:
        if known == kind and (name := _value(resource, key)):
            return target._replace(kind=kind, name=name, pod=_value(resource, POD_KEY) if kind in POD_KINDS else "")
    return target


def attributes_text(attributes: Mapping[str, object]) -> str:
    """A point's attributes as the stores keep them, values as they come back (attributes.read_back): compact
    JSON with sorted keys and ASCII escapes, so the same attributes are the same text, and text sorts the same
    in every store. "{}" for none."""
    return json.dumps(read_back_all(attributes), separators=(",", ":"), sort_keys=True)


# k8s Event types; a k8s_events record says its type in the severity text, or a warning by its number.
_EVENT_TYPES = {"normal": "Normal", "warning": "Warning"}
_WARN_SEVERITY = 13


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _map(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _count(*candidates: object) -> int:
    """The first whole number among the candidates, held to 1..2^31-1; 1 when there is none."""
    for value in candidates:
        if isinstance(value, bool):
            continue
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, int):
            return min(max(value, 1), MAX_K8S_EVENT_COUNT)
    return 1


# RFC 3339, as the k8s API writes its times ("2026-12-20T15:48:51Z", "...51.123456Z", "...51+01:00"), and Go's
# time.String() ("2026-12-20 15:48:51 +0000 UTC", "...51.123456789 +0000 UTC"), as the k8s_events receiver does.
_RFC3339 = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(?:([Zz])|([+-])(\d{2}):(\d{2}))",
)
_GO_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))? ([+-])(\d{2})(\d{2}) [A-Za-z0-9+-]+",
)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _time(value: object) -> datetime | None:
    """A time Kubernetes reports, in UTC (to the microsecond); None when it isn't one of the two forms, or is
    before 1970 (Go's zero time, 0001-01-01, among them)."""
    if not isinstance(value, str):
        return None
    if match := _RFC3339.fullmatch(value):
        year, month, day, hour, minute, second, fraction, zulu, sign, off_h, off_m = match.groups()
        if zulu:
            sign, off_h, off_m = "+", "00", "00"
    elif match := _GO_TIME.fullmatch(value):
        year, month, day, hour, minute, second, fraction, sign, off_h, off_m = match.groups()
    else:
        return None
    try:
        offset = timedelta(hours=int(off_h), minutes=int(off_m)) * (-1 if sign == "-" else 1)
        micros = int((fraction or "0").ljust(6, "0")[:6])
        when = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), micros, tzinfo=timezone(offset),
        )
        when = when.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return when if when >= _EPOCH else None


def _first_time(*candidates: object) -> datetime | None:
    """The first candidate that is a time (_time)."""
    for value in candidates:
        if (when := _time(value)) is not None:
            return when
    return None


# Where an Event's text is: core/v1's message, events.k8s.io/v1's note.
EVENT_TEXT_KEYS = frozenset({"message", "note"})
# How a log record carries a k8s Event (k8s_event_source).
K8SOBJECTS = "k8sobjects"
K8S_EVENTS_RECEIVER = "k8s_events"


def _carried_event(body: object) -> Mapping[str, object] | None:
    """The Event a k8sobjects body carries, in watch mode (any watch type) or pull mode; None for anything else."""
    body = _map(body)
    watched = _map(body.get("object"))
    if watched.get("kind") == "Event":
        return watched
    return body if body.get("kind") == "Event" else None


def k8s_event_source(body: object, attributes: Mapping[str, object], resource: Mapping[str, str]) -> str | None:
    """How a log record carries a k8s Event: K8SOBJECTS (its body is one, or a watch event holding one, whatever
    the watch type and whether or not it names a uid), K8S_EVENTS_RECEIVER (``k8s.event.uid`` or
    ``k8s.event.reason`` among its attributes and ``k8s.object.kind`` on its resource: its body is the message),
    or None. The one test of what is an Event: k8s_event reads only records this names, and log ingest keeps the
    text of those out of the log (event_log_body). It reads no text."""
    if _carried_event(body) is not None:
        return K8SOBJECTS
    if (attributes.get("k8s.event.uid") or attributes.get("k8s.event.reason")) and _value(resource, "k8s.object.kind"):
        return K8S_EVENTS_RECEIVER
    return None


def event_log_body(body: object, source: str) -> object:
    """The body a log record that carries a k8s Event (k8s_event_source) is stored with: a k8sobjects body
    without the Event's message and note (the watch event's ``object``'s, in watch mode), the rest as sent; the
    k8s_events receiver's, its message, as ""."""
    if source != K8SOBJECTS or not isinstance(body, Mapping):
        return ""
    if _map(body.get("object")).get("kind") == "Event":
        return {**body, "object": {k: v for k, v in _map(body["object"]).items() if k not in EVENT_TEXT_KEYS}}
    return {k: v for k, v in body.items() if k not in EVENT_TEXT_KEYS}


# Kubernetes' own fixed phrases in an Event's message, each under the reason Kubernetes writes it with, and the
# code kept for each (event_detail_codes). A phrase is matched case-sensitively, as Kubernetes writes it (the
# format strings of kubernetes/kubernetes, master and v1.36; a name is one or more characters that aren't '"').
# "starts" phrases may follow one "(combined from similar events): ", client-go's event aggregator's prefix
# (staging/src/k8s.io/client-go/tools/record/events_cache.go). Any other reason has no phrase.
_NAME = r'[^"]+'
_AGGREGATED = re.escape("(combined from similar events): ")


def _has(phrase: str) -> str:
    """The phrase anywhere in the text: its words as written, "<name>" a quoted name."""
    return re.escape(phrase).replace(re.escape("<name>"), _NAME)


def _starts(phrase: str) -> str:
    """The text starts with the phrase, after one aggregator prefix or none."""
    return rf"\A(?:{_AGGREGATED})?{re.escape(phrase)}"


def _word(word: str) -> str:
    """The word with no letter, digit or "_" either side."""
    return rf"(?<![A-Za-z0-9_]){re.escape(word)}(?![A-Za-z0-9_])"


def _resource(phrase: str) -> str:
    """The scheduler's "Insufficient <resource>", followed by ",", by "." and a space or the end, or by the end:
    an extended resource whose name starts the same (cpu.example.com/x) is another resource."""
    return rf"{re.escape(phrase)}(?=,|\.(?:\s|\Z)|\Z)"


_C = K8sEventDetailCode
_SCHEDULING = "FailedScheduling"  # pkg/scheduler/schedule_one.go
K8S_EVENT_DETAIL_PHRASES: tuple[tuple[str, K8sEventDetailCode, str], ...] = (
    # (reason, code, pattern)
    # pkg/controller/deployment/sync.go getNewReplicaSet: "Scaled up replica set %s from 0 to %d"
    ("ScalingReplicaSet", _C.scaled_up_from_zero, r"Scaled up replica set [^ ]+ from 0 to [1-9][0-9]*(?![0-9])"),
    # The scheduler's plugins, under pkg/scheduler/framework/plugins/ (the message: "0/%v nodes are available" and
    # each plugin's reasons, pkg/scheduler/framework/types.go). helper/resource_fit.go (noderesources/fit.go in
    # v1.36): "Insufficient cpu", "Insufficient memory", "Insufficient ephemeral-storage", "Too many pods"
    (_SCHEDULING, _C.insufficient_cpu, _resource("Insufficient cpu")),
    (_SCHEDULING, _C.insufficient_memory, _resource("Insufficient memory")),
    (_SCHEDULING, _C.insufficient_ephemeral_storage, _resource("Insufficient ephemeral-storage")),
    (_SCHEDULING, _C.too_many_pods, _has("Too many pods")),
    # nodeunschedulable/node_unschedulable.go ErrReasonUnschedulable
    (_SCHEDULING, _C.nodes_unschedulable, _has("node(s) were unschedulable")),
    # nodeaffinity/node_affinity.go ErrReasonPod, errReasonEnforced, errReasonConflict
    (_SCHEDULING, _C.node_affinity_not_matched, _has("node(s) didn't match Pod's node affinity/selector")),
    (_SCHEDULING, _C.scheduler_node_affinity_not_matched, _has(
        "node(s) didn't match scheduler-enforced node affinity",
    )),
    (_SCHEDULING, _C.pod_affinity_terms_conflict, _has("pod affinity terms conflict")),
    # interpodaffinity/filtering.go ErrReasonAffinityRulesNotMatch, ErrReasonAntiAffinityRulesNotMatch,
    # ErrReasonExistingAntiAffinityRulesNotMatch
    (_SCHEDULING, _C.pod_affinity_not_matched, _has("node(s) didn't match pod affinity rules")),
    (_SCHEDULING, _C.pod_anti_affinity_not_matched, _has("node(s) didn't match pod anti-affinity rules")),
    (_SCHEDULING, _C.pod_anti_affinity_not_matched, _has("node(s) didn't satisfy existing pods anti-affinity rules")),
    # nodeports/node_ports.go ErrReason
    (_SCHEDULING, _C.no_free_ports, _has("node(s) didn't have free ports for the requested pod ports")),
    # volumebinding/binder.go ErrReasonNodeConflict, ErrReasonBindConflict
    (_SCHEDULING, _C.volume_node_affinity_not_matched, _has("node(s) didn't match PersistentVolume's node affinity")),
    (_SCHEDULING, _C.no_persistent_volumes_to_bind, _has("node(s) didn't find available persistent volumes to bind")),
    # volumerestrictions/volume_restrictions.go ErrReasonReadWriteOncePodConflict
    (_SCHEDULING, _C.read_write_once_pod_claim_in_use, _has(
        "node(s) unavailable due to PersistentVolumeClaim with ReadWriteOncePod access mode already in-use by "
        "another pod",
    )),
    # volumebinding/volume_binding.go: PreFilter's "pod has unbound immediate PersistentVolumeClaims"; podHasPVCs:
    # the claim lister's not-found (apimachinery errors.NewNotFound "%s %q not found" with "persistentvolumeclaim",
    # staging/src/k8s.io/client-go/listers/core/v1/persistentvolumeclaim.go), "persistentvolumeclaim %q is being
    # deleted", "persistentvolumeclaim %q bound to non-existent persistentvolume %q", "waiting for ephemeral volume
    # controller to create the persistentvolumeclaim %q"
    (_SCHEDULING, _C.unbound_persistent_volume_claims, _has("pod has unbound immediate PersistentVolumeClaims")),
    (_SCHEDULING, _C.persistent_volume_claim_not_found, _has('persistentvolumeclaim "<name>" not found')),
    (_SCHEDULING, _C.persistent_volume_claim_being_deleted, _has('persistentvolumeclaim "<name>" is being deleted')),
    (_SCHEDULING, _C.persistent_volume_claim_bound_to_non_existent_volume, _has(
        'persistentvolumeclaim "<name>" bound to non-existent persistentvolume "<name>"',
    )),
    (_SCHEDULING, _C.waiting_for_ephemeral_volume_claim, _has(
        'waiting for ephemeral volume controller to create the persistentvolumeclaim "<name>"',
    )),
    # pkg/kubelet/eviction/helpers.go Reason "Evicted", nodeLowMessageFmt "The node was low on resource: %v. "
    ("Evicted", _C.node_low_on_memory, _has("The node was low on resource: memory.")),
    ("Evicted", _C.node_low_on_ephemeral_storage, _has("The node was low on resource: ephemeral-storage.")),
    # pkg/controller/controller_utils.go FailedCreatePodReason, "Error creating: %v"; quota admission,
    # staging/src/k8s.io/apiserver/pkg/admission/plugin/resourcequota/controller.go:
    # "exceeded quota: %s, requested: %s, used: %s, limited: %s"
    ("FailedCreate", _C.exceeded_quota, _has("exceeded quota: ")),
    # pkg/kubelet/images/image_manager.go: "Back-off pulling image %q" (events.BackOffPullImage);
    # pkg/kubelet/kuberuntime/kuberuntime_manager.go: "Back-off restarting failed container %s in pod %s"
    # (events.BackOffStartContainer); reasons in pkg/kubelet/events/event.go
    ("BackOff", _C.back_off_pulling_image, _has("Back-off pulling image ")),
    ("BackOff", _C.back_off_restarting_failed_container, _has("Back-off restarting failed container ")),
    # pkg/kubelet/images/image_manager.go: "Failed to pull image %q: %v" (events.FailedToPullImage); the kubelet's
    # "Error: %v" (events.FailedToCreateContainer, pkg/kubelet/kuberuntime/kuberuntime_container.go) with its errors:
    # ErrImagePull, ErrImageNeverPull (pkg/kubelet/images/types.go), ImagePullBackOff
    # (pkg/kubelet/container/sync_result.go), CreateContainerConfigError (kuberuntime_container.go); the ConfigMap
    # and Secret errors of pkg/kubelet/kubelet_pods.go ("couldn't find key %v in ConfigMap %v/%v", "... in Secret
    # %v/%v") and of its watch-based managers (errors.NewNotFound with "configmap", "secret":
    # pkg/kubelet/configmap/configmap_manager.go, pkg/kubelet/secret/secret_manager.go)
    ("Failed", _C.failed_to_pull_image, _has("Failed to pull image ")),
    ("Failed", _C.err_image_pull, _word("ErrImagePull")),
    ("Failed", _C.image_pull_back_off, _word("ImagePullBackOff")),
    ("Failed", _C.err_image_never_pull, _word("ErrImageNeverPull")),
    ("Failed", _C.create_container_config_error, _word("CreateContainerConfigError")),
    ("Failed", _C.key_not_found, _has("couldn't find key ")),
    ("Failed", _C.configmap_not_found, _has('configmap "<name>" not found')),
    ("Failed", _C.secret_not_found, _has('secret "<name>" not found')),
    # pkg/kubelet/images/image_manager.go: "Container image %q is not present with pull policy of Never"
    # (events.ErrImageNeverPullPolicy, "ErrImageNeverPull")
    ("ErrImageNeverPull", _C.err_image_never_pull, _has("is not present with pull policy of Never")),
    ("ErrImageNeverPull", _C.err_image_never_pull, _word("ErrImageNeverPull")),
    # pkg/kubelet/prober/prober.go: "%s probe failed: %s", "%s probe errored and resulted in %s state: %s"
    # (events.ContainerUnhealthy), the probe type as pkg/kubelet/container/probe_lifecycle.go writes it; Go's text
    # for ECONNREFUSED (src/syscall/zerrors_linux_amd64.go), which pkg/probe/http/http.go and pkg/probe/tcp/tcp.go
    # pass on in their output
    ("Unhealthy", _C.readiness_probe_failed, _starts("Readiness probe failed: ")),
    ("Unhealthy", _C.readiness_probe_errored, _starts("Readiness probe errored")),
    ("Unhealthy", _C.liveness_probe_failed, _starts("Liveness probe failed: ")),
    ("Unhealthy", _C.liveness_probe_errored, _starts("Liveness probe errored")),
    ("Unhealthy", _C.startup_probe_failed, _starts("Startup probe failed: ")),
    ("Unhealthy", _C.startup_probe_errored, _starts("Startup probe errored")),
    ("Unhealthy", _C.connection_refused, _has("connection refused")),
    # pkg/kubelet/kuberuntime/kuberuntime_container.go: "Stopping container %s" (events.KillingContainer);
    # pkg/kubelet/kuberuntime/kuberuntime_manager.go: "Container %s failed liveness probe", "Container %s failed
    # startup probe", then "%s, will be restarted"
    ("Killing", _C.stopping_container, _starts("Stopping container ")),
    ("Killing", _C.liveness_probe_failed, _has(" failed liveness probe")),
    ("Killing", _C.startup_probe_failed, _has(" failed startup probe")),
)


def _by_reason() -> dict[str, tuple[tuple[K8sEventDetailCode, re.Pattern[str]], ...]]:
    found: dict[str, list[tuple[K8sEventDetailCode, re.Pattern[str]]]] = {}
    for reason, code, pattern in K8S_EVENT_DETAIL_PHRASES:
        found.setdefault(reason, []).append((code, re.compile(pattern)))
    return {reason: tuple(phrases) for reason, phrases in found.items()}


# Compiled once: each reason's (code, pattern), in the table's order.
_DETAIL_PHRASES = _by_reason()


def event_detail_codes(reason: str, text: str) -> list[K8sEventDetailCode]:
    """The codes of the listed phrases (K8S_EVENT_DETAIL_PHRASES) an Event of ``reason`` has in its ``text``:
    sorted by value, each once; [] for none, for a reason with no phrase, and for a text that isn't a string.
    Codes only, never any part of the text. The one reader of an Event's text (k8s_event calls it)."""
    if not isinstance(reason, str) or not isinstance(text, str):
        return []
    found = {code for code, pattern in _DETAIL_PHRASES.get(reason, ()) if pattern.search(text)}
    return sorted(found, key=lambda code: code.value)


def detail_codes_text(codes: Iterable[K8sEventDetailCode]) -> str:
    """An event's detail codes as one text, as Postgres stores them and the tie rule compares them: their values,
    in the event's order (sorted), joined by "," ("" for none; a code is [a-z_]+)."""
    return ",".join(code.value for code in codes)


def k8s_event(
    body: object, attributes: Mapping[str, object], resource: Mapping[str, str], severity_text: str,
    severity_number: int, seen_at: datetime,
) -> K8sEvent | None:
    """The k8s Event a log record carries, observed at ``seen_at`` (the record's time as stored), from the
    k8sobjects receiver (a kvlist body) or the k8s_events receiver (attributes); None when it carries none, or
    when it names no uid and no name to know it by. Its message text is read only for the fixed phrases of the
    list (event_detail_codes), and only their codes are kept. Its first time is the one Kubernetes reports (see
    the module's docstring), else ``seen_at``."""
    source = k8s_event_source(body, attributes, resource)
    if source == K8SOBJECTS:
        if _map(body).get("type") == "DELETED" and _map(_map(body).get("object")).get("kind") == "Event":
            return None  # k8s deleted it (it expired): nothing happened
        event = _carried_event(body) or {}
        meta = _map(event.get("metadata"))
        involved = _map(event.get("involvedObject")) or _map(event.get("regarding"))
        uid, name, event_namespace = _text(meta.get("uid")), _text(meta.get("name")), _text(meta.get("namespace"))
        namespace = _text(involved.get("namespace")) or event_namespace or _value(resource, NAMESPACE_KEY)
        object_kind, object_name = _text(involved.get("kind")), _text(involved.get("name"))
        reason, kind = _text(event.get("reason")), _text(event.get("type"))
        count = _count(event.get("count"), event.get("deprecatedCount"), _map(event.get("series")).get("count"))
        core = "involvedObject" in event  # core/v1; else events.k8s.io/v1
        first = "firstTimestamp" if core else "deprecatedFirstTimestamp"
        first_seen = _first_time(event.get(first), event.get("eventTime"), meta.get("creationTimestamp"))
        text = event.get("message" if core else "note")
    elif source == K8S_EVENTS_RECEIVER:
        uid, name = _text(attributes.get("k8s.event.uid")), _text(attributes.get("k8s.event.name"))
        # The receiver puts the involved object's namespace on the record, not on the resource.
        event_namespace = namespace = _text(attributes.get(NAMESPACE_KEY)) or _value(resource, NAMESPACE_KEY)
        object_kind, object_name = _value(resource, "k8s.object.kind"), _value(resource, "k8s.object.name")
        reason = _text(attributes.get("k8s.event.reason"))
        kind = _EVENT_TYPES.get(severity_text.strip().lower(), "")
        if not kind and severity_number >= _WARN_SEVERITY:
            kind = "Warning"
        count = _count(attributes.get("k8s.event.count"))
        first_seen = _first_time(attributes.get("k8s.event.start_time"))
        text = body  # the message
    else:
        return None
    if not uid:
        if not name:
            return None
        uid = f"{event_namespace}/{name}"
    return K8sEvent(
        uid=uid, cluster=_value(resource, CLUSTER_KEY), namespace=namespace, object_kind=object_kind.lower(),
        object_name=object_name, reason=reason, type=kind, count=count, seen_at=seen_at, first_seen=first_seen,
        detail_codes=event_detail_codes(reason, text),
    )


POD_TEMPLATE_HASH_CHARS = "456789bcdf"  # SafeEncodeString of the ten digits
MAX_POD_TEMPLATE_HASH = 10  # a 32-bit sum's decimal text: 1 to 10 digits
GENERATED_NAME_CHARS = "bcdfghjklmnpqrstvwxz2456789"  # apimachinery's alphanums
DNS1123_SUBDOMAIN_MAX_LENGTH = 253
MAX_GENERATED_NAME_LENGTH = 58  # the API server's: 63 less the 5 it adds
GENERATED_SUFFIX_LENGTH = 5


def pod_template_hash(replicaset: str) -> str | None:
    """The last ``-`` segment of a ReplicaSet's name when it is a pod-template-hash (1 to 10 of
    POD_TEMPLATE_HASH_CHARS), None otherwise (no ``-``, an empty segment, any other character)."""
    _, dash, tail = replicaset.rpartition("-")
    if not dash or not 1 <= len(tail) <= MAX_POD_TEMPLATE_HASH or not all(c in POD_TEMPLATE_HASH_CHARS for c in tail):
        return None
    return tail


def owns_replicaset(deployment: str, replicaset: str) -> bool:
    """Whether the Deployment controller names Deployment ``deployment``'s ReplicaSets so: its name, cut to leave
    room in 253 characters, ``-`` and a pod-template-hash."""
    found = pod_template_hash(replicaset)
    if found is None or not deployment:
        return False
    return replicaset == deployment[: DNS1123_SUBDOMAIN_MAX_LENGTH - 1 - len(found)] + "-" + found


def owns_pod(replicaset: str, pod: str) -> bool:
    """Whether the API server names ReplicaSet ``replicaset``'s pods so: ``replicaset-`` cut to 58 characters, and
    5 of GENERATED_NAME_CHARS."""
    base = (replicaset + "-")[:MAX_GENERATED_NAME_LENGTH]
    suffix = pod[len(base):]
    return (
        bool(replicaset) and pod.startswith(base) and len(suffix) == GENERATED_SUFFIX_LENGTH
        and all(c in GENERATED_NAME_CHARS for c in suffix)
    )


def deployment_of_replicaset(replicaset: str, deployments: Iterable[str]) -> str | None:
    """The one among the known ``deployments`` that owns ``replicaset`` by name; None for none, and for two (names
    longer than the cut at 253 that agree up to it)."""
    found = {d for d in deployments if owns_replicaset(d, replicaset)}
    return found.pop() if len(found) == 1 else None


def replicaset_of_pod(pod: str, replicasets: Iterable[str]) -> str | None:
    """The one among the known ``replicasets`` that owns ``pod`` by name; None for none, and for two (ReplicaSet
    names of 57 characters or more whose first 58 agree share one cut base)."""
    found = {rs for rs in replicasets if owns_pod(rs, pod)}
    return found.pop() if len(found) == 1 else None


# --- who owns a ReplicaSet and a pod: what the points say, then the names ------------------------------------------

REPLICASET_KEY = "k8s.replicaset.name"
POD_UID_KEY = "k8s.pod.uid"
CLUSTER_UID_KEY = "k8s.cluster.uid"


class OwnerFact(NamedTuple):
    """What k8s points in a range say about owners, one row per distinct value (stores group their points so):
    where, the ReplicaSet their resource names (``k8s.replicaset.name``, "" for none), their workload, whether they
    are a pod's (a container's, volume's or pod's point), and the Deployment a Deployment's own point is about
    ("" for any other object)."""

    cluster: str
    namespace: str
    replicaset: str
    workload_kind: str
    workload_name: str
    in_pod: bool
    deployment: str


def owner_fact(point: K8sMetricPoint) -> OwnerFact:
    """The owner fact one k8s point gives."""
    return OwnerFact(
        cluster=point.cluster, namespace=point.namespace, replicaset=_value(point.resource_attributes, REPLICASET_KEY),
        workload_kind=point.workload_kind, workload_name=point.workload_name, in_pod=bool(point.pod),
        deployment=point.object_name if point.object_kind == "deployment" else "",
    )


def names_deployments(point: K8sMetricPoint) -> bool:
    """Whether a point is a pod's that names a Deployment workload: in its cluster the Collector names pods'
    Deployments (Owners' third guard)."""
    return bool(point.pod) and point.workload_kind == "deployment"


class Owners:
    """Who owns a ReplicaSet, from the owner facts of a range and the clusters whose pods' points name a Deployment
    there (``deployment_clusters``).

    A ReplicaSet's owner is what a point reports: a point whose resource names both the ReplicaSet and a workload
    other than it (the k8sattributes processor resolves a pod's Deployment from the API, or from its pod's
    ``pod-template-hash`` label). Else, for a Deployment, its name (deployment_of_replicaset), with three guards,
    each on the facts of the range:

        another owner reported ──────────▶ not by name (a point names the ReplicaSet with another workload)
        a pod's point naming it and no ──▶ not by name, in a cluster whose pods' points name Deployments: the
        workload                           processor leaves the Deployment out for a pod without a
                                           pod-template-hash label matching its ReplicaSet
        no point of the Deployment's ────▶ not by name: a point whose object or workload is the Deployment, in
                                           the same cluster and namespace, must be there
    """

    def __init__(self, facts: Iterable[OwnerFact], deployment_clusters: Iterable[str]) -> None:
        self._deployments: dict[tuple[str, str], set[str]] = {}
        self._replicasets: dict[tuple[str, str], set[str]] = {}
        self._reported: dict[tuple[str, str, str], set[tuple[str, str]]] = {}
        self._unowned_in_pods: set[tuple[str, str, str]] = set()
        self._deployment_clusters = set(deployment_clusters)
        for fact in facts:
            place = (fact.cluster, fact.namespace)
            if fact.deployment:
                self._deployments.setdefault(place, set()).add(fact.deployment)
            if fact.workload_kind == "deployment" and fact.workload_name:
                self._deployments.setdefault(place, set()).add(fact.workload_name)
            if not fact.replicaset:
                continue
            self._replicasets.setdefault(place, set()).add(fact.replicaset)
            key = (*place, fact.replicaset)
            if fact.workload_kind and fact.workload_kind != "replicaset":
                self._reported.setdefault(key, set()).add((fact.workload_kind, fact.workload_name))
            elif fact.in_pod and fact.workload_kind == "replicaset":
                self._unowned_in_pods.add(key)

    def replicasets(self, cluster: str, namespace: str) -> set[str]:
        """The ReplicaSets the points in a cluster and namespace name."""
        return set(self._replicasets.get((cluster, namespace), ()))

    def reported(self, cluster: str, namespace: str, replicaset: str) -> set[tuple[str, str]]:
        """The workloads points name with the ReplicaSet (kind, name), other than the ReplicaSet itself."""
        return set(self._reported.get((cluster, namespace, replicaset), ()))

    def deployment_by_name(self, cluster: str, namespace: str, replicaset: str) -> str | None:
        """The Deployment that owns the ReplicaSet by name, when none of the three guards is against it."""
        deployment = deployment_of_replicaset(replicaset, self._deployments.get((cluster, namespace), ()))
        if deployment is None:
            return None
        if self.reported(cluster, namespace, replicaset) - {("deployment", deployment)}:
            return None
        if (cluster, namespace, replicaset) in self._unowned_in_pods and cluster in self._deployment_clusters:
            return None
        return deployment

    def replicaset_owner(self, cluster: str, namespace: str, replicaset: str) -> tuple[str, str, bool] | None:
        """(kind, name, by name) of the workload that owns a ReplicaSet: the one points report, else the Deployment
        its name says (deployment_by_name); None for none, and when points report two."""
        reported = self.reported(cluster, namespace, replicaset)
        if reported:
            return (*reported.pop(), False) if len(reported) == 1 else None
        deployment = self.deployment_by_name(cluster, namespace, replicaset)
        return ("deployment", deployment, True) if deployment is not None else None


class PodSeen(NamedTuple):
    """One pod as its k8s points in a range name it: its uid, node, ReplicaSet and workload from its newest point
    (of several at that time, the greatest by (workload kind, workload name, ReplicaSet, uid, node))."""

    cluster: str
    namespace: str
    pod: str
    uid: str
    node: str
    replicaset: str
    workload_kind: str
    workload_name: str
    first_at: datetime
    last_at: datetime


def pods_seen(points: Iterable[K8sMetricPoint]) -> list[PodSeen]:
    """Each pod among ``points`` (those whose pod is set), as PodSeen."""
    found: dict[tuple[str, str, str], tuple[tuple, datetime]] = {}
    for p in points:
        if not p.pod:
            continue
        when = (p.timestamp if p.timestamp.tzinfo else p.timestamp.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        resource = p.resource_attributes
        newest = (
            when, p.workload_kind, p.workload_name, _value(resource, REPLICASET_KEY), _value(resource, POD_UID_KEY),
            p.node,
        )
        key = (p.cluster, p.namespace, p.pod)
        held = found.get(key)
        found[key] = (max(held[0], newest), min(held[1], when)) if held else (newest, when)
    return [
        PodSeen(
            cluster=cluster, namespace=namespace, pod=pod, uid=uid, node=node, replicaset=replicaset,
            workload_kind=kind, workload_name=name, first_at=first, last_at=last,
        )
        for (cluster, namespace, pod), ((last, kind, name, replicaset, uid, node), first) in found.items()
    ]


def pod_workload(pod: PodSeen, owners: Owners) -> K8sPodWorkload:
    """A pod with its workload: its newest point's, or, when that is its ReplicaSet, the Deployment that owns the
    ReplicaSet by name (Owners.deployment_by_name)."""
    kind, name, by_name = pod.workload_kind, pod.workload_name, False
    if kind == "replicaset" and (deployment := owners.deployment_by_name(pod.cluster, pod.namespace, name)):
        kind, name, by_name = "deployment", deployment, True
    return K8sPodWorkload(
        cluster=pod.cluster, namespace=pod.namespace, pod=pod.pod, uid=pod.uid, node=pod.node,
        replicaset=pod.replicaset, workload_kind=kind, workload_name=name, workload_by_name=by_name,
        first_at=pod.first_at, last_at=pod.last_at,
    )


def assemble_pods(pods: Iterable[PodSeen], owners: Owners, query: K8sPodQuery) -> K8sPodWorkloads:
    """``k8s_pod_workloads``' answer: each pod with its workload, the query's filters applied after, in byte order,
    at most its limit."""
    named = set(query.pods or ())
    found = sorted(
        (
            pod for pod in map(lambda p: pod_workload(p, owners), pods)
            if (query.cluster is None or pod.cluster == query.cluster)
            and (query.namespace is None or pod.namespace == query.namespace)
            and (not named or pod.pod in named)
            and (query.workload_kind is None
                 or (pod.workload_kind, pod.workload_name) == (query.workload_kind, query.workload_name))
        ),
        key=lambda pod: (pod.cluster, pod.namespace, pod.pod),  # str order is code point order, UTF-8's byte order
    )
    return K8sPodWorkloads(pods=found[: query.limit], capped=len(found) > query.limit)


class WorkloadTies:
    """How a workload's k8s events tie to it (``k8s_workload_events``), in the query's cluster and namespace.

        object is the workload ──────────────────────────▶ via "workload"
        a ReplicaSet a point reports it owns ────────────▶ via "replicaset"
        (a Deployment's) a ReplicaSet it owns by name ───▶ via "replicaset", by name
        a pod whose points give it the workload ─────────▶ via "pod" (by name when pod_workload decided so)
        (a Deployment's) a pod with no points, the pod ──▶ via "pod", by name
        of one of its ReplicaSets by name (among the
        ReplicaSets the points and events name)

    ``names``, ``prefix`` and ``pod_bases`` narrow the events a store reads: the workload's name and those its points
    tie; for a Deployment the start every one of its ReplicaSets' and pods' names shares (deployment_prefix), which
    takes those its name ties; and the start of the pods' names of a ReplicaSet of its named otherwise."""

    def __init__(
        self, query: K8sWorkloadEventQuery, pods: Iterable[PodSeen], owners: Owners, event_replicasets: Iterable[str],
    ) -> None:
        self.workload = (query.workload_kind, query.workload_name)
        self._deployment = query.workload_kind == "deployment"
        place = (query.cluster, query.namespace)
        self._pods = {
            pod.pod: pod_workload(pod, owners) for pod in pods if (pod.cluster, pod.namespace) == place
        }
        self._known = owners.replicasets(*place) | set(event_replicasets)
        self._owned: dict[str, bool] = {}  # its ReplicaSets, and whether by name
        for replicaset in self._known:
            if self.workload in owners.reported(*place, replicaset):
                self._owned[replicaset] = False
            elif self._deployment and owners.deployment_by_name(*place, replicaset) == query.workload_name:
                self._owned[replicaset] = True
        # Tied by what points say: by name, a Deployment's ReplicaSets' and pods' names start with its prefix.
        self.names = sorted({
            query.workload_name, *(rs for rs, by_name in self._owned.items() if not by_name),
            *(
                name for name, pod in self._pods.items()
                if (pod.workload_kind, pod.workload_name) == self.workload and not pod.workload_by_name
            ),
        })
        self.prefix = deployment_prefix(query.workload_name) if self._deployment else None
        # A Deployment's pods with no points, of a ReplicaSet of its whose name doesn't start with the prefix (one a
        # point reports it owns, such as one it adopted): by that ReplicaSet's pods' cut base.
        self.pod_bases = sorted({
            (replicaset + "-")[:MAX_GENERATED_NAME_LENGTH] for replicaset in self._owned
            if self.prefix is not None and not replicaset.startswith(self.prefix)
        })

    def tie(self, event: K8sEvent) -> tuple[str, bool] | None:
        """(via, by name) of an event in the query's cluster and namespace; None when it isn't the workload's."""
        if (event.object_kind, event.object_name) == self.workload:
            return "workload", False
        if event.object_kind == "replicaset" and event.object_name in self._owned:
            return "replicaset", self._owned[event.object_name]
        if event.object_kind != "pod":
            return None
        pod = self._pods.get(event.object_name)
        if pod is not None:
            return ("pod", pod.workload_by_name) if (pod.workload_kind, pod.workload_name) == self.workload else None
        if self._deployment and replicaset_of_pod(event.object_name, self._known) in self._owned:
            return "pod", True
        return None


def deployment_prefix(deployment: str) -> str:
    """The start every name of a Deployment's ReplicaSets and pods shares: ``deployment-``, cut to 58 characters
    (a pod's cut base; a ReplicaSet keeps at least 242 of the Deployment's)."""
    return (deployment + "-")[:MAX_GENERATED_NAME_LENGTH]


def assemble_workload_events(events: Iterable[K8sEvent], ties: WorkloadTies, limit: int) -> list[K8sWorkloadEvent]:
    """``k8s_workload_events``' answer from events read as ``k8s_events`` reads them: those that tie, newest first,
    then by uid and cluster descending, each in byte order; at most ``limit``, taken after the rule."""
    found = [
        K8sWorkloadEvent(**event.model_dump(), via=tied[0], by_name=tied[1])
        for event in events if (tied := ties.tie(event)) is not None
    ]
    found.sort(key=lambda e: (e.seen_at, e.uid, e.cluster), reverse=True)
    return found[:limit]


class SeriesSeen(NamedTuple):
    """One k8s series in a range, keyed as ``k8s_metric_values`` keys it (its attributes as stored text), with its
    newest point's workload (of several at that time, the highest value's, then the greatest workload)."""

    cluster: str
    namespace: str
    object_kind: str
    object_name: str
    pod: str
    metric_name: str
    attributes: str
    workload_kind: str
    workload_name: str

    @property
    def key(self) -> tuple[str, str, str, str, str, str, str]:
        return self[:7]


class SeriesChosen(NamedTuple):
    """A series ``k8s_metric_series`` returns, with its workload as decided (series_workload)."""

    seen: SeriesSeen
    workload_kind: str
    workload_name: str
    by_name: bool


def series_workload(seen: SeriesSeen, owners: Owners) -> tuple[str, str, bool]:
    """(kind, name, by name) of a series' workload: its newest point's, or, when that is a ReplicaSet, a ReplicaSet's
    own series its owner (Owners.replicaset_owner) and a pod's the Deployment by name, as pod_workload decides."""
    kind, name = seen.workload_kind, seen.workload_name
    if kind != "replicaset":
        return kind, name, False
    if seen.object_kind == "replicaset":
        owner = owners.replicaset_owner(seen.cluster, seen.namespace, name)
        return owner if owner is not None else (kind, name, False)
    deployment = owners.deployment_by_name(seen.cluster, seen.namespace, name)
    return ("deployment", deployment, True) if deployment is not None else (kind, name, False)


def choose_series(
    seen: Iterable[SeriesSeen], owners: Owners, query: K8sSeriesQuery,
) -> tuple[list[SeriesChosen], bool]:
    """The series ``k8s_metric_series`` returns, in ``k8s_metric_values``' order, at most its limit, and whether more
    matched: the query's filters applied after each series' workload is decided."""
    names = set(query.metric_names or ())
    found = []
    for series in seen:
        kind, name, by_name = series_workload(series, owners)
        if (
            (query.cluster is None or series.cluster == query.cluster)
            and (query.namespace is None or series.namespace == query.namespace)
            and (query.object_kind is None or series.object_kind == query.object_kind)
            and (query.object_name is None or series.object_name == query.object_name)
            and (not names or series.metric_name in names)
            and (query.workload_kind is None or (kind, name) == (query.workload_kind, query.workload_name))
        ):
            found.append(SeriesChosen(series, kind, name, by_name))
    found.sort(key=lambda chosen: chosen.seen.key)  # str order is code point order, UTF-8's byte order
    return found[: query.limit], len(found) > query.limit


def assemble_k8s_series(
    chosen: Iterable[SeriesChosen], buckets: Mapping[tuple[str, ...], list[K8sBucket]], *, capped: bool,
    held_from: datetime | None,
) -> K8sMetricSeries:
    """``k8s_metric_series``' answer: the chosen series, each with its buckets (by its key), oldest first."""
    return K8sMetricSeries(
        series=[
            K8sSeries(
                cluster=c.seen.cluster, namespace=c.seen.namespace, object_kind=c.seen.object_kind,
                object_name=c.seen.object_name, pod=c.seen.pod, metric_name=c.seen.metric_name,
                attributes=json.loads(c.seen.attributes) if c.seen.attributes else {},
                workload_kind=c.workload_kind, workload_name=c.workload_name, workload_by_name=c.by_name,
                buckets=sorted(buckets.get(c.seen.key, []), key=lambda b: b.at),
            )
            for c in chosen
        ],
        capped=capped, held_from=held_from,
    )


# --- which cluster a span that names none ran in ------------------------------------------------------------------

# The resource keys a span's place is read from: its cluster's name, namespace and workload (span_workload), and the
# uids that can match it to a cluster's own k8s points.
SPAN_PLACE_KEYS: tuple[str, ...] = (
    CLUSTER_KEY, NAMESPACE_KEY, *(key for key, _ in K8S_WORKLOAD_KEYS), CLUSTER_UID_KEY, POD_UID_KEY,
)


class SpanPlace(NamedTuple):
    """A service's spans that name a namespace or workload and no cluster, by their uids, with their newest end."""

    service_name: str
    namespace: str
    workload_kind: str
    workload_name: str
    cluster_uid: str
    pod_uid: str
    last_seen: datetime


def span_places(seen: Iterable[tuple[str, Mapping[str, str], datetime]]) -> list[SpanPlace]:
    """Per (service, namespace, workload, cluster uid, pod uid) the newest time among ``seen`` (service, span
    resource, time) whose resource names a namespace or workload (span_workload) and no cluster."""
    newest: dict[tuple[str, ...], datetime] = {}
    for service, resource, when in seen:
        place = span_workload(resource)
        if place is None or place[0]:
            continue
        key = (service, *place[1:], _value(resource, CLUSTER_UID_KEY), _value(resource, POD_UID_KEY))
        newest[key] = max(newest.get(key, when), when)
    return [SpanPlace(*key, last_seen=when) for key, when in newest.items()]


def assemble_clusters(
    places: Iterable[SpanPlace], by_cluster_uid: Mapping[str, str], by_pod_uid: Mapping[str, str],
) -> list[ServiceCluster]:
    """``service_clusters``' answer: each place's cluster by its cluster uid, else its pod uid, as the clusters' own
    points carry them (``by_*``: a uid's cluster, its newest point's; "" is none), else none; one row per service,
    namespace, workload, cluster and how it matched, with the newest time, in byte order."""
    newest: dict[tuple[str, ...], datetime] = {}
    for place in places:
        if place.cluster_uid and by_cluster_uid.get(place.cluster_uid):
            cluster, matched_by = by_cluster_uid[place.cluster_uid], "cluster_uid"
        elif place.pod_uid and by_pod_uid.get(place.pod_uid):
            cluster, matched_by = by_pod_uid[place.pod_uid], "pod_uid"
        else:
            cluster, matched_by = "", ""
        key = (place.service_name, place.namespace, place.workload_kind, place.workload_name, cluster, matched_by)
        newest[key] = max(newest.get(key, place.last_seen), place.last_seen)
    return [
        ServiceCluster(
            service_name=service, namespace=namespace, workload_kind=kind, workload_name=name, cluster=cluster,
            matched_by=matched_by, last_seen=when,
        )
        for (service, namespace, kind, name, cluster, matched_by), when in sorted(newest.items())
    ]
