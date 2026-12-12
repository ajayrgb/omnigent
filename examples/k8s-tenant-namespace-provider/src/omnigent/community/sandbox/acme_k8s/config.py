"""The ``sandbox.acme_k8s`` config block."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)

from omnigent.community.sandbox.acme_k8s.naming import (
    DNS_LABEL_MAX_LEN,
    DNS_LABEL_RE,
    MIN_SLUG_LEN,
    OWNER_PLACEHOLDER,
    owner_slug,
    split_template,
)
from omnigent.onboarding.sandboxes.base import resolve_managed_keepalive_interval_s
from omnigent.onboarding.sandboxes.kubernetes import (
    _HOME_SIZE_LIMIT_DEFAULT,
    _JOB_ACTIVE_DEADLINE_S,
)

_LABEL_VALUE_RE = re.compile(r"([A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?)?")
_SAMPLE_OWNER = "sample.owner@example.com"


def _require_dns_label(value: str, field: str) -> str:
    if len(value) > DNS_LABEL_MAX_LEN or not DNS_LABEL_RE.fullmatch(value):
        raise ValueError(f"{field} {value!r} is not an RFC 1123 DNS label")
    return value


class NamespaceDefaults(BaseModel):
    """Objects the server seeds into a tenant namespace in ``server`` mode."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    pod_security: Literal["privileged", "baseline", "restricted"] | None = "restricted"
    resource_quota: dict[str, str] | None = None
    network_policy: Literal["default-deny-ingress"] | None = None


class AcmeK8sConfig(BaseModel):
    """Kubernetes launcher fields plus plugin-owned tenancy and reclaim settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Passed through to KubernetesSandboxLauncher.
    image: str | None = None
    env: list[str] | None = None
    secret_name: str | None = None
    service_account: str = "omnigent-runner"
    node_selector: dict[str, str] | None = None
    kubeconfig: str | None = None
    in_cluster: bool | None = None
    resources: dict[str, object] | None = None
    pvc_mounts: list[dict[str, object]] | None = None
    secret_mounts: list[dict[str, object]] | None = None
    tolerations: list[dict[str, object]] | None = None
    pod_ready_timeout_s: int | None = Field(default=None, gt=0)
    runtime_class: str | None = None
    home_size_limit: str | None = _HOME_SIZE_LIMIT_DEFAULT

    # Tenancy. Treat namespace_template as immutable once sessions exist:
    # teardown re-derives the namespace from it.
    fallback_namespace: str = "omnigent-sandboxes"
    namespace_template: str = "omnigent-u-{owner}"
    namespace_provisioning: Literal["external", "server"] = "external"
    namespace_labels: dict[str, str] = Field(default_factory=dict)
    namespace_defaults: NamespaceDefaults = Field(default_factory=NamespaceDefaults)
    server_service_account: str | None = None
    credentials_secret_sync: bool = False

    # Idle reclaim: the Job's deadline is pushed this far past each keepalive.
    idle_reclaim_s: int | None = Field(default=None, gt=0, le=_JOB_ACTIVE_DEADLINE_S)

    @field_validator("fallback_namespace", "service_account")
    @classmethod
    def _dns_label(cls, value: str, info: ValidationInfo) -> str:
        return _require_dns_label(value, str(info.field_name))

    @field_validator("namespace_template")
    @classmethod
    def _template(cls, value: str) -> str:
        if value.count(OWNER_PLACEHOLDER) != 1:
            raise ValueError(f"namespace_template must contain {OWNER_PLACEHOLDER} exactly once")
        prefix, suffix = split_template(value)
        if DNS_LABEL_MAX_LEN - len(prefix) - len(suffix) < MIN_SLUG_LEN:
            raise ValueError(
                f"namespace_template literals leave fewer than {MIN_SLUG_LEN} "
                "characters for the owner"
            )
        _require_dns_label(prefix + owner_slug(_SAMPLE_OWNER, MIN_SLUG_LEN) + suffix, "rendered")
        return value

    @field_validator("namespace_labels")
    @classmethod
    def _labels(cls, value: dict[str, str]) -> dict[str, str]:
        for key, raw in value.items():
            rendered = raw.replace(OWNER_PLACEHOLDER, owner_slug(_SAMPLE_OWNER))
            if not _LABEL_VALUE_RE.fullmatch(rendered):
                raise ValueError(f"namespace_labels[{key!r}] does not render to a label value")
        return value

    @field_validator("server_service_account")
    @classmethod
    def _server_sa(cls, value: str | None) -> str | None:
        if value is None:
            return None
        namespace, _, name = value.partition("/")
        _require_dns_label(namespace, "server_service_account namespace")
        _require_dns_label(name, "server_service_account name")
        return value

    @model_validator(mode="after")
    def _cross_field(self) -> AcmeK8sConfig:
        needs_server_sa = self.namespace_provisioning == "server" or self.credentials_secret_sync
        if needs_server_sa and self.server_service_account is None:
            raise ValueError(
                "server_service_account (namespace/name) is required for "
                "namespace_provisioning: server or credentials_secret_sync"
            )
        if self.credentials_secret_sync and not self.secret_name:
            raise ValueError("credentials_secret_sync requires secret_name")
        if self.idle_reclaim_s is not None:
            cadence = resolve_managed_keepalive_interval_s("acme_k8s")
            if self.idle_reclaim_s < 2 * cadence:
                raise ValueError(
                    f"idle_reclaim_s ({self.idle_reclaim_s}) must be at least twice "
                    f"the {cadence:.0f}s managed keepalive interval"
                )
        return self

    @property
    def server_namespace(self) -> str | None:
        """Namespace of the server's ServiceAccount, the credentials source."""
        return (
            self.server_service_account.partition("/")[0] if self.server_service_account else None
        )

    def provisioning_hash(self) -> str:
        """Hash of every field that shapes a seeded tenant namespace."""
        seeded = self.model_dump(
            include={
                "service_account",
                "namespace_labels",
                "namespace_defaults",
                "server_service_account",
            }
        )
        return hashlib.sha256(json.dumps(seeded, sort_keys=True).encode()).hexdigest()[:16]
