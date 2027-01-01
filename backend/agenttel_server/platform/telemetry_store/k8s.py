"""k8s resources: which object a resource describes, and the workload it belongs to. Shared by ingest and the stores.

The OTel Collector's k8s_cluster and kubeletstats receivers send metrics whose resource has no service.name
and names a k8s object by its attributes (OTel's semantic conventions), the most specific first:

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
as absent.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import NamedTuple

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


def attributes_text(attributes: Mapping[str, object]) -> str:
    """A point's attributes as the stores keep them, values as they come back (attributes.read_back): compact
    JSON with sorted keys and ASCII escapes, so the same attributes are the same text, and text sorts the same
    in every store. "{}" for none."""
    return json.dumps(read_back_all(attributes), separators=(",", ":"), sort_keys=True)
