from __future__ import annotations

import pytest
from conftest import FakeCluster, api_error

from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.community.sandbox.acme_k8s.naming import PROVISIONED_ANNOTATION, TENANT_LABEL
from omnigent.community.sandbox.acme_k8s.provision import (
    TenantApis,
    TenantNamespaceError,
    ensure_tenant_namespace,
)

NS = "omnigent-u-alice"
TENANT = "alice"
SERVER = {
    "namespace_provisioning": "server",
    "server_service_account": "omnigent/omnigent-server",
    "namespace_labels": {"team": "{owner}"},
    "namespace_defaults": {
        "resource_quota": {"pods": "10"},
        "network_policy": "default-deny-ingress",
    },
}


def ensure(cluster: FakeCluster, **config: object) -> None:
    apis = TenantApis(cluster, cluster, cluster)
    ensure_tenant_namespace(apis, AcmeK8sConfig(**config), NS, TENANT)


def seeded_kinds(cluster: FakeCluster) -> set[str]:
    return {kind for kind, namespace, _ in cluster.objects if namespace == NS}


def test_external_mode_refuses_a_missing_namespace(cluster: FakeCluster) -> None:
    with pytest.raises(TenantNamespaceError, match="does not exist"):
        ensure(cluster)
    assert "create_namespace" not in cluster.calls


@pytest.mark.parametrize("labels", [{}, {TENANT_LABEL: "bob"}])
@pytest.mark.parametrize("mode", [{}, SERVER])
def test_namespace_without_our_label_is_refused(
    cluster: FakeCluster, labels: dict[str, str], mode: dict[str, object]
) -> None:
    cluster.add_namespace(NS, labels)
    with pytest.raises(TenantNamespaceError, match="refusing"):
        ensure(cluster, **mode)
    assert cluster.objects == {}


def test_external_mode_uses_an_owned_namespace_without_writing(cluster: FakeCluster) -> None:
    cluster.add_namespace(NS, {TENANT_LABEL: TENANT})
    ensure(cluster)
    assert cluster.calls == ["read_namespace"]


def test_server_mode_seeds_everything_and_stamps_last(cluster: FakeCluster) -> None:
    ensure(cluster, **SERVER)
    labels = cluster.namespaces[NS].metadata.labels
    assert labels[TENANT_LABEL] == TENANT and labels["team"] == TENANT
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    assert seeded_kinds(cluster) == {
        "ServiceAccount",
        "RoleBinding",
        "ResourceQuota",
        "NetworkPolicy",
    }
    assert cluster.calls[-1] == "patch_namespace"
    binding = cluster.objects[("RoleBinding", NS, "omnigent-tenant-sandbox-manager")]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "omnigent-server", "namespace": "omnigent"}
    ]


def test_failed_seed_is_healed_by_the_next_launch(cluster: FakeCluster) -> None:
    cluster.fail_next["create_namespaced_role_binding"] = api_error(500)
    with pytest.raises(TenantNamespaceError):
        ensure(cluster, **SERVER)
    assert NS in cluster.namespaces
    assert PROVISIONED_ANNOTATION not in cluster.namespaces[NS].metadata.annotations

    ensure(cluster, **SERVER)
    assert "RoleBinding" in seeded_kinds(cluster)
    assert PROVISIONED_ANNOTATION in cluster.namespaces[NS].metadata.annotations


def test_stamped_namespace_is_not_reseeded(cluster: FakeCluster) -> None:
    ensure(cluster, **SERVER)
    cluster.calls.clear()
    ensure(cluster, **SERVER)
    assert cluster.calls == ["read_namespace"]


def test_lost_create_race_still_checks_the_label(cluster: FakeCluster) -> None:
    def create_foreign(*_: object, **__: object) -> None:
        cluster.add_namespace(NS, {TENANT_LABEL: "bob"})
        raise api_error(409)

    cluster.create_namespace = create_foreign  # type: ignore[method-assign]
    with pytest.raises(TenantNamespaceError, match="refusing"):
        ensure(cluster, **SERVER)
    assert seeded_kinds(cluster) == set()


def test_secret_sync_copies_and_propagates_rotation(cluster: FakeCluster) -> None:
    cluster.add_namespace(NS, {TENANT_LABEL: TENANT})
    source = ("Secret", "omnigent", "creds")
    cluster.objects[source] = {
        "metadata": {"name": "creds"},
        "type": "Opaque",
        "data": {"k": "djE="},
    }
    sync = {
        "secret_name": "creds",
        "credentials_secret_sync": True,
        "server_service_account": "omnigent/omnigent-server",
    }
    ensure(cluster, **sync)
    assert cluster.objects[("Secret", NS, "creds")]["data"] == {"k": "djE="}

    cluster.objects[source]["data"] = {"k": "djI="}
    ensure(cluster, **sync)
    assert cluster.objects[("Secret", NS, "creds")]["data"] == {"k": "djI="}


def test_missing_secret_without_sync_fails_fast(cluster: FakeCluster) -> None:
    cluster.add_namespace(NS, {TENANT_LABEL: TENANT})
    with pytest.raises(TenantNamespaceError, match="credentials_secret_sync"):
        ensure(cluster, secret_name="creds")
