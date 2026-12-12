# Per-user Kubernetes namespaces as a sandbox-provider plugin

Plan for rebuilding the per-user namespace feature proposed in upstream PR
#10336 as an out-of-tree sandbox-provider package. Core Omnigent keeps no
tenant-namespace concept. The plugin adds:

- per-owner namespace placement,
- optional namespace provisioning,
- idle reclaim for plain Kubernetes Jobs,
- a warm *node* pool with cached images in place of warm pods.

Baseline: `origin/main` at `b55ca802fe`. Symbol names below are stable
references. Re-check them before you implement.

## Goals

- Each session owner's sandboxes run in that owner's own namespace. Quota,
  NetworkPolicy, Pod Security and RBAC then bound one user at a time.
- Two provisioning modes, as in the PR:
  - `external`: an operator or controller pre-creates namespaces.
  - `server`: the plugin creates and seeds them on first use.
- Idle sandboxes free their node slot instead of living for the Job's fixed
  7-day `activeDeadlineSeconds`.
- Fast starts without agent-sandbox warm pods, which are namespace-scoped and
  conflict with per-user namespaces.
- Zero core changes where possible. The few core changes needed are listed in
  [Core changes](#core-changes-required), each small and provider-agnostic.

## Non-goals

- Agent-sandbox `SandboxWarmPool` support. Warm pools live in one namespace,
  so per-user namespaces would need one pool per user. See
  [Warm nodes](#warm-nodes-instead-of-warm-pods).
- Changing the built-in `kubernetes` or `agent_sandbox` providers.

## What already exists in core

| Need | Existing seam |
| --- | --- |
| Tell a launcher who the owner is | `SandboxHostLauncher.bind_owner(owner)` (`omnigent/onboarding/sandboxes/base.py`), called by `build_owner_launcher` (`omnigent/server/managed_hosts.py`) on every launch, wake, keepalive and teardown path. PR #10336 adds a duplicate of this. Drop that hunk. |
| Per-owner teardown in the reaper | `ManagedSandboxReaper` treats a launcher whose `bind_owner` is overridden as per-owner and rebuilds one launcher per candidate (`omnigent/server/managed_sandbox_reaper.py`). |
| Load a third-party provider | Entry-point group `omnigent.sandbox_providers` (`omnigent/onboarding/sandboxes/registry.py`). The launcher class and `config_model` must live under `omnigent.community.sandbox.*`. A contributed name cannot override a built-in. |
| Validate the provider's YAML block | `SandboxProviderMetadata.config_model` (Pydantic). It is validated at server start by `_parse_registry_config` and passed to the launcher as `config=`. |
| Job lifecycle, readiness, logs, resume | `KubernetesSandboxLauncher` (`omnigent/onboarding/sandboxes/kubernetes.py`). Every namespace read goes through `_resolve_namespace()`. |
| Runner idle shutdown | `host_config.runner.idle_timeout_s` → `_run_inactivity_monitor` (`omnigent/runner/_entry.py`) |
| Keep a sandbox alive while working | `managed_host_keepalive` calls `launcher.keep_alive(sandbox_id)` at `resolve_managed_keepalive_interval_s(provider)`, which is 600 s for non-`agent_sandbox` providers. The built-in Kubernetes launcher raises `SandboxCapabilityError` here and is skipped. |
| Wake a dormant host | `wake_managed_host` uses `can_resume` / `capabilities.resume_stopped` and `launcher.resume(sandbox_id)`, then a fresh `start_host`. |

## Package layout

```
omnigent-acme-k8s/
├── pyproject.toml
├── omnigent/                      # namespace package, no __init__.py
│   └── community/                 # no __init__.py
│       └── sandbox/               # no __init__.py
│           └── acme_k8s/
│               ├── __init__.py    # exports `contribution`
│               ├── config.py      # AcmeK8sConfig (Pydantic)
│               ├── launcher.py    # AcmeK8sLauncher(KubernetesSandboxLauncher)
│               ├── naming.py      # tenant_namespace(owner, template)
│               ├── provision.py   # external check + server-mode create/seed
│               ├── reclaim.py     # keep_alive deadline push
│               └── manifests.py   # Namespace / SA / RoleBinding / Quota / NetPol
├── deploy/
│   ├── rbac/                      # ClusterRoles + bindings per mode
│   ├── example-tenant/            # external-mode namespace kustomization
│   └── warm-nodes/                # placeholder Deployment, PriorityClass, image prepull DaemonSet
└── tests/
```

`pyproject.toml`:

```toml
[project]
name = "omnigent-acme-k8s"
dependencies = ["omnigent>=<version with bind_owner>", "kubernetes", "pydantic>=2"]

[project.entry-points."omnigent.sandbox_providers"]
acme_k8s = "omnigent.community.sandbox.acme_k8s:contribution"
```

`__init__.py`:

```python
from omnigent.onboarding.sandboxes.registry import (
    SandboxProviderContribution,
    SandboxProviderMetadata,
)
from omnigent.community.sandbox.acme_k8s.config import AcmeK8sConfig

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
```

Keep imports in `__init__.py` light. The registry loads every entry point at
server start, and a load error is logged and skipped, not fatal. Check
`plugin_state().load_errors` when the provider is missing.

## Configuration

The registry path skips `_kubernetes_launcher_factory`, so the plugin's
config model carries every Kubernetes field it needs. It maps them onto
`KubernetesSandboxLauncher.__init__` itself.

```yaml
sandbox:
  provider: acme_k8s
  server_url: https://omnigent.example.com
  host_config:
    runner:
      idle_timeout_s: 1800          # runner exits after 30 min idle
  acme_k8s:
    # Passed through to KubernetesSandboxLauncher
    image: registry.example.com/omnigent-host:1.2.3
    secret_name: omnigent-creds
    service_account: omnigent-runner
    node_selector: {omnigent.example.com/pool: runners}
    tolerations:
      - {key: omnigent.example.com/runners, operator: Exists, effect: NoSchedule}
    resources: {requests: {cpu: "1", memory: 2Gi}}
    pod_ready_timeout_s: 120
    # Tenancy (plugin-owned)
    fallback_namespace: omnigent-sandboxes   # used only by owner-less call sites
    namespace_template: "omnigent-u-{owner}"
    namespace_provisioning: external          # external | server
    namespace_labels: {team: "{owner}"}
    namespace_defaults:
      pod_security: restricted
      resource_quota: {requests.cpu: "8", requests.memory: 32Gi, pods: "10"}
      network_policy: default-deny-ingress
    server_service_account: omnigent/omnigent-server
    credentials_secret_sync: true             # copy secret_name into tenant namespaces
    # Idle reclaim (plugin-owned)
    idle_reclaim_s: 3600                      # pod deleted this long after the last keepalive
```

Validation rules carried over from PR #10336's `KubernetesNamespaceTenancy`
parser:

- The template contains `{owner}` exactly once, plus DNS-label-safe literals.
- The rendered name stays at 63 characters or fewer, with room for a hash
  suffix.
- Mode is one of the two values. Quota values are strings.
- Reject unknown keys. Pydantic `model_config = ConfigDict(extra="forbid")`
  covers this.

`fallback_namespace` exists because some core call sites build a launcher with
no owner. See the [Owner binding](#owner-binding) gaps.

## Launcher

```python
class AcmeK8sLauncher(KubernetesSandboxLauncher):
    provider: ClassVar[str] = "acme_k8s"

    def __init__(self, *, config: AcmeK8sConfig) -> None:
        super().__init__(image=config.image, namespace=config.fallback_namespace, ...)
        self._cfg = config
        self._owner: str | None = None

    def bind_owner(self, owner: str) -> None:
        super().bind_owner(owner)
        self._owner = owner

    def _resolve_namespace(self) -> str:
        if self._owner is None:
            return super()._resolve_namespace()  # capability / notice probes
        return tenant_namespace(self._owner, self._cfg.namespace_template)

    def start_host(self, *args, **kwargs):
        ensure_tenant_namespace(self, self._resolve_namespace())  # provision.py
        return super().start_host(*args, **kwargs)

    def keep_alive(self, sandbox_id: str) -> bool | None: ...  # reclaim.py
    def is_running(self, sandbox_id: str) -> bool | None: ...  # Job/Pod phase
```

Override only `_resolve_namespace`, `bind_owner`, `start_host`, `keep_alive`
and `is_running`. Every other method (`terminate`, `resume`, `capture_logs`,
readiness polling, failure messages) already uses `_resolve_namespace()` and
works unchanged. `_resolve_namespace` and `_create_workload` are private. Pin
an `omnigent` version range and cover them with a contract test, so an
upstream rename fails CI instead of production.

### Owner binding

`bind_owner` is the right seam. It mirrors `owner_credential_provider` plus
`bind_owner_credential`, needs no signature change, and is called on launch,
wake, keepalive and teardown through `build_owner_launcher`. Known gaps:

1. Some call sites build launchers with no owner:
   - `ManagedSandboxDeployment.provider_ui_capabilities`
   - `ManagedSandboxDeployment.provider_automation_notices`

   They read only `capabilities` and `automation_notice`, so falling back to
   `fallback_namespace` is safe. Never `assert self._owner`, as the PR does.
2. Teardown re-derives the namespace from owner plus template, because
   `sandbox_id` is only the Job name. Treat `namespace_template` as immutable
   once sessions exist. Document that. Changing it orphans live Jobs until
   their deadline. If that is unacceptable, encode the namespace into
   `sandbox_id` (for example `ns.job`, decoded in every override). That
   touches every method that takes `sandbox_id`, so start without it.
3. Launchers are built fresh per call. Never cache one across owners.

### Owner to namespace naming (`naming.py`)

Port `tenant_namespace` / `_owner_slug` from the PR:

1. Lowercase the owner.
2. Map every character outside `[a-z0-9-]` to `-`, and collapse runs of `-`.
3. Trim to fit the template within 63 characters.
4. When the mapping was lossy or truncated, append `-` plus an 8-hex-char
   SHA-256 of the raw owner. This stops `a.b@x` and `a-b@x` colliding.

Stamp the normalized owner as label `omnigent.ai/tenant` on every object the
plugin creates.

### Provisioning (`provision.py`)

The PR's `_ensure_tenant_namespace` / `_provision_tenant_namespace`, with the
review findings fixed:

- **Ownership check:**
  - Read the namespace.
  - On 404, fail in `external` mode and provision in `server` mode.
  - If the namespace exists, require `labels["omnigent.ai/tenant"] ==
    tenant` in both modes. A missing label is a refusal, not a pass.
- **RBAC for the read:** both modes need cluster-scoped `get` on
  `namespaces`. Ship it in the external-mode RBAC too. The PR shipped it only
  with the provisioner role, so external mode got a 403 on first launch.
- **Resumable provisioning:**
  - Create the namespace, SA, RoleBinding, quota, NetworkPolicy and
    credentials Secret, each tolerating 409.
  - Stamp annotation `omnigent.ai/provisioned=<config hash>` on the namespace
    last.
  - On a namespace that is ours but lacks the annotation, re-run the creates.
    A partial failure then heals on the next launch instead of leaving a
    namespace without its SA.
- **Credentials Secret:** `envFrom` resolves `secret_name` only in the Pod's
  own namespace.
  - When `credentials_secret_sync` is true, read `secret_name` from the server
    namespace and create or replace a copy in the tenant namespace on each
    `start_host`, so rotation propagates.
  - When false, check the Secret exists and fail fast with a clear message.
    That beats a pod stuck in `CreateContainerConfigError` until timeout.
- **Blast radius:** server mode needs cluster-wide `create` on
  `rolebindings`, `serviceaccounts`, `resourcequotas`, `networkpolicies` and
  `secrets`, plus `bind` on the sandbox-manager ClusterRole. RBAC cannot
  limit that to namespaces the server created. State that plainly in the
  README, and ship an optional `ValidatingAdmissionPolicy` that only allows
  those creates in namespaces labelled `omnigent.ai/tenant`.

### Teardown guard

`terminate` and `resume` touch only the Job, Pod and token Secret named after
`sandbox_id` in the rendered namespace. That is low risk. Still, reuse the
label check (read-only, no provisioning) before deleting, so a mislabelled
namespace is never written to.

## Idle reclaim

### Why the built-in path is not enough

- `runner.idle_timeout_s` stops the **runner** process. The `omnigent host`
  process stays up, as the comment on the runner's clean exit in
  `omnigent/host/connect.py` notes. The Job's Pod therefore keeps its node
  slot until `_JOB_ACTIVE_DEADLINE_S` (7 days).
- The built-in `KubernetesSandboxLauncher` has no `keep_alive`, so the
  keepalive loop skips it.

### Plugin design: push a Job deadline forward

The plugin implements `keep_alive` the same way agent-sandbox pushes
`shutdownTime` forward:

1. On `start_host`, the Job manifest starts with `activeDeadlineSeconds =
   idle_reclaim_s` plus a boot margin. Post-process the manifest from
   `build_job_manifest` in a `_create_workload` override.
2. `keep_alive(sandbox_id)` patches the Job:

   ```
   spec.activeDeadlineSeconds = (now - status.startTime) + idle_reclaim_s
   ```

   The loop only calls `keep_alive` while the runner reports
   `PongFrame.keep_warm`: working, or within its idle timeout. Idle sessions
   stop pushing, and the deadline expires.
3. On expiry the Job controller kills the Pod and marks the Job `Failed`
   (`DeadlineExceeded`), freeing the node slot. `ttlSecondsAfterFinished`
   (24 h) later garbage-collects the object.
4. On the next message, `wake_managed_host` sees the host offline. It calls
   `resume`, inherited: it deletes the dormant Job and stale token Secret.
   Then it calls `start_host` with the same `sandbox_id`.

Sizing:

- `idle_reclaim_s` must exceed the keepalive cadence: 600 s by default for
  non-`agent_sandbox` providers, or `OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S`.
  Use at least 2× the cadence plus `runner.idle_timeout_s`. Validate this in
  `config_model`.
- Keep the 7-day cap as an upper bound. Clamp the patched deadline to
  `_JOB_ACTIVE_DEADLINE_S`.

Open checks before relying on this:

- Confirm on the target Kubernetes version that `spec.activeDeadlineSeconds`
  on a running Job is mutable and that raising it takes effect. If not, fall
  back to a plugin-owned annotation (`omnigent.ai/last-active`) plus a small
  CronJob that deletes Jobs past `idle_reclaim_s`.
- Confirm that `wake_managed_host` treats a `Failed` (deadline) Job as
  resumable, and that `is_running` reports `False` for it.

### Workspace loss on wake (core change 1)

The Pod's HOME and workspace live on an `emptyDir`, so a reclaimed and woken
sandbox starts with an empty workspace. `wake_managed_host` re-passes the
session's repos only when `launcher.provider == "agent_sandbox"`
(`workspace_repos = repos if launcher.provider == "agent_sandbox" else ()`).
The plugin's woken Pods would therefore come back with no clone. Fixes, in
order of preference:

1. Core change: gate on a capability flag, for example
   `capabilities.resume_recreates_workspace`, instead of the provider name.
   The built-in `kubernetes` provider has the same latent gap.
2. Mount a per-user PVC for HOME (`pvc_mounts`) so the workspace survives.
   This costs storage and RWO scheduling constraints, but needs no core
   change.

## Warm nodes instead of warm pods

Agent-sandbox warm pods are namespace-scoped. Warm **nodes** are
cluster-scoped, so they work with any number of tenant namespaces and need no
Omnigent code. Ship them as manifests in `deploy/warm-nodes/`:

1. **Dedicated node pool.** Taint it (`omnigent.example.com/runners`) and
   target it with the existing `node_selector` and `tolerations` config.
2. **Headroom via placeholder pods.**
   - Add a `PriorityClass` `omnigent-placeholder` with value `-10` and
     `preemptionPolicy: Never`.
   - Add a `Deployment` of `pause` pods sized like one runner (same requests,
     selector and tolerations) in a plugin-owned namespace.
   - Real runner Pods (default priority 0) preempt placeholders and start on
     a node that is already up. Cluster Autoscaler or Karpenter then adds a
     node for the evicted placeholder.
   - Replicas set the warm headroom. Optionally scale them by time of day with
     a CronJob or KEDA cron trigger.
3. **Cached image.**
   - Add a `DaemonSet` on the runner pool whose init container is the runner
     image running `true`. Its main container is `pause`. This pulls the image
     onto every node as the node joins.
   - Pin an immutable tag or digest, and make sure the Job's container uses
     `imagePullPolicy: IfNotPresent`. Post-process in `_create_workload` if
     the built-in manifest does not set it.
   - Alternatives: bake the image into the node image (custom AMI or
     Bottlerocket data volume), or use provider image streaming.
4. **Upgrade flow:** roll the DaemonSet to the new tag before bumping
   `image` in the server config, so new nodes and existing nodes both hold the
   new image.

What this saves and what it does not:

- **Saves** node scale-up and image pull. These dominate cold starts and are
  why the default host-online budget is 120 s
  (`OMNIGENT_MANAGED_HOST_ONLINE_TIMEOUT_S`).
- **Does not save** Pod scheduling, the init container's workspace prep and
  git clone, or host registration.
- There is no committed benchmark for host start time. Measure create-to-
  registered on the target cluster before sizing headroom. Instrument it from
  the `on_stage` progress events or the server's launch logs.

## RBAC to ship (`deploy/rbac/`)

| Mode | Server needs |
| --- | --- |
| both | ClusterRole `get` on `namespaces`. A per-namespace RoleBinding to the sandbox-manager ClusterRole for Jobs, Pods, `pods/log`, events and Secrets in tenant namespaces (operator-created in external mode). |
| external | Nothing more. Operators apply `example-tenant/` per user (Namespace with the tenant label, runner SA, RoleBinding, quota, NetworkPolicy, credentials Secret). |
| server | ClusterRole `create` on `namespaces`, `serviceaccounts`, `rolebindings`, `resourcequotas`, `networkpolicies`, `secrets`; `bind` on the sandbox-manager ClusterRole; `get` on the credentials Secret in the server namespace. Optional `ValidatingAdmissionPolicy` limiting those creates to labelled namespaces. |
| warm nodes | None for the server. The placeholder Deployment and prepull DaemonSet are operator-applied. |

Port the PR's YAML from `deploy/kubernetes/overlays/sandbox-runners/tenant-namespaces/`.
Add the `get namespaces` rule to the external set and the Secret rules to the
server set.

## Core changes required

Keep these provider-agnostic, and land them upstream as separate small PRs:

1. **Workspace restore on wake:** replace the `launcher.provider ==
   "agent_sandbox"` gate in `wake_managed_host` with a capability flag. This
   is needed for idle reclaim without a PVC.
2. **Optional:** let a provider declare its keepalive cadence (for example a
   `SandboxProviderMetadata.managed_keepalive_interval_s`) instead of the
   name check in `resolve_managed_keepalive_interval_s`. Without it the plugin
   inherits the 600 s default, which is fine for windows of 30 minutes or more.

`bind_owner`, the registry and the reaper's per-owner handling are already on
`main`. PR #10336 needs none of its `base.py` or `build_owner_launcher` hunks.

## Testing

- **Unit:** naming (lossy owners, hash suffix, 63-character cap), config
  validation, label ownership check (match, mismatch, missing),
  resumable provisioning (fail after namespace create, then retry heals),
  Secret sync, keepalive deadline math and clamp. Use fake `CoreV1Api`,
  `BatchV1Api` and `RbacAuthorizationV1Api` objects, following
  `tests/onboarding/sandboxes/test_kubernetes_*.py`.
- **Contract:** import `KubernetesSandboxLauncher`. Assert `_resolve_namespace`,
  `_create_workload`, `resume` and `terminate` exist with the expected
  signatures. Assert the registry loads `acme_k8s` with no `load_errors`.
- **Cluster (kind):**
  - Launch two owners and assert two namespaces.
  - Delete the SA mid-provision and assert the next launch heals it.
  - Let a session idle past `idle_reclaim_s` and assert the Job is `Failed`
    and the Pod gone.
  - Send a message and assert the wake recreates the Pod.
  - Scale placeholders to 1 and time a launch with and without a warm node.

## Rollout

1. Land core change 1 upstream, or ship with a HOME PVC.
2. Publish `omnigent-acme-k8s` and install it into the server image next to
   `omnigent`.
3. Apply RBAC for the chosen mode, plus the warm-node manifests.
4. Switch `sandbox.provider` to `acme_k8s` on a staging server. Existing
   `kubernetes` hosts keep their recorded provider and need the built-in
   config entry until they drain. Use `sandbox.providers` with both entries
   during migration.
5. Ask the PR #10336 author to drop the duplicated `bind_owner` hunks, or
   close the PR in favor of the plugin.
