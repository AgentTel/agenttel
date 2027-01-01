"""The names Kubernetes gives a Deployment's ReplicaSets and pods (telemetry_store/k8s.py), exactly as its
controllers make them:

    Deployment d ──▶ ReplicaSet d[:253 - 1 - len(hash)] + "-" + hash   (hash: 1 to 10 of "456789bcdf")
    ReplicaSet rs ─▶ pod (rs + "-")[:58] + 5 of "bcdfghjklmnpqrstvwxz2456789"

Pure functions, so these need no store.
"""

from __future__ import annotations

from agenttel_server.platform.telemetry_store.k8s import (
    GENERATED_NAME_CHARS,
    POD_TEMPLATE_HASH_CHARS,
    deployment_of_replicaset,
    owns_pod,
    owns_replicaset,
    pod_template_hash,
    replicaset_of_pod,
)


def _safe_encode(text: str) -> str:
    """apimachinery's rand.SafeEncodeString."""
    return "".join(GENERATED_NAME_CHARS[ord(c) % len(GENERATED_NAME_CHARS)] for c in text)


def test_a_pod_template_hash_is_the_safe_encoding_of_a_32_bit_sums_decimal_text():
    """ComputeHash is SafeEncodeString(fmt.Sprint(Sum32())): its ten digits make these ten characters."""
    assert _safe_encode("0123456789") == "456789bcdf"
    assert set(POD_TEMPLATE_HASH_CHARS) == set("456789bcdf")
    assert _safe_encode(str(2**32 - 1)) == "86f8fbc6f9"  # the longest: 10 characters
    assert _safe_encode("7") == "c"  # the shortest: 1
    for sum32 in (0, 7, 1234567890, 2**32 - 1):
        assert pod_template_hash("web-" + _safe_encode(str(sum32))) == _safe_encode(str(sum32))


def test_hashes_as_kubernetes_makes_them():
    """N1: the last segment when it is 1 to 10 of the ten characters; None for any other."""
    assert pod_template_hash("storefront-98d569fc7") == "98d569fc7"
    assert pod_template_hash("accounts-5fbbd9bffc") == "5fbbd9bffc"
    assert pod_template_hash("web-c") == "c"
    assert pod_template_hash("web-86f8fbc6f9") == "86f8fbc6f9"
    for name in (
        "api-v2", "redis-master", "web-xyz", "cache-12345", "plain", "trailing-", "web-86f8fbc6f94",  # 11
        "web-98D569FC7", "web-98d569fc7a",  # upper case; a vowel
    ):
        assert pod_template_hash(name) is None, name


def test_a_replicaset_is_a_deployments_by_its_whole_name():
    """N2: the Deployment's name, "-", a hash; ``checkout-v2``'s ReplicaSet is not ``checkout``'s."""
    assert owns_replicaset("storefront", "storefront-98d569fc7")
    assert owns_replicaset("accounts", "accounts-5fbbd9bffc")
    assert owns_replicaset("checkout-v2", "checkout-v2-98d569fc7")
    assert not owns_replicaset("checkout", "checkout-v2-98d569fc7")
    assert not owns_replicaset("checkout", "checkout-98d569fc7-bcgnq")
    for name in ("api-v2", "redis-master", "web-xyz", "cache-12345"):
        deployment = name.rpartition("-")[0]
        assert not owns_replicaset(deployment, name), name
    assert not owns_replicaset("", "-98d569fc7")
    assert deployment_of_replicaset("checkout-v2-98d569fc7", ["checkout", "checkout-v2", "cart"]) == "checkout-v2"
    assert deployment_of_replicaset("checkout-98d569fc7", ["checkout-v2", "cart"]) is None


def test_a_long_deployment_name_is_cut_to_leave_room_for_its_hash():
    """N2: a Deployment of 250 characters: its ReplicaSet keeps 253 - 1 - len(hash) of them."""
    deployment = "d" * 250
    replicaset = "d" * 243 + "-98d569fc7"  # 253 - 1 - 9
    assert len(replicaset) == 253
    assert owns_replicaset(deployment, replicaset)
    assert not owns_replicaset(deployment, deployment + "-98d569fc7")
    # Two names that agree up to the cut have the same ReplicaSet names: neither is taken.
    assert deployment_of_replicaset(replicaset, [deployment, "d" * 249]) is None
    assert deployment_of_replicaset(replicaset, [deployment, "checkout"]) == deployment


def test_a_pod_is_its_replicasets_by_the_generated_name():
    """N3: ``replicaset-`` and 5 of the 27 characters."""
    assert owns_pod("storefront-98d569fc7", "storefront-98d569fc7-bcgnq")
    assert owns_pod("storefront-98d569fc7", "storefront-98d569fc7-2z9x4")
    assert not owns_pod("storefront-98d569fc7", "storefront-98d569fc7-abcde")  # vowels
    assert not owns_pod("storefront-98d569fc7", "storefront-98d569fc7-bcgn")  # 4
    assert not owns_pod("storefront-98d569fc7", "storefront-98d569fc7-bcgnqq")  # 6
    assert not owns_pod("storefront-98d569fc7", "storefront-98d569fc7bcgnq")  # no dash
    assert not owns_pod("storefront", "storefront-98d569fc7-bcgnq")


def test_a_long_replicasets_pods_are_cut_to_58_and_5():
    """N3, N4: a ReplicaSet of 60 characters: its pods are its first 58 and 5 more; two ReplicaSets whose first 58
    agree share that base, so a pod is taken by name only when one known ReplicaSet owns it."""
    replicaset = "a" * 50 + "-98d569fc7"
    assert len(replicaset) == 60
    pod = replicaset[:58] + "bcgnq"
    assert len(pod) == 63
    assert owns_pod(replicaset, pod)
    assert not owns_pod(replicaset, replicaset + "-bcgnq")
    other = replicaset[:58] + "4d"  # 60 characters, the same first 58
    assert owns_pod(other, pod)
    assert replicaset_of_pod(pod, [replicaset, other]) is None
    assert replicaset_of_pod(pod, [replicaset, "checkout-98d569fc7"]) == replicaset
    assert replicaset_of_pod("checkout-98d569fc7-bcgnq", ["checkout-98d569fc7", "checkout-7b5d4c8f9"]) == (
        "checkout-98d569fc7"
    )
    assert replicaset_of_pod("checkout-98d569fc7-abcde", ["checkout-98d569fc7"]) is None
