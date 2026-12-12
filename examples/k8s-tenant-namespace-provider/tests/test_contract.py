"""Fail CI, not production, when an upstream rename breaks a private seam."""

from __future__ import annotations

import inspect

from omnigent.community.sandbox.acme_k8s.launcher import AcmeK8sLauncher
from omnigent.onboarding.sandboxes import kubernetes
from omnigent.onboarding.sandboxes.registry import (
    instantiate,
    plugin_state,
    reset_plugin_state_for_tests,
)


def _params(function: object) -> list[str]:
    return list(inspect.signature(function).parameters)  # type: ignore[arg-type]


def test_private_launcher_seams_keep_their_signatures() -> None:
    launcher = kubernetes.KubernetesSandboxLauncher
    assert _params(launcher._resolve_namespace) == ["self"]
    assert _params(launcher._create_workload) == ["self", "namespace", "manifest"]
    assert _params(launcher._load_clients) == ["self"]
    assert _params(launcher._close_clients) == ["self"]
    assert _params(launcher.resume) == ["self", "sandbox_id"]
    assert _params(launcher.terminate) == ["self", "sandbox_id"]
    assert _params(launcher.keep_alive) == ["self", "sandbox_id"]
    assert _params(launcher.is_running) == ["self", "sandbox_id"]
    assert _params(launcher.bind_owner) == ["self", "owner"]
    for name in (
        "_JOB_ACTIVE_DEADLINE_S",
        "_POD_READY_REQUEST_TIMEOUT_S",
        "_api_reason",
        "_format_api_error",
        "_HOME_SIZE_LIMIT_DEFAULT",
    ):
        assert hasattr(kubernetes, name), name


def test_registry_loads_and_instantiates_the_provider() -> None:
    reset_plugin_state_for_tests()
    try:
        state = plugin_state()
        assert "acme_k8s" in state
        assert "acme_k8s" not in state.load_errors
        launcher = instantiate("acme_k8s", config={"namespace_template": "tenant-{owner}"})
        assert isinstance(launcher, AcmeK8sLauncher)
        launcher.bind_owner("alice")
        assert launcher._resolve_namespace() == "tenant-alice"
    finally:
        reset_plugin_state_for_tests()
