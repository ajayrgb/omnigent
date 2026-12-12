# omnigent-acme-k8s: per-user Kubernetes namespaces

An out-of-tree sandbox provider, `acme_k8s`, that runs each session owner's
sandboxes as Kubernetes Jobs in that owner's own namespace. Design:
[`designs/K8S_TENANT_NAMESPACE_PLUGIN.md`](../../designs/K8S_TENANT_NAMESPACE_PLUGIN.md).

It adds three things to the built-in `kubernetes` provider:

- **Per-owner namespaces.** `namespace_template` maps each owner to a
  namespace such as `omnigent-u-alice`. The namespace must carry the label
  `omnigent.ai/tenant=<normalized owner>`. Otherwise the launcher refuses to
  launch or delete anything in it.
- **Idle reclaim.** With `idle_reclaim_s` set, each keepalive pushes the Job's
  `activeDeadlineSeconds` forward. An idle sandbox stops getting keepalives,
  its deadline expires and its node slot is freed. The next message wakes it.
- **Warm nodes.** `deploy/warm-nodes/` keeps spare runner capacity and a
  pre-pulled image on every runner node. It needs no plugin code.

## Install

Install the package into the server image next to `omnigent`:

```sh
pip install ./examples/k8s-tenant-namespace-provider
```

If the provider is missing at runtime, check
`omnigent.onboarding.sandboxes.registry.plugin_state().load_errors`.

## Configure

```yaml
sandbox:
  provider: acme_k8s
  server_url: https://omnigent.example.com
  host_config:
    runner:
      idle_timeout_s: 1800
  acme_k8s:
    image: registry.example.com/omnigent-host:1.2.3
    secret_name: omnigent-creds
    service_account: omnigent-runner
    node_selector: {omnigent.example.com/pool: runners}
    tolerations:
      - {key: omnigent.example.com/runners, operator: Exists, effect: NoSchedule}
    resources: {requests: {cpu: "1", memory: 2Gi}}
    fallback_namespace: omnigent-sandboxes
    namespace_template: "omnigent-u-{owner}"
    namespace_provisioning: external          # external | server
    namespace_labels: {team: "{owner}"}       # server mode only
    namespace_defaults:                       # server mode only
      pod_security: restricted
      resource_quota: {requests.cpu: "8", requests.memory: 32Gi, pods: "10"}
      network_policy: default-deny-ingress
    server_service_account: omnigent/omnigent-server
    credentials_secret_sync: true
    idle_reclaim_s: 3600
```

The block takes every built-in Kubernetes launcher field (`image`, `env`,
`secret_name`, `service_account`, `node_selector`, `kubeconfig`, `in_cluster`,
`resources`, `pvc_mounts`, `secret_mounts`, `tolerations`,
`pod_ready_timeout_s`, `runtime_class`, `home_size_limit`). Unknown keys are
rejected at server start.

Rules:

- **Do not change `namespace_template` once sessions exist.** Teardown
  re-derives the namespace from the owner and the template. After a change,
  live Jobs are orphaned until their deadline expires.
- `idle_reclaim_s` must be at least twice the managed keepalive interval.
  That interval is 600 s by default, or the value of
  `OMNIGENT_MANAGED_KEEPALIVE_INTERVAL_S`. Also keep it above
  `runner.idle_timeout_s`.
- `fallback_namespace` serves only owner-less capability probes. The launcher
  refuses to start a sandbox without an owner.
- The plugin sets `imagePullPolicy: IfNotPresent`. Pin an immutable image tag
  or digest.

## Provisioning modes

**external**: an operator creates each tenant namespace. Copy
`deploy/example-tenant/` once per user. A missing namespace fails the launch
with a clear error.

**server**: the server creates the namespace on first launch, then seeds the
runner ServiceAccount, the sandbox-manager RoleBinding, the ResourceQuota and
the NetworkPolicy. It stamps the annotation `omnigent.ai/provisioned` last.
After a partial failure, the next launch re-runs the creates. A config change
re-runs them too, but only missing objects are created. Existing objects are
not updated.

**Credentials Secret**: `envFrom` only reads the Secret from the Pod's own
namespace. With `credentials_secret_sync: true`, each launch copies
`secret_name` from the server's namespace into the tenant namespace, so a
rotated Secret reaches new launches. With `false`, the Secret must already
exist in the tenant namespace.

## RBAC

| Apply | When |
| --- | --- |
| `deploy/rbac/common` | Always. Reads namespaces cluster-wide, and defines the `omnigent-tenant-sandbox-manager` ClusterRole that tenant RoleBindings use. |
| `deploy/rbac/credentials-sync` | When `credentials_secret_sync: true`. Edit `resourceNames` to match `secret_name`. |
| `deploy/rbac/server` | Server mode. Includes the two sets above. |
| `deploy/rbac/admission-policy` | Optional in server mode. Requires Kubernetes 1.30 or later. |

> **Security warning: server mode grants cluster-wide write access.** The
> server can create Secrets, ServiceAccounts, RoleBindings, ResourceQuotas and
> NetworkPolicies in **any** namespace. It can also bind the sandbox-manager
> ClusterRole. RBAC cannot limit this to the namespaces the server created.
> Apply `deploy/rbac/admission-policy`: it rejects those creates outside
> namespaces labelled `omnigent.ai/tenant`. Prefer external mode when an
> operator or controller can create the namespaces.

The admission policy also applies to Secrets that the built-in `kubernetes`
provider creates in `omnigent-sandboxes`. While old hosts drain on that
provider, label `omnigent-sandboxes` with `omnigent.ai/tenant` or apply the
policy after the drain.

All manifests assume that the server runs as `omnigent/omnigent-server`.
Edit the subjects if yours differs.

## Idle reclaim and wake

The Job starts with `activeDeadlineSeconds = idle_reclaim_s + 300`. Each
keepalive patches it to `elapsed + idle_reclaim_s`, up to 7 days. On expiry,
Kubernetes marks the Job `Failed` and deletes its Pod. `is_running` then
reports `False`. On the next message, the server's wake path calls `resume`,
which deletes the dormant Job, and then calls `start_host` again.

Check these points on your cluster before you rely on idle reclaim:

- Raising `spec.activeDeadlineSeconds` on a running Job takes effect.
- The woken Pod has an empty workspace. HOME lives on an `emptyDir`, and the
  server re-clones repositories on wake only for `agent_sandbox`. Until core
  gates that on a capability flag, mount a per-user PVC for HOME through
  `pvc_mounts`.

## Warm nodes

`deploy/warm-nodes/` contains three objects:

- A `PriorityClass` set to -10.
- A placeholder `Deployment` of runner-sized `pause` Pods. Real runner Pods
  preempt them, and the autoscaler replaces the evicted placeholders.
- A `DaemonSet` that pulls the runner image onto every runner node.

Match the placeholder requests, node selector and tolerations to the runner
config. Roll the DaemonSet to the new tag before you change `image`. Warm
nodes save the node scale-up and the image pull. They do not save scheduling,
workspace prep or host registration. Measure the time from create to
registration on your cluster before you choose the replica count.

## Test

```sh
uv pip install --python .venv/bin/python --no-deps -e examples/k8s-tenant-namespace-provider
uv run --no-sync pytest examples/k8s-tenant-namespace-provider/tests -q
```

`tests/test_contract.py` pins the private `KubernetesSandboxLauncher` seams
that the launcher overrides. When upstream renames one of them, this test
fails in CI before the plugin can fail in production.
