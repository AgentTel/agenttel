"""Which k8s object a resource describes, and its workload (platform/telemetry_store/k8s.py). No database.

The resources are shaped as the OTel Collector's k8s_cluster and kubeletstats receivers send them.
"""

from __future__ import annotations

import json

import pytest

from agenttel_server.platform.telemetry_store.k8s import (
    K8S_WORKLOAD_KEYS,
    K8sObject,
    attributes_text,
    k8s_object,
    k8s_workload,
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


def test_attributes_text_is_the_same_for_the_same_attributes():
    assert attributes_text({}) == "{}"
    text = attributes_text({"interface": "eth0", "direction": "receive", "n": 2.0, "on": True, "none": None})
    assert text == '{"direction":"receive","interface":"eth0","n":2,"on":true}'
    assert attributes_text({"direction": "receive", "on": True, "n": 2, "interface": "eth0"}) == text
    assert attributes_text({"tags": ["a", "b"]}) == '{"tags":"[\\"a\\",\\"b\\"]"}'  # a list as its JSON text
    assert json.loads(attributes_text({"name": "café"})) == {"name": "café"}
    assert attributes_text({"name": "café"}).isascii()
