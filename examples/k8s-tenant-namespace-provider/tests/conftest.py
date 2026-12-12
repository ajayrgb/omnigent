"""In-memory stand-in for the Kubernetes API groups the plugin calls."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes.client.rest import ApiException

from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.community.sandbox.acme_k8s.launcher import AcmeK8sLauncher
from omnigent.community.sandbox.acme_k8s.provision import TenantApis


def api_error(status: int) -> ApiException:
    return ApiException(status=status, reason=f"status {status}")


class FakeCluster:
    """One object serving CoreV1, BatchV1, RbacAuthorizationV1 and NetworkingV1 calls."""

    def __init__(self) -> None:
        self.namespaces: dict[str, SimpleNamespace] = {}
        self.objects: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.jobs: dict[tuple[str, str], SimpleNamespace] = {}
        self.calls: list[str] = []
        # Method name → exception raised on its next call.
        self.fail_next: dict[str, Exception] = {}

    def _record(self, method: str) -> None:
        self.calls.append(method)
        error = self.fail_next.pop(method, None)
        if error is not None:
            raise error

    def add_namespace(self, name: str, labels: dict[str, str] | None = None) -> None:
        self.namespaces[name] = SimpleNamespace(
            metadata=SimpleNamespace(labels=dict(labels or {}), annotations={})
        )

    def _create(self, method: str, kind: str, namespace: str, body: dict[str, Any]) -> None:
        self._record(method)
        key = (kind, namespace, body["metadata"]["name"])
        if key in self.objects:
            raise api_error(409)
        self.objects[key] = copy.deepcopy(body)

    # CoreV1Api
    def read_namespace(self, name: str, **_: Any) -> SimpleNamespace:
        self._record("read_namespace")
        if name not in self.namespaces:
            raise api_error(404)
        return self.namespaces[name]

    def create_namespace(self, body: dict[str, Any], **_: Any) -> None:
        self._record("create_namespace")
        name = body["metadata"]["name"]
        if name in self.namespaces:
            raise api_error(409)
        self.add_namespace(name, body["metadata"]["labels"])

    def patch_namespace(self, name: str, body: dict[str, Any], **_: Any) -> None:
        self._record("patch_namespace")
        self.namespaces[name].metadata.annotations.update(body["metadata"]["annotations"])

    def create_namespaced_service_account(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_service_account", "ServiceAccount", namespace, body)

    def create_namespaced_resource_quota(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_resource_quota", "ResourceQuota", namespace, body)

    def read_namespaced_secret(self, name: str, namespace: str, **_: Any) -> SimpleNamespace:
        self._record("read_namespaced_secret")
        body = self.objects.get(("Secret", namespace, name))
        if body is None:
            raise api_error(404)
        return SimpleNamespace(type=body.get("type"), data=body.get("data"))

    def create_namespaced_secret(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_secret", "Secret", namespace, body)

    def replace_namespaced_secret(self, name: str, namespace: str, body: dict, **_: Any) -> None:
        self._record("replace_namespaced_secret")
        self.objects[("Secret", namespace, name)] = copy.deepcopy(body)

    def delete_namespaced_secret(self, name: str, namespace: str, **_: Any) -> None:
        self._record("delete_namespaced_secret")
        self.objects.pop(("Secret", namespace, name), None)

    def delete_namespaced_pod(self, *_: Any, **__: Any) -> None:
        self._record("delete_namespaced_pod")

    # RbacAuthorizationV1Api / NetworkingV1Api
    def create_namespaced_role_binding(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_role_binding", "RoleBinding", namespace, body)

    def create_namespaced_network_policy(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_network_policy", "NetworkPolicy", namespace, body)

    # BatchV1Api
    def create_namespaced_job(self, namespace: str, body: dict, **_: Any) -> None:
        self._create("create_namespaced_job", "Job", namespace, body)

    def read_namespaced_job(self, name: str, namespace: str, **_: Any) -> SimpleNamespace:
        self._record("read_namespaced_job")
        if (namespace, name) not in self.jobs:
            raise api_error(404)
        return self.jobs[(namespace, name)]

    def patch_namespaced_job(self, name: str, namespace: str, body: dict, **_: Any) -> None:
        self._record("patch_namespaced_job")
        self.objects[("JobPatch", namespace, name)] = copy.deepcopy(body)

    def delete_namespaced_job(self, name: str, namespace: str, **_: Any) -> None:
        self._record("delete_namespaced_job")
        self.jobs.pop((namespace, name), None)


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster()


@pytest.fixture
def make_launcher(cluster: FakeCluster):
    """Build a launcher whose every API call lands on *cluster*."""

    def build(owner: str | None = "alice@example.com", **config: Any) -> AcmeK8sLauncher:
        launcher = AcmeK8sLauncher(config=AcmeK8sConfig(**config))
        launcher._load_clients = lambda: (cluster, cluster)  # type: ignore[method-assign]
        launcher._tenant_apis = lambda: TenantApis(cluster, cluster, cluster)  # type: ignore[method-assign]
        if owner is not None:
            launcher.bind_owner(owner)
        return launcher

    return build
