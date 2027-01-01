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

from agenttel_server.models.telemetry_store import MAX_K8S_EVENT_COUNT, K8sEvent, ServiceWorkload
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


def k8s_event(
    body: object, attributes: Mapping[str, object], resource: Mapping[str, str], severity_text: str,
    severity_number: int, seen_at: datetime,
) -> K8sEvent | None:
    """The k8s Event a log record carries, observed at ``seen_at`` (the record's time as stored), from the
    k8sobjects receiver (a kvlist body) or the k8s_events receiver (attributes); None when it carries none, or
    when it names no uid and no name to know it by. Its message text is not read. Its first time is the one
    Kubernetes reports (see the module's docstring), else ``seen_at``."""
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
        first = "firstTimestamp" if "involvedObject" in event else "deprecatedFirstTimestamp"
        first_seen = _first_time(event.get(first), event.get("eventTime"), meta.get("creationTimestamp"))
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
    else:
        return None
    if not uid:
        if not name:
            return None
        uid = f"{event_namespace}/{name}"
    return K8sEvent(
        uid=uid, cluster=_value(resource, CLUSTER_KEY), namespace=namespace, object_kind=object_kind.lower(),
        object_name=object_name, reason=reason, type=kind, count=count, seen_at=seen_at, first_seen=first_seen,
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
