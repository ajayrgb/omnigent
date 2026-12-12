"""Kubernetes Job launcher that places each owner's sandboxes in their own namespace."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, ClassVar, cast

import click
from kubernetes.client.rest import ApiException
from urllib3.exceptions import HTTPError

from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.community.sandbox.acme_k8s.naming import TENANT_LABEL, owner_slug, tenant_namespace
from omnigent.community.sandbox.acme_k8s.provision import (
    TenantApis,
    TenantNamespaceError,
    ensure_tenant_namespace,
    read_owned_namespace,
)
from omnigent.community.sandbox.acme_k8s.reclaim import initial_deadline_s, pushed_deadline_s
from omnigent.onboarding.sandboxes.kubernetes import (
    _POD_READY_REQUEST_TIMEOUT_S,
    KubernetesSandboxLauncher,
    _api_reason,
)

_TERMINAL_JOB_CONDITIONS = frozenset({"Complete", "Failed"})


class AcmeK8sLauncher(KubernetesSandboxLauncher):
    """
    :class:`KubernetesSandboxLauncher` with per-owner namespaces and idle reclaim.

    Built fresh per call by the server; never reuse one across owners.
    """

    provider: ClassVar[str] = "acme_k8s"

    def __init__(self, *, config: AcmeK8sConfig) -> None:
        super().__init__(
            image=config.image,
            namespace=config.fallback_namespace,
            env=config.env,
            secret_name=config.secret_name,
            node_selector=config.node_selector,
            service_account=config.service_account,
            kubeconfig=config.kubeconfig,
            in_cluster=config.in_cluster,
            resources=config.resources,
            pvc_mounts=config.pvc_mounts,
            secret_mounts=config.secret_mounts,
            tolerations=config.tolerations,
            pod_ready_timeout_s=config.pod_ready_timeout_s,
            runtime_class=config.runtime_class,
            home_size_limit=config.home_size_limit,
        )
        self._cfg = config
        self._owner: str | None = None
        self._rbac: Any = None
        self._networking: Any = None

    # ── tenancy ─────────────────────────────────────────────

    def bind_owner(self, owner: str) -> None:
        super().bind_owner(owner)
        self._owner = owner

    @property
    def _tenant(self) -> str | None:
        """The normalized owner stamped as the tenant label, or ``None`` when unbound."""
        return owner_slug(self._owner) if self._owner is not None else None

    def _resolve_namespace(self) -> str:
        # Owner-less launchers only answer capability / notice probes.
        if self._owner is None:
            return super()._resolve_namespace()
        return tenant_namespace(self._owner, self._cfg.namespace_template)

    def _tenant_apis(self) -> TenantApis:
        from kubernetes import client

        core = self._load_core()
        if self._rbac is None:
            self._rbac = client.RbacAuthorizationV1Api(self._api_client)
        if self._networking is None:
            self._networking = client.NetworkingV1Api(self._api_client)
        return TenantApis(core=core, rbac=self._rbac, networking=self._networking)

    def _close_clients(self) -> None:
        self._rbac = None
        self._networking = None
        super()._close_clients()

    # ── lifecycle ───────────────────────────────────────────

    def start_host(self, *args: Any, **kwargs: Any) -> str:
        tenant = self._tenant
        if tenant is None:
            # A shared fallback namespace would defeat per-user isolation.
            raise click.ClickException("acme_k8s cannot launch a sandbox without a bound owner")
        namespace = self._resolve_namespace()
        try:
            ensure_tenant_namespace(self._tenant_apis(), self._cfg, namespace, tenant)
        except HTTPError as exc:
            self._close_clients()
            raise TenantNamespaceError(
                f"timed out preparing tenant namespace '{namespace}' ({_api_reason(exc)})"
            ) from exc
        except BaseException:
            self._close_clients()
            raise
        return super().start_host(*args, **kwargs)

    def _create_workload(self, namespace: str, manifest: dict[str, object]) -> None:
        spec = cast(dict[str, Any], manifest["spec"])
        template = cast(dict[str, Any], spec["template"])
        pod_spec = cast(dict[str, Any], template["spec"])
        if self._cfg.idle_reclaim_s is not None:
            spec["activeDeadlineSeconds"] = initial_deadline_s(self._cfg.idle_reclaim_s)
        # Warm nodes pre-pull the image; never re-pull it on launch.
        for container in [*pod_spec.get("initContainers", []), *pod_spec["containers"]]:
            container.setdefault("imagePullPolicy", "IfNotPresent")
        tenant = self._tenant
        if tenant is not None:
            for metadata in (cast(dict[str, Any], manifest["metadata"]), template["metadata"]):
                metadata["labels"] = {**metadata.get("labels", {}), TENANT_LABEL: tenant}
        super()._create_workload(namespace, manifest)

    def terminate(self, sandbox_id: str) -> None:
        tenant = self._tenant
        if tenant is not None:
            namespace = self._resolve_namespace()
            try:
                found = read_owned_namespace(self._load_core(), namespace, tenant)
            except HTTPError as exc:
                self._close_clients()
                raise TenantNamespaceError(
                    f"timed out reading tenant namespace '{namespace}' ({_api_reason(exc)})"
                ) from exc
            except BaseException:
                self._close_clients()
                raise
            if found is None:
                # No namespace, so nothing of this sandbox is left to delete.
                self._close_clients()
                return
        super().terminate(sandbox_id)

    def keep_alive(self, sandbox_id: str) -> bool | None:
        idle_reclaim_s = self._cfg.idle_reclaim_s
        if idle_reclaim_s is None:
            # Raises SandboxCapabilityError, so the keepalive loop skips this provider.
            return super().keep_alive(sandbox_id)
        namespace = self._resolve_namespace()
        try:
            batch = self._load_batch()
            job = batch.read_namespaced_job(
                sandbox_id, namespace, _request_timeout=_POD_READY_REQUEST_TIMEOUT_S
            )
            start_time = job.status.start_time if job.status is not None else None
            if start_time is None:
                return True  # not started yet; the boot deadline still covers it
            deadline = pushed_deadline_s(start_time, datetime.now(UTC), idle_reclaim_s)
            batch.patch_namespaced_job(
                sandbox_id,
                namespace,
                {"spec": {"activeDeadlineSeconds": deadline}},
                _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
            )
            return True
        except (ApiException, HTTPError) as exc:
            click.echo(
                f"  → warning: could not extend idle deadline of job '{sandbox_id}' "
                f"in '{namespace}' ({_api_reason(exc)})",
                err=True,
            )
            return False
        finally:
            self._close_clients()

    def is_running(self, sandbox_id: str) -> bool | None:
        try:
            job = self._load_batch().read_namespaced_job(
                sandbox_id,
                self._resolve_namespace(),
                _request_timeout=_POD_READY_REQUEST_TIMEOUT_S,
            )
        except ApiException as exc:
            return False if exc.status == 404 else None
        except HTTPError:
            return None
        finally:
            self._close_clients()
        status = job.status
        if status is None:
            return None
        for condition in status.conditions or []:
            if condition.type in _TERMINAL_JOB_CONDITIONS and condition.status == "True":
                return False
        return True if status.active else None
