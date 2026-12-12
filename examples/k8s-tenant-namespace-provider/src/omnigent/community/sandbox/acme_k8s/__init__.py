"""Per-owner Kubernetes namespace sandbox provider.

Kept import-light: the registry loads this entry point at every server start.
"""

from __future__ import annotations

from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig
from omnigent.onboarding.sandboxes.registry import (
    SandboxProviderContribution,
    SandboxProviderMetadata,
)

contribution = SandboxProviderContribution(
    name="omnigent-acme-k8s",
    providers={
        "acme_k8s": SandboxProviderMetadata(
            name="acme_k8s",
            launcher_class="omnigent.community.sandbox.acme_k8s.launcher:AcmeK8sLauncher",
            config_model=AcmeK8sConfig,
            managed_token_ttl_s=7 * 24 * 3600,
        )
    },
)
