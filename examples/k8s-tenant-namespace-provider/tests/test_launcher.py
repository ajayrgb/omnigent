from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import click
import pytest
from conftest import FakeCluster, api_error

from omnigent.community.sandbox.acme_k8s.naming import TENANT_LABEL, owner_slug
from omnigent.community.sandbox.acme_k8s.reclaim import BOOT_MARGIN_S, pushed_deadline_s
from omnigent.onboarding.sandboxes.base import SandboxCapabilityError
from omnigent.onboarding.sandboxes.kubernetes import (
    _JOB_ACTIVE_DEADLINE_S,
    KubernetesSandboxLauncher,
    build_job_manifest,
)

OWNER = "alice@example.com"
NS = f"omnigent-u-{owner_slug(OWNER)}"
IDLE = 3600


def owned(cluster: FakeCluster) -> None:
    cluster.add_namespace(NS, {TENANT_LABEL: owner_slug(OWNER)})


def add_job(cluster: FakeCluster, *, started: datetime | None, active: int = 1, conditions=()):
    cluster.jobs[(NS, "job-1")] = SimpleNamespace(
        status=SimpleNamespace(start_time=started, active=active, conditions=list(conditions))
    )


def test_namespace_follows_the_bound_owner(make_launcher) -> None:
    assert make_launcher()._resolve_namespace() == NS
    assert make_launcher(owner=None)._resolve_namespace() == "omnigent-sandboxes"


def test_start_host_without_owner_is_refused(make_launcher) -> None:
    with pytest.raises(click.ClickException, match="bound owner"):
        make_launcher(owner=None).start_host("job-1")


def test_start_host_prepares_the_namespace_then_delegates(
    make_launcher, cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    delegate = Mock(return_value="/home/sandbox/workspace")
    monkeypatch.setattr(KubernetesSandboxLauncher, "start_host", delegate)
    owned(cluster)
    assert make_launcher().start_host("job-1", token="t") == "/home/sandbox/workspace"
    delegate.assert_called_once()

    missing = make_launcher(owner="bob")
    delegate.reset_mock()
    with pytest.raises(click.ClickException, match="does not exist"):
        missing.start_host("job-2", token="t")
    delegate.assert_not_called()


def test_created_job_gets_idle_deadline_pull_policy_and_tenant_label(
    make_launcher, cluster: FakeCluster
) -> None:
    manifest = build_job_manifest(
        job_name="job-1",
        namespace=NS,
        image="registry.example.com/omnigent-host:1.2.3",
        service_account="omnigent-runner",
        host_id="h",
        host_name="h",
        server_url="https://omnigent.example.com",
        token_secret_name="job-1-token",
        harness_secret=None,
        env_literals={},
        node_selector=None,
        workspace="/home/sandbox/workspace",
    )
    make_launcher(idle_reclaim_s=IDLE)._create_workload(NS, manifest)
    job = cluster.objects[("Job", NS, "job-1")]
    assert job["spec"]["activeDeadlineSeconds"] == IDLE + BOOT_MARGIN_S
    pod = job["spec"]["template"]["spec"]
    assert {c["imagePullPolicy"] for c in [*pod["initContainers"], *pod["containers"]]} == {
        "IfNotPresent"
    }
    assert job["metadata"]["labels"][TENANT_LABEL] == owner_slug(OWNER)
    assert job["spec"]["template"]["metadata"]["labels"][TENANT_LABEL] == owner_slug(OWNER)


def test_keep_alive_pushes_the_deadline_from_job_start(make_launcher, cluster) -> None:
    add_job(cluster, started=datetime.now(UTC) - timedelta(hours=2))
    assert make_launcher(idle_reclaim_s=IDLE).keep_alive("job-1") is True
    patched = cluster.objects[("JobPatch", NS, "job-1")]["spec"]["activeDeadlineSeconds"]
    assert 2 * 3600 + IDLE <= patched <= 2 * 3600 + IDLE + 5


def test_deadline_is_clamped_to_the_seven_day_cap() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    assert pushed_deadline_s(start, start + timedelta(days=7), IDLE) == _JOB_ACTIVE_DEADLINE_S
    assert pushed_deadline_s(start, start, IDLE) == IDLE + BOOT_MARGIN_S


def test_keep_alive_skips_a_job_that_has_not_started(make_launcher, cluster) -> None:
    add_job(cluster, started=None, active=0)
    assert make_launcher(idle_reclaim_s=IDLE).keep_alive("job-1") is True
    assert "patch_namespaced_job" not in cluster.calls


def test_keep_alive_soft_fails_on_api_errors(make_launcher) -> None:
    assert make_launcher(idle_reclaim_s=IDLE).keep_alive("job-1") is False


def test_keep_alive_without_idle_reclaim_keeps_the_capability_error(make_launcher) -> None:
    with pytest.raises(SandboxCapabilityError):
        make_launcher().keep_alive("job-1")


@pytest.mark.parametrize(
    ("active", "conditions", "expected"),
    [
        (1, [], True),
        (0, [SimpleNamespace(type="Failed", status="True")], False),
        (0, [SimpleNamespace(type="Complete", status="True")], False),
        (0, [], None),
    ],
)
def test_is_running_reads_job_status(make_launcher, cluster, active, conditions, expected) -> None:
    add_job(cluster, started=datetime.now(UTC), active=active, conditions=conditions)
    assert make_launcher().is_running("job-1") is expected


def test_is_running_reports_a_missing_job_as_stopped(make_launcher, cluster) -> None:
    assert make_launcher().is_running("job-1") is False
    cluster.fail_next["read_namespaced_job"] = api_error(500)
    assert make_launcher().is_running("job-1") is None


def test_terminate_never_touches_a_foreign_namespace(make_launcher, cluster) -> None:
    cluster.add_namespace(NS, {TENANT_LABEL: "bob"})
    with pytest.raises(click.ClickException, match="refusing"):
        make_launcher().terminate("job-1")
    assert "delete_namespaced_job" not in cluster.calls


def test_terminate_in_a_missing_namespace_is_a_no_op(make_launcher, cluster) -> None:
    make_launcher().terminate("job-1")
    assert cluster.calls == ["read_namespace"]


def test_terminate_deletes_in_an_owned_namespace(make_launcher, cluster) -> None:
    owned(cluster)
    add_job(cluster, started=datetime.now(UTC))
    make_launcher().terminate("job-1")
    assert (NS, "job-1") not in cluster.jobs
    assert "delete_namespaced_secret" in cluster.calls
