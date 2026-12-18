# Controller and API development (P1-T1, P1-T2)

This page covers the Kubernetes API scaffold (P1-T1: the generated Tenant and Agent CRDs, the schema
admission tests, the manager startup scaffold) and the Tenant controller (P1-T2). Only Tenants are
reconciled; there is no Agent controller.

## Tenant controller (P1-T2)

The policy is [ADR-008](adr/ADR-008-tenant-controller.md). For each Tenant the controller keeps, in a
namespace named after the Tenant: the namespace itself, a ResourceQuota, a Pod-type LimitRange, a
default-deny NetworkPolicy and a read-only Role and RoleBinding for the group
`agentplane.io:tenant:<name>`. Everything it owns carries `agentplane.io/tenant=<name>` and
`agentplane.io/tenant-uid=<UID>`; an object of the same name without both labels is foreign and is never
changed, adopted or deleted (the Tenant reports `OwnershipConflict`).

What this does not give you, stated plainly:
- A NetworkPolicy is a declaration. It is enforced only by a CNI that implements it; kind's default
  network does not, so no network isolation is claimed.
- The LimitRange is a **per-Pod** ceiling (cpu and memory equal to the quota), not per container. A Pod
  that sets no limits is refused by it, and an Agent that sets no resources will therefore not be
  admitted once the Agent controller exists.
- The Role is read-only and the group is only a name: nothing creates or authenticates its members.
- Deleting a Tenant deletes its namespace and everything inside. The finalizer is released only once the
  namespace is gone; if ownership cannot be proved it stays.
- Drift is corrected through watches. The under-30-second drift target is measured in P1-T6, not here.
- envtest has no namespace controller, so the deletion tests finish the namespace through its
  `finalize` call; real namespace deletion is not exercised.
