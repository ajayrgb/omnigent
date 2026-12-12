"""Pure manifest builders for the objects seeded into a tenant namespace."""

from __future__ import annotations

from collections.abc import Mapping

from omnigent.community.sandbox.acme_k8s.naming import TENANT_LABEL

# Must match deploy/rbac/common/clusterrole-sandbox-manager.yaml.
SANDBOX_MANAGER_CLUSTER_ROLE = "omnigent-tenant-sandbox-manager"
_MANAGED_BY = {"app.kubernetes.io/managed-by": "omnigent-acme-k8s"}


def _metadata(name: str, namespace: str | None, tenant: str) -> dict[str, object]:
    metadata: dict[str, object] = {
        "name": name,
        "labels": {**_MANAGED_BY, TENANT_LABEL: tenant},
    }
    if namespace is not None:
        metadata["namespace"] = namespace
    return metadata


def namespace_manifest(
    name: str, *, tenant: str, labels: Mapping[str, str], pod_security: str | None
) -> dict[str, object]:
    """Tenant Namespace, carrying the ownership label and Pod Security level."""
    all_labels = {**labels, **_MANAGED_BY, TENANT_LABEL: tenant}
    if pod_security is not None:
        for mode in ("enforce", "warn", "audit"):
            all_labels[f"pod-security.kubernetes.io/{mode}"] = pod_security
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": name, "labels": all_labels},
    }


def service_account_manifest(name: str, namespace: str, *, tenant: str) -> dict[str, object]:
    """Runner ServiceAccount; its token is never mounted into the Pod."""
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": _metadata(name, namespace, tenant),
        "automountServiceAccountToken": False,
    }


def sandbox_manager_role_binding_manifest(
    namespace: str, *, tenant: str, server_service_account: str
) -> dict[str, object]:
    """Grant the server's ServiceAccount the sandbox-manager role in one namespace."""
    sa_namespace, _, sa_name = server_service_account.partition("/")
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": _metadata(SANDBOX_MANAGER_CLUSTER_ROLE, namespace, tenant),
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": SANDBOX_MANAGER_CLUSTER_ROLE,
        },
        "subjects": [{"kind": "ServiceAccount", "name": sa_name, "namespace": sa_namespace}],
    }


def resource_quota_manifest(
    namespace: str, *, tenant: str, hard: Mapping[str, str]
) -> dict[str, object]:
    """Per-tenant ResourceQuota."""
    return {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": _metadata("omnigent-tenant-quota", namespace, tenant),
        "spec": {"hard": dict(hard)},
    }


def default_deny_ingress_manifest(namespace: str, *, tenant: str) -> dict[str, object]:
    """NetworkPolicy denying all ingress to every Pod in the namespace."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": _metadata("default-deny-ingress", namespace, tenant),
        "spec": {"podSelector": {}, "policyTypes": ["Ingress"]},
    }


def secret_copy_manifest(
    name: str,
    namespace: str,
    *,
    tenant: str,
    secret_type: str | None,
    data: Mapping[str, str] | None,
) -> dict[str, object]:
    """Copy of the credentials Secret, so the Pod's ``envFrom`` resolves locally."""
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": _metadata(name, namespace, tenant),
        "type": secret_type or "Opaque",
        "data": dict(data or {}),
    }
