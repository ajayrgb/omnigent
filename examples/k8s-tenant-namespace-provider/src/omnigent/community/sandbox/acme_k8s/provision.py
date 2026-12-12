"""Tenant namespace ownership checks and resumable server-mode provisioning."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import click
from kubernetes.client.rest import ApiException

from omnigent.community.sandbox.acme_k8s import manifests
from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.community.sandbox.acme_k8s.naming import (
    OWNER_PLACEHOLDER,
    PROVISIONED_ANNOTATION,
    TENANT_LABEL,
)
from omnigent.onboarding.sandboxes.kubernetes import (
    _POD_READY_REQUEST_TIMEOUT_S,
    _format_api_error,
)

_TIMEOUT = {"_request_timeout": _POD_READY_REQUEST_TIMEOUT_S}


class TenantNamespaceError(click.ClickException):
    """A tenant namespace is missing, not ours, or could not be provisioned."""


@dataclass(frozen=True)
class TenantApis:
    """The Kubernetes API groups provisioning touches."""

    core: Any
    rbac: Any
    networking: Any


def read_owned_namespace(core: Any, namespace: str, tenant: str) -> Any | None:
    """
    Read *namespace* and require it to carry this tenant's label.

    :returns: The namespace, or ``None`` when it does not exist.
    :raises TenantNamespaceError: When the label is missing or names another
        tenant, or the read fails.
    """
    try:
        found = core.read_namespace(namespace, **_TIMEOUT)
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise TenantNamespaceError(_format_api_error("read namespace", namespace, exc)) from exc
    labels = found.metadata.labels or {}
    if labels.get(TENANT_LABEL) != tenant:
        raise TenantNamespaceError(
            f"namespace '{namespace}' is not labelled {TENANT_LABEL}={tenant}; "
            "refusing to place or delete sandboxes in it"
        )
    return found


def _create(action: str, name: str, create: Callable[[], object]) -> bool:
    """Run *create*; an existing object (409) is success. Returns whether it created."""
    try:
        create()
    except ApiException as exc:
        if exc.status == 409:
            return False
        raise TenantNamespaceError(_format_api_error(action, name, exc)) from exc
    return True


def ensure_tenant_namespace(
    apis: TenantApis, config: AcmeK8sConfig, namespace: str, tenant: str
) -> None:
    """
    Make *namespace* ready for a launch: owned, seeded (server mode) and
    holding the credentials Secret.

    Seeding is resumable: the provisioned annotation is stamped last, so a
    namespace left half-seeded is completed on the next launch.

    :raises TenantNamespaceError: When the namespace cannot be used.
    """
    core = apis.core
    found = read_owned_namespace(core, namespace, tenant)
    if found is None:
        if config.namespace_provisioning == "external":
            raise TenantNamespaceError(
                f"tenant namespace '{namespace}' does not exist. With "
                "namespace_provisioning: external an operator must create it, "
                f"labelled {TENANT_LABEL}={tenant}."
            )
        labels = {
            key: value.replace(OWNER_PLACEHOLDER, tenant)
            for key, value in config.namespace_labels.items()
        }
        body = manifests.namespace_manifest(
            namespace,
            tenant=tenant,
            labels=labels,
            pod_security=config.namespace_defaults.pod_security,
        )
        if not _create(
            "create namespace",
            namespace,
            lambda: core.create_namespace(body, **_TIMEOUT),
        ):
            # Lost a create race: whoever won must still have labelled it ours.
            found = read_owned_namespace(core, namespace, tenant)
    annotations = (found.metadata.annotations or {}) if found is not None else {}
    stamp = config.provisioning_hash()
    needs_seed = (
        config.namespace_provisioning == "server"
        and annotations.get(PROVISIONED_ANNOTATION) != stamp
    )
    if needs_seed:
        _seed(apis, config, namespace, tenant)
    _ensure_credentials(core, config, namespace, tenant)
    if needs_seed:
        try:
            core.patch_namespace(
                namespace,
                {"metadata": {"annotations": {PROVISIONED_ANNOTATION: stamp}}},
                **_TIMEOUT,
            )
        except ApiException as exc:
            raise TenantNamespaceError(
                _format_api_error("annotate namespace", namespace, exc)
            ) from exc


def _seed(apis: TenantApis, config: AcmeK8sConfig, namespace: str, tenant: str) -> None:
    """Create the runner SA, RoleBinding, quota and NetworkPolicy, each idempotently."""
    assert config.server_service_account is not None  # enforced by the config model
    defaults = config.namespace_defaults
    sa = manifests.service_account_manifest(config.service_account, namespace, tenant=tenant)
    _create(
        "create serviceaccount",
        config.service_account,
        lambda: apis.core.create_namespaced_service_account(namespace, sa, **_TIMEOUT),
    )
    binding = manifests.sandbox_manager_role_binding_manifest(
        namespace, tenant=tenant, server_service_account=config.server_service_account
    )
    _create(
        "create rolebinding",
        manifests.SANDBOX_MANAGER_CLUSTER_ROLE,
        lambda: apis.rbac.create_namespaced_role_binding(namespace, binding, **_TIMEOUT),
    )
    if defaults.resource_quota:
        quota = manifests.resource_quota_manifest(
            namespace, tenant=tenant, hard=defaults.resource_quota
        )
        _create(
            "create resourcequota",
            "omnigent-tenant-quota",
            lambda: apis.core.create_namespaced_resource_quota(namespace, quota, **_TIMEOUT),
        )
    if defaults.network_policy == "default-deny-ingress":
        policy = manifests.default_deny_ingress_manifest(namespace, tenant=tenant)
        _create(
            "create networkpolicy",
            "default-deny-ingress",
            lambda: apis.networking.create_namespaced_network_policy(
                namespace, policy, **_TIMEOUT
            ),
        )


def _ensure_credentials(core: Any, config: AcmeK8sConfig, namespace: str, tenant: str) -> None:
    """Sync the credentials Secret into *namespace*, or check that it exists there."""
    name = config.secret_name
    if not name:
        return
    if not config.credentials_secret_sync:
        try:
            core.read_namespaced_secret(name, namespace, **_TIMEOUT)
        except ApiException as exc:
            if exc.status == 404:
                raise TenantNamespaceError(
                    f"credentials Secret '{name}' is missing from tenant namespace "
                    f"'{namespace}'. Create it there or set credentials_secret_sync: true."
                ) from exc
            raise TenantNamespaceError(_format_api_error("read secret", name, exc)) from exc
        return
    source_namespace = config.server_namespace
    assert source_namespace is not None  # enforced by the config model
    try:
        source = core.read_namespaced_secret(name, source_namespace, **_TIMEOUT)
    except ApiException as exc:
        raise TenantNamespaceError(
            _format_api_error(f"read secret in '{source_namespace}'", name, exc)
        ) from exc
    copy = manifests.secret_copy_manifest(
        name, namespace, tenant=tenant, secret_type=source.type, data=source.data
    )
    if not _create(
        "create secret",
        name,
        lambda: core.create_namespaced_secret(namespace, copy, **_TIMEOUT),
    ):
        # Replace on every launch so a rotated source Secret propagates.
        try:
            core.replace_namespaced_secret(name, namespace, copy, **_TIMEOUT)
        except ApiException as exc:
            raise TenantNamespaceError(_format_api_error("replace secret", name, exc)) from exc