- The manager needs RBAC to do this (including granting the Role's permissions). Manager RBAC and
  deployment are not part of this task.

## Agent budget webhook (P1-T4)

A validating webhook rejects an Agent **create or update** whose `spec.budget.tokensPerDay` or
`spec.budget.requestsPerMinute` exceeds its Tenant's (FR-CTL-5, FR-POL-2). Equality and zero are valid; zero
is a real limit. Each field is compared on its own and named in the error (`spec.budget.tokensPerDay`,
`spec.budget.requestsPerMinute`), with the Agent, the Tenant and the Tenant's limit in the message.

How it decides:
- The Tenant is found **only through the namespace**: the namespace must carry the exact
  `agentplane.io/tenant` and `agentplane.io/tenant-uid` labels of a live Tenant of the same name (the same
  gate the Agent controller uses). Nothing in the request names a Tenant, and labels on the Agent are ignored.
- Reads go to the API server (an uncached reader) with a 3 second bound. A missing, deleting or mismatched
  namespace or Tenant, and any failed read, **deny** the request (fail closed). Nothing is mutated or defaulted.
- Delete is never validated, and an update of an Agent that is already being deleted is let through, so
  cleanup cannot be blocked by a missing Tenant.
- The `ValidatingWebhookConfiguration` built by `internal/webhook.AgentValidatingWebhookConfiguration` has
  `failurePolicy: Fail`, `sideEffects: None`, `timeoutSeconds: 5`, `admissionReviewVersions: [v1]` and rules
  for CREATE and UPDATE of `agents` only (not `agents/status`, not DELETE).

What it does **not** do:
- It does not validate Tenant updates. Lowering a Tenant's budget leaves existing Agents as they are; their
  next update is checked against the lower limit. The gateway's aggregate Tenant enforcement (ADR-004) is a
  separate layer.
- It is not atomic: the Agent write and a concurrent Tenant write can interleave, so no race-free
  cross-object invariant is claimed.
- It is not Gatekeeper (Phase 3) and enforces no other policy (no resource, image, tool or sandbox rule).
- It is not deployed. The repository has no webhook Service, serving certificate, Secret, CA injection or
  live configuration, and `/readyz` still means only "the manager's cache has started": it is not webhook
  readiness. The manager starts a webhook server only when both `--webhook-bind-address` (loopback
  `host:port`) and `--webhook-cert-dir` (a directory with `tls.crt` and `tls.key`) are given; with neither,
  there is no listener and no registration. Setting only one is an error, and a configured webhook that
  cannot load its certificate stops the manager. Making the listener reachable from an API server in a
  cluster, and issuing and rotating its certificate, belong to the manager deployment work.

Tests: `make test-envtest` runs the webhook against the disposable API server with envtest's local serving
certificate and a configuration the tests create and remove themselves (scoped by an object selector to the
test's own Agents). That shows real admission through the API server; it does not show behavior in a live
cluster.

## What exists, and what does not

| Exists (P1-T1) | Does not exist yet |
| --- | --- |
| `agentplane.io/v1alpha1` Go types with generated deepcopy code | Agent reconciliation, any Agent-owned object (P1-T3) |
| Generated CRDs `config/crd/bases/` (Tenant cluster-scoped, Agent namespaced, status subresource) | Agent status, conditions or events |
| Schema admission: required fields, bounds, the sandbox enum, list-map conditions, printer columns | The cross-resource webhook (agent budget not above tenant budget, P1-T4), TLS or certificates |
| A manager that starts, serves loopback health and metrics, runs the Tenant controller (P1-T2) and stops | An Agent controller, webhook, manager RBAC role, leader election (P1-T7) or deployment |

Schema admission only checks the shape of an object. Compute quantities are checked to be
quantity-shaped, not sensible: a negative CPU quantity or an empty `resources` object is accepted by
the schema, and the tests say so explicitly. Registry, latest-tag and quota policy belong to later
tasks. Labels and CRDs say nothing about tenant isolation.

## Pinned tools

| Tool | Pin |
| --- | --- |
| Go | 1.27.5 (`go.mod`; `GOTOOLCHAIN=local` is forced by the scripts) |
| controller-gen | controller-tools v0.23.0 |
| setup-envtest | controller-runtime tools/setup-envtest at commit `18149e6fafab1fe3966fd13a65c1d4273558afef` (module v0.25.3) |
| controller-runtime / Kubernetes Go modules | v0.25.3 / v0.37.0 |
| envtest Kubernetes versions | exactly 1.35.0 (the kind API target) and 1.37.0 (the library minor) |
| Kubebuilder | v4.16.0 (used once, in a scratch directory, to derive `PROJECT`; `kubebuilder init` is never run in this repository) |

`make tools` installs controller-gen and setup-envtest into the ignored `bin/` with
`go install <module>@<version>` (Go's checksum database verifies the modules) and checks the
resolved versions. Nothing is installed globally.

## Everyday commands

```bash
make tools          # once: pinned controller-gen and setup-envtest into ./bin
make generate       # deepcopy code
make manifests      # CRDs into config/crd/bases
make check-generated  # regenerate and fail if api/ or config/crd/ differ from the committed files
make test-envtest ENVTEST_K8S_VERSION=1.35.0
make test-envtest ENVTEST_K8S_VERSION=1.37.0
make build          # ./bin/manager only; it is never run or deployed by make
```

Edit the markers in `api/v1alpha1/*_types.go`, run `make generate manifests`, and commit the
generated files together with the change; CI runs `make check-generated`.

## The envtest tests

`make test-envtest` starts a disposable kube-apiserver and etcd on 127.0.0.1 from official envtest
assets, installs the generated CRDs into it, and runs `internal/apitest`. Details that matter:

- **Never an existing cluster.** The target refuses `USE_EXISTING_CLUSTER`, unsets `KUBECONFIG`, the
  fixture checks that the API server address is loopback, and the tests use only the `rest.Config`
  envtest returns.
- **Assets are verified.** setup-envtest downloads the archive for the host; the script then checks
  the SHA-512 of `kube-apiserver` and `etcd` against values pinned from the official release (taken
  after verifying each archive against its published `.sha512`). A platform without a pinned value
  is reported as blocked, not run. Pinned today: darwin/arm64 and linux/amd64.
- **A skipped test is a failure.** Without `AGENTPLANE_ENVTEST=1` (set only by the make target)
  every admission test reports a skip, so plain `make test` passes quickly and the real evidence
  comes from `make test-envtest`, which fails on any skip or when nothing passed.
- **Raw requests.** Negative cases post raw JSON so a field that is omitted really is omitted; a
  typed Go value would serialize a zero in its place.
- **Manager endpoints** (P2-T1-F2). Tests pick a manager's metrics and health addresses together
  with `selectLoopbackEndpoints`: every candidate listener stays open until all addresses are chosen,
  the suite's webhook port is never selected (in any loopback spelling), attempts are bounded, and
  every temporary listener is closed. The production options take plain strings, so the gap between
  releasing a port and the manager binding it remains: an unrelated process can still take it, and
  that fails the test normally. Do not claim more than that.
- **Fixture ownership.** Once a manager is running, its Tenant controller reconciles every Tenant. A
  test must finish preparing Tenant fixtures with direct `TenantReconciler` calls (`tenantNS`)
  **before** it starts a watched manager; two writers on one fixture race to create the same
  objects (`AlreadyExists`). `setupNamespaceProofEnv` is the shared example, and
  `TestFixturePreparationDoesNotOverlapWatchedReconciliation` checks the order. envtest has no
  namespace controller, so once a manager has deleted a Tenant's namespace the API server's own
  lifecycle admission refuses new content in it before any webhook runs; a test that needs the
  webhook's Terminating answer keeps the manager mid-deletion with a transport-level hold.
- **Teardown.** The API server is stopped by `TestMain` on every normal exit, a stop error fails the
  run, and every test converts a panic into a failure so a crashing test cannot skip the stop. These
  processes are children of the `go test` binary, **not** of the ownership library behind the
  smoke runner (ADR-007), so the ADR's guarantees do not apply to them. If the test binary is killed
  (SIGKILL, a crash outside a test, a host failure) the API server and etcd can keep running. The
  script runs the tests under a private temporary directory and, afterwards, looks (read-only) for
  processes whose command line contains it; it reports and fails but does **not** kill anything. If
  it names processes, check them and stop them yourself.

## The manager scaffold

```bash
make build
bin/manager --kubeconfig <path>      # or run in-cluster
```

`bin/manager` never reads `$KUBECONFIG` or `~/.kube/config`: it needs an explicit `--kubeconfig`
or an in-cluster configuration, so starting it by accident cannot reach whichever cluster your
current context names. Do not point it at a cluster you care about: it now creates and deletes
namespaces for Tenants it finds and is not a supported deployment.

- Metrics (`--metrics-bind-address`, default `127.0.0.1:8082`, plain HTTP) and health
  (`--health-probe-bind-address`, default `127.0.0.1:8083`, `/healthz` and `/readyz`) accept only a
  loopback address; the two must differ. A port that is already in use fails the start.
- `/readyz` reports that the manager and its cache have started. It says nothing about any Tenant
  or Agent having been reconciled; read the Tenant's `Ready` condition for that.
- Leader election is off. It is enabled and tested with the deployed manager in P1-T7.
- No webhook, certificate, ClusterRole or Deployment is created by the manager; the Tenant controller
  creates the namespaced objects listed above.
