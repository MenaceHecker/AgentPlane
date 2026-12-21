# Local development quickstart

This is the local (Phase 0) workflow: build, test, run the mock model, create a
labeled kind cluster, and build and scan the mock image. Nothing here uses
Azure, a registry credential or a real model provider. The tested host is stated
below; other hosts are not claimed to work.

## What was tested

| Item | Tested value |
| --- | --- |
| Host | macOS (Darwin 25.6.0), arm64 (Apple silicon) |
| Docker | Docker Desktop 29.9.3, aarch64, cgroup v2, overlayfs storage driver; the Docker VM had 11 CPUs and about 8.3 GB of memory |
| kind | v0.31.0 (Homebrew), default CNI |
| kubectl | v1.36.0 client |
| Go | 1.27.3 (measured in the earlier recorded runs; historical). `go.mod` now declares 1.27.5, which is not recorded here as a tested-host value until a recorded run supports it (the P2-T1-F1 run in `agents/runs/P2-T1-F1.md` used an official 1.27.5 SDK on darwin/arm64; see there) |
| golangci-lint / gitleaks / pre-commit | 2.15.0 / 8.30.1 / 4.7.0 |
| Trivy | 0.76.2 |
| bash / python3 | 3.2.57 (macOS `/bin/bash`; the scripts avoid newer features) / 3.14 |

CI runs the unit, contract, smoke, scanner, kind-topology (stub-based) and
image checks on `ubuntu-latest` (linux/amd64). **No kind cluster is created in
CI**, and creating one on Linux or on amd64 hardware has not been tested.

## Prerequisites

| Tool | Pin | Install |
| --- | --- | --- |
| Git, GNU Make, curl, python3 | any recent; the sources state Python 3.8 or newer (standard library only), but 3.8 was **not tested**: only the versions in the table above were | OS package manager |
| A POSIX host (macOS or Linux) | any recent | The smoke runner and the kind script are Python programs that start and collect their own child processes directly. They do not use `ps`, the shell job table, a PID file or a process-group signal ([ADR-007](adr/ADR-007-owned-process-supervision.md)), so there is no process-listing prerequisite |
| Go | the `go` directive in `go.mod` (1.27.5; it fixes the six standard-library advisories CVE-2026-97044, -97047, -97048, -97049, -97050 and -97053 that failed the image gate, and includes the earlier 1.27.4 fix for GO-2026-6859 / CVE-2026-97054). | https://go.dev/dl |
| Docker (Desktop or Engine) | running daemon; cgroup v2 | https://docs.docker.com/get-docker |
| kind | **v0.31.0 exactly** (the script refuses any other) | `brew install kind` or the release binary, see [`deploy/kind/README.md`](../deploy/kind/README.md) |
| kubectl | within one minor version of Kubernetes 1.35 | `brew install kubectl` |
| golangci-lint | 2.15.0 | https://github.com/golangci/golangci-lint |
| gitleaks | 8.30.1 | `brew install gitleaks` or a release binary |
| Trivy (only for `make mock-image-scan`) | **0.76.2 exactly** | release tarball from https://github.com/aquasecurity/trivy/releases/tag/v0.76.2, verified against `trivy_0.76.2_checksums.txt` |
| pre-commit (optional) | 4.7.0 | `pip install pre-commit==4.7.0` |

Hardware: the cluster is three kind node containers plus Docker's VM, so give
Docker enough memory for three Kubernetes nodes (the tested VM had about 8.3 GB).
The topology is never reduced automatically; if there are not enough resources,
the create fails and you must raise Docker's limits.

Installing Trivy from the release (macOS arm64 shown; use `Linux-64bit` on
Linux amd64):

```bash
v=0.76.2; d="$(mktemp -d)"; cd "$d"
curl -fsSLO https://github.com/aquasecurity/trivy/releases/download/v$v/trivy_${v}_macOS-ARM64.tar.gz
curl -fsSLO https://github.com/aquasecurity/trivy/releases/download/v$v/trivy_${v}_checksums.txt
grep " trivy_${v}_macOS-ARM64.tar.gz\$" trivy_${v}_checksums.txt | shasum -a 256 -c -
tar -xzf trivy_${v}_macOS-ARM64.tar.gz trivy   # then put ./trivy on your PATH
```

Do not use Trivy v0.69.4 (binary or images), the Docker Hub images 0.69.5 and
0.69.6, or the `trivy-action` and `setup-trivy` tags from before their fixes:
they were compromised in March 2026 (GHSA-69fq-xp46-6x23). 0.76.2 is after that and after the fixes for
GHSA-mcj4-mphf-j9ff and GHSA-8rc5-4fr6-64pw.

## Clone and check

```bash
git clone https://github.com/MenaceHecker/AgentPlane.git && cd AgentPlane
make fmt-check lint test secrets contracts-check   # quality checks
make smoke-cleanup-test make-args-test kind-config-test image-scan-test   # harness tests: no cluster, no network
make mock-smoke                                    # builds and runs a disposable mock model on loopback
make tools && make test-controller-coverage        # Tenant and Agent controller statement coverage gate (below)
```

### Secret scan scope, bounded workers and batching (P1-T9-F1, P2-T1-F4)
`make secrets` scans the **working-tree bytes** of every path in `git ls-files --cached` (staged or not, ignored-but-tracked included; untracked files are not scanned) with the pinned gitleaks. `scripts/scan-secrets.sh` keeps the version check and the `--go-sum-history` mode; the tracked-file scan runs in `scripts/scan_secrets.py` (standard library only), which starts `gitleaks` detector runs **at most four at a time**: one run per file for most special cases, and one run per bounded group of plain-named files (see Batching below). There is no option, argument or environment variable that changes that number, the command it runs or the batch bounds; the only environment variables it reads are `GITLEAKS_CONFIG` and `GITLEAKS_CONFIG_TOML`, to keep the original route when either is set.

- Only detector exit status 0 is clean. 1 is a finding; anything else (an error, a crash, a signal, an executable that cannot start) fails the scan. Findings and errors from all files are reported together, and the count printed as `scanned N tracked files` counts input files whose detector run actually completed (exit 0 or 1), not files that were merely scheduled. Every input is accounted exactly once as completed or incomplete (`incomplete=` on the detail line); a mismatch fails the scan.
- The scan fails on a failed or truncated `git ls-files`, on zero scanned files, on a tracked file that cannot be read, on a path that resolves outside the checkout, and on an entry that is not a regular file, a symlink or a directory. A name that starts with `-` is passed as `./-name`, so it is never read as a flag.
- Not scanned, and reported rather than hidden: tracked entries deleted from the working tree, **tracked symlinks (the target is not followed)** and submodule directories. They are counted on the `secrets: detail` line and the symlinks and submodules are named.
- go.sum is unchanged: the root `go.sum` is scanned through stdin after removing only exact checksum entries, any other `go.sum` is scanned in full, and `make secrets-history` still scans every historical line of the root `go.sum`. gitleaks' built-in config skips the path `go.sum`, which is why stdin is used.
- Diagnostics of different files do not interleave, file names are printed with control characters escaped, and detector text can never start a line that looks like a scanner status line (a name is replaced by its escaped form before output is cut, carriage returns are escaped, and any line that would begin `secrets:`, `SECRET SCAN FAILED`, `ERROR:` or `NOTE:` is marked with `| `).
- Output is bounded in memory, not only when printed: at most 64 KiB plus the length of the file name is kept per detector child, the rest is read and discarded (so a verbose detector never blocks), and at most 64 KiB is written.
- Interrupts (SIGINT 130, SIGTERM 143, SIGHUP 129): the first signal decides the status and repeated signals are ignored. Every child the scan started (detectors, `git`, `grep`) is registered before it is created, then stopped and collected, the private directory is removed and the previous handlers restored, in that order. The report says everything was collected only when it was; a child that could not be collected, a directory that could not be removed, or a report that could not be written keeps the exit status non-zero. A signal that arrives after an otherwise clean scan still fails it.
- **Batching.** A tracked regular file is batched when its path is plain: every parent directory name matches `[A-Za-z0-9_-]+` and is not (case-insensitively) `vendor`, `node_modules`, `bower_components`, `env`, `venv`, `virtualenv`, `gradlew` or `mvnw`, and the file name matches `[A-Za-z0-9_.][A-Za-z0-9_.-]*`. This is an optimization eligibility rule, not a new exclusion: gitleaks' built-in path allowlist is also applied to directories when it walks one, so a directory such as `gradlew/` or `pics.png/` would be pruned by a directory scan but not by a scan of one file. Anything else (spaces, Unicode, control characters, a leading dash, a dotted or special parent directory), every `go.sum`, a file over 8 MiB, a leftover single file, and **the whole scan** when `GITLEAKS_CONFIG` or `GITLEAKS_CONFIG_TOML` is set or a root `.gitleaks.toml` or `.gitleaksignore` exists (tracked or not) keep the original one-run-per-file route; the scan prints a `NOTE:` naming the reason, never a value.
- A batch holds at most 32 files, 8 MiB of content and 32 KiB of relative-path bytes. It is scanned by one `gitleaks dir ... .` run (same flags) inside a private `0700` snapshot of byte copies at the same relative paths (no links, no concatenation); the detector executable is resolved before the working directory changes. At most four detector children and four snapshots exist at once. The copy detects changes it observes (a different type, size, identity or modification time, or a path that leaves the checkout); it is not an atomic snapshot of a checkout that is being edited while it is scanned.
- A batch completes its members only when it exits 0, printed nothing and its snapshot still equals what was copied. Exit 1 fails the scan for good: the members are then re-scanned one by one from the same snapshot so each finding is reported under its own path, and a clean re-scan never clears the batch failure. Any other status, a preparation failure, an unexpected clean-exit message or a changed snapshot is an error and the batch's members are not counted as scanned. The `secrets: detail` line also reports `inputs`, `batched`, `perfile`, `groups`, `invocations`, `incomplete` and `peak_snapshots`.
- Snapshots contain the bytes of tracked files, including any secret in them. They live only inside the scan's private directory, are registered before they exist, and are removed after the detector children that read them have been collected; a snapshot that cannot be removed keeps the exit status non-zero. If a detector process that may still be reading a snapshot (or `git`/`grep` helper) cannot be confirmed collected, that snapshot and the scan's private directory are **kept**, the scan says so and exits non-zero; nothing is removed out from under a live reader, and the leftover directory must be removed by hand once those processes are gone. Batching changes the number of detector runs, not what is scanned, and is not a promise that gitleaks inspects every byte (binary, empty and allowlisted inputs behave exactly as before). Any performance effect is recorded in `agents/runs/P2-T1-F4.md`, not here.
- `make secrets-selftest` runs the scanner against throwaway repositories with real gitleaks and also runs `scripts/tests/test_secret_scan.py`.

Measured timings for this change are in `agents/runs/P1-T9-F1.md`; nothing here is a performance promise, and hosted-runner (CI) behavior is recorded there separately from local timings.

### Measured controller drift correction (live, owner-authorized)

`make test-drift KIND_CLUSTER_NAME=agentplane-p1` measures how long the Tenant and Agent controllers take to
correct drift of the objects they own, on a real kind cluster. It is a **local, owner-authorized** run: CI
never runs it (CI runs only `make drift-harness-test`, stub tools, no Docker and no cluster).

Gates, all of which must hold before the live target is run:
- The owner has approved the P1-T6 plan and authorized the exact cluster **`agentplane-p1`** (kubectl context
  `kind-agentplane-p1`). The harness refuses every other name. It **never creates, recreates or deletes** a
  cluster: create it first with `make kind-up KIND_CLUSTER_NAME=agentplane-p1` (which refuses to recreate an
  existing one). `make kind-down` is a separate step that needs its own owner authorization naming the cluster;
  the drift run leaves the cluster running.
- The cluster's nodes must match `deploy/kind/config.yaml` (checked with the topology checker) and the API
  server must be v1.35.x. Otherwise the run stops before creating anything.
- Docker must be running. The runner builds the manager, the topology checker and the cleanup helper itself, fresh, into its own owned temporary directory (it never uses `bin/manager`); the Go toolchain must be on `PATH`.
  The build is **not hermetic**. The runner builds from the repository root and controls exactly these variables: it removes `GOFLAGS` (and `KUBECONFIG`, `KUBERNETES_SERVICE_HOST`, `KUBERNETES_SERVICE_PORT`) from the environment and sets `GOWORK=off`, `GOTOOLCHAIN=local` (a local Go that is too old fails instead of downloading another) and `GOENV=off` (the settings saved by `go env -w` are ignored). Everything else is inherited from your shell and can still change what is compiled: `PATH` (which `go` and C compiler are found), `GOPATH`, `GOMODCACHE`, `GOCACHE`, `GOPROXY`, `GONOSUMDB`, `GOPRIVATE`, `GOOS`, `GOARCH` and related architecture variables, `GOEXPERIMENT`, `CGO_ENABLED` and `CGO_*` flags, `CC` and `CXX`. The Go version used is recorded with the run's evidence; builds are not claimed to be bit-identical.

What it does (see `scripts/test-drift.py`): it records your current kubectl context, exports a **private**
kubeconfig for the cluster and passes it, with an explicit `--context kind-agentplane-p1`, to every kubectl call,
so your current context, `$KUBECONFIG` and default kubeconfig discovery are never used for an operation. It applies the repository's two CRDs (explicit files, idempotent),
runs the freshly built manager with `--kubeconfig <private>` (webhook off) as a child owned by `scripts/lib/owned_process.py`, creates one
uniquely named Tenant (`p1t6-<8 hex>`), an Agent with `replicas: 0` (no Pod, no image pull) and a ConfigMap
sentinel, and removes exactly those at the end. It restores nothing by guessing: your current context is read before
and after and must be identical.

What is measured. For each of these, three serial trials: deletion of the owned ResourceQuota, LimitRange,
NetworkPolicy, Role, RoleBinding, ServiceAccount, Deployment and Service; a managed-field edit of each of those
(quota hard value, Pod maximum, an added NetworkPolicy rule, an added Role rule, an added RoleBinding subject,
`automountServiceAccountToken: true`, the Deployment's CPU request, the Service selector); and deletion of the
Tenant namespace (the real namespace controller removes it, then the Tenant controller recreates it; a new
namespace with a new UID and the exact ownership labels is the restored state). The clock is `time.monotonic_ns()`,
started immediately before the mutating request and stopped at the first independent read in which the object's
managed fields equal their pre-mutation state; the trial passes only if that elapsed time is strictly below 30 s.
The value includes kubectl start-up and the polling interval (0.1 s), so it is a property of this host and cluster.
Before and after every trial the harness compares the uid and resourceVersion of every other test-owned object and
the sentinel; any change fails the trial. A run stops at the first failed trial and still cleans up.

Not measured, on purpose (negative boundaries, reported separately and never counted as repairs): editing an
ownership label (the controllers refuse to adopt or patch an object they cannot prove they own, so the child stays
and the Agent reports `OwnershipConflict`; the harness restores its own mutation afterwards), and immutable fields
(a Deployment selector or a RoleBinding roleRef edit is rejected by the API server; the object is unchanged). Nothing
here tests NetworkPolicy enforcement, a running Pod, a completed rollout, garbage collection or production clusters.

Reading the evidence (default `tmp/drift/<utc>/`, git-ignored): `trials.jsonl` has one record per trial with
`scenario`, `kind`, `operation`, `uid_before`/`uid_after`, `request_utc`, `accept_utc`, `read_utc`, `elapsed_ns`,
`outcome` and the accepted mutation; `commands.jsonl` lists every command (argv, exit status, duration);
`snapshots/` holds the before and after pictures; `preflight.json` records the checks made before anything was
created; `report.json` has the per-scenario elapsed values, the maximum, the negative boundaries and the cleanup
result; `manager.log` is the manager's own output. No kubeconfig content is written
to the evidence.

### Gateway bootstrap (P2-T1, ADR-011)
`cmd/gateway` is a guarded bootstrap, not a working gateway: it listens on loopback only, refuses every chat and tool request (`401` without a bearer-shaped credential, `503 identity_unavailable` with one in the default `--identity-mode=unavailable`), answers `/healthz` with `200` and `/readyz` with `503`, and forwards nothing. `--identity-mode=in-cluster` is meant for a Pod with a mounted ServiceAccount token and CA: it uses TokenReview and still ends in `503 audit_unavailable`; outside a cluster it exits 1 before binding, so do not use it locally. See [`docs/gateway/README.md`](gateway/README.md).

    go build -trimpath -o bin/gateway ./cmd/gateway
    bin/gateway --listen 127.0.0.1:0        # prints: gateway listening on 127.0.0.1:<port>

The only option is `--listen` (literal loopback address and port 0 to 65535; port 0 picks a free port). A wildcard, non-loopback, hostname or malformed address, an unknown flag or a positional argument exits `2` before anything is bound; a bind failure exits `1` and prints no startup line; `SIGINT`/`SIGTERM` stop the server (up to 5 s for in-flight requests) and exit `0`, or `1` if the shutdown failed. Environment variables and kubeconfig are ignored. `make build` still builds only the manager. There is no live smoke run for this task; the tests are in-memory or loopback only.

### Manager leader election and restart (P1-T7, ADR-010)
The controller manager (`cmd/manager`) always runs leader election; there is no flag or environment variable that turns it off. Replicas
compete for one `Lease` named `agentplane-controller-manager` in the namespace given by the **required** `--leader-election-namespace`
(an existing namespace; it is never discovered from a kubeconfig context or the pod). Every replica must use the same namespace.
Only the elected manager runs the Tenant and Agent controllers. A standby stays ready (`/readyz` means the cache started, nothing
about leadership) and keeps serving metrics and, if configured, the Agent budget webhook, because neither is a leader-only runnable.
The timings are the pinned controller-runtime defaults (lease 15 s, renew deadline 10 s, retry period 2 s); there are no timing flags.

    bin/manager --kubeconfig <file> --leader-election-namespace <existing-namespace>

- **Stop and restart.** The manager never releases its Lease voluntarily (`LeaderElectionReleaseOnCancel` is false, ADR-010). After a clean
  stop, a timed-out stop or a process restart the record keeps its last holder, and a standby takes over only after the Lease expires
  (about 15 s plus up to one retry period). If the controllers do not stop within the 10 s shutdown timeout, `Run` returns an error and the
  command reports it and exits nonzero immediately, still without releasing. The command must do nothing after `manager.Run` returns, and a
  test checks that `main` is a single run-then-exit statement. The cost is a slower handoff: a rolling restart waits out the lease duration.
- **Crash or stall.** A standby treats the holder as dead only after the lease duration has passed since the standby first observed the
  record (about 15 s plus up to one retry period). A leader that cannot renew within the renew deadline steps down and `Run` returns an
  error ("leader election lost"), so the process exits.
- **Limitation.** A Lease is coordination, not a fencing token. The single-leader property relies on controller-runtime stepping down
  and on a working API server. It is not guaranteed under arbitrary process pauses, network partitions or clock faults; writes are not
  fenced, and the existing idempotent-reconcile and optimistic-concurrency rules only limit the damage of an overlap.
- **Future manager RBAC (documentation only; no manifest is added).** The Lease lock calls `get`, `create` and `update` on the one named
  Lease in the election namespace (`resourcelock.LeaseLock` in the pinned client-go; the envtest run records exactly these verbs). No
  `list`, `watch` or `delete`, and no other Lease name, is needed for election. Election also tries to record a `LeaderElection` event
  with a core `events` create in the election namespace; the envtest run shows election and reconciliation keep working when every Event
  write is denied. Whether to grant that permission is an owner decision and is **not** documented as granted here.
- **What the envtest evidence does not show.** A manager is a goroutine against a disposable API server: there is no real SIGKILL, kubelet
  restart, running Pod, namespace controller, garbage collector or Deployment controller, and the "crash" case is a Lease nobody renews.
  No live validation and no drift-under-restart result is claimed; P1-T6 measured drift correction separately.
- **Drift harness.** The live drift harness (`make test-drift`) passes the fixed existing namespace `default` to its one manager. The manager
  never releases the Lease and does not delete it, and the harness cleanup deletes only its own Agent, ConfigMap and Tenant, so a live
  run leaves a Lease `agentplane-controller-manager` behind in `default` until it expires and beyond (it is never deleted); whether that is acceptable is an owner decision. No live run was made for this change.

### Controller coverage gate

`make test-controller-coverage` measures the statement coverage of the Tenant controller and the Agent
controller separately and fails unless **each is at least 70 percent**. The files of each group are listed
in `scripts/controller-coverage.py` (Tenant: `tenant_controller.go`, `tenant_resources.go`,
`tenant_status.go`; Agent: `agent_controller.go`, `agent_resources.go`, `agent_status.go`). Rules:
- The figure is covered statements divided by total statements over those files only, weighted by
  statements, not blocks. Other files and packages, including tests, never change it.
- It runs the controller package's own tests and the envtest suite (which drives the controllers through
  a disposable local API server, Kubernetes 1.35.0, using `make test-envtest` and its pinned, checksummed
  assets) in one measurement, so `make tools` must have been run. No cluster is used.
- It fails if a listed file has no measured statements, a profile is malformed, a controller source file
  belongs to no group (add new files to exactly one group), or either group is below the threshold.
- Its parser tests run first (`scripts/tests/test_controller_coverage.py`, standard library only).
- The raw Go profiles and a summary are written under `coverage/` (git-ignored). The webhook and other
  packages are not measured by this gate, and a coverage figure says nothing about whether the behavior is
  right: that is what the tests assert.

`make` alone lists every target and creates nothing.

## The labeled kind cluster

```bash
make kind-up KIND_CLUSTER_NAME=agentplane-p0-t5    # default name: agentplane
kubectl --context kind-agentplane-p0-t5 wait --for=condition=Ready nodes --all --timeout=180s
kubectl --context kind-agentplane-p0-t5 get nodes -L agentplane.io/pool
```

Expected: one control plane, one worker with `agentplane.io/pool=system`, one
worker with `agentplane.io/pool=tenant` carrying the taint
`agentplane.io/pool=tenant:NoSchedule`. The labels and the taint express
placement **intent**; kind's default CNI does not enforce NetworkPolicy, so this
is **not tenant isolation**.

### Tenant NetworkPolicy enforcement test (P1-T8)

The default kind cluster above uses kindnet and does not enforce Kubernetes
NetworkPolicy. P1-T8 uses a separate kind topology with Cilium v1.20.5 and the
digest-pinned images in [`deploy/kind/netpol/cilium-values.yaml`](../deploy/kind/netpol/cilium-values.yaml).
It exercises the NetworkPolicy created by the Tenant controller and reports only
the enumerated TCP and TCP DNS paths on that local kind/Cilium setup. It does not
claim AKS or production behavior, universal isolation, ICMP behavior, or gateway
egress policy.

The live runner accepts only the separately authorized cluster name
`agentplane-p1-netpol`. It creates a fresh private kubeconfig, refuses an existing
cluster of that name, uses an explicit context for cluster operations, and deletes
that exact cluster only after a complete matrix and verified fixture cleanup.
Run it only after the owner has authorized that exact cluster lifecycle:

```bash
python3 -I scripts/test-network-policy.py --cluster agentplane-p1-netpol
```

Offline checks do not create a cluster:

```bash
make netpol-chart-check       # pinned chart registry only; no cluster access
make netpol-harness-test      # stubs only; no Docker, network, or cluster access
```

The test-only Cilium install is privileged and cluster-scoped. The harness uses a
temporary test namespace and Tenant fixtures, verifies the controller-created
default-deny policy, runs positive and negative connectivity controls, and records
raw evidence under `agents/runs/P1-T8/`. A failed or ambiguous run retains its
evidence and cluster for inspection; it does not retry the acceptance matrix.

#### Phase 1 exit acceptance workflow (P1-T9, opt-in)

The same runner has an opt-in mode, `--phase1-exit`, accepted only together with
the exact `--cluster agentplane-p1-netpol` boundary. Without the flag the P1-T8
behavior is unchanged (seven acceptance rows plus two restored-baseline checks, no
Agent). With it, the run adds the evidence the Phase 1 exit gate asks for beyond
manually created probe Pods:

```bash
env -u KUBECONFIG python3 -B -I scripts/test-network-policy.py --cluster agentplane-p1-netpol --phase1-exit
```

**Do not run this without a fresh, explicit owner authorization** for one new
create/use lifecycle of `agentplane-p1-netpol` and the post-evidence teardown of that
exact cluster. Authorization for an earlier P1-T8 run, a failed or retained cluster,
or a reviewed offline plan does not carry over, and deleting a retained cluster for
another attempt is a separate exact-name decision. The offline tests
(`make netpol-harness-test`) never start this mode against a cluster.

What the mode does, in order:

1. Builds a second image from
   [`deploy/kind/netpol/phase1-agent.Dockerfile`](../deploy/kind/netpol/phase1-agent.Dockerfile)
   (`FROM scratch`, the same static Linux `netpol-probe`, entrypoint
   `listen --port 8080`) and loads it into kind. It is a **synthetic TCP listener**
   standing in for an Agent workload: it is not a model client, a gateway test or an
   inference agent, and nothing in the run is an HTTP, OpenAI or provider call.
2. CREATEs one Agent in Tenant A (never apply) with fixture settings (replicas 1,
   model `mock-large`, no tools, 1000 tokens/day, 10 requests/minute, CPU 10m/100m,
   memory 16Mi/64Mi, hardened sandbox). These are fixture values, not measurements.
   It then requires the real controller-created chain Agent -> Deployment ->
   ReplicaSet -> Pod (plus Service and ServiceAccount owned by the Agent), current
   generations, hardened tenant-worker placement, no token mount and a running
   container with a runtime `imageID`. The generated Pod does not carry the harness
   run label, so it is re-proved from its recorded lineage and UIDs before every
   use; a replacement Pod is refused, never adopted.
3. Runs the single policy-absent control with four paths (the two manual-probe paths,
   Agent to control listener on 18080, control to Agent listener on 8080), restores
   and verifies the controller-created policy, rechecks four denied baselines, then
   runs nine acceptance rows (seven deny, two allow). Expected: thirteen trial
   records, one attempt each, all with explicit port and probe mode. These are
   expected counts, not results.
4. Measures **one** guarded edit of the Agent's owned Service (a JSON Patch that
   tests the Service UID, resourceVersion and original port, then changes the port
   from 8080 to 18081) and the time until the controller restores the managed fields,
   which must be strictly less than 30.000 seconds. This is a single local edit, not a
   drift SLO or distribution; the broader drift evidence is the reviewed P1-T6 work.
5. Deletes only the recorded Tenant, manual and control fixtures through the
   UID-preconditioned helper. The Agent and its descendants are **not** direct
   deletes: they disappear through the Tenant finalizer, namespace deletion and
   garbage collection, and are recorded as an observed absence inventory with the
   cleanup latency as an observation (bounded wait 180 s), not a target.

Success-path cleanup and teardown are refused unless the Agent checks, all thirteen
trial identities and outcomes, the four sensitivity paths and the drift check are
complete; an unproved policy restoration suppresses every fixture-delete path.
Evidence goes under `agents/runs/P1-T9/live-<UTC>-<runid>/`. The run proves nothing
about AKS or production behavior, gateway or model traffic, ICMP, universal
isolation, Gatekeeper admission or leader-failure behavior, and it does not by
itself pass or complete the Phase 1 exit gate: only the owner decides that, after
review. The run label key and fixture naming inherited from P1-T8 (`p1t8-...`) are
unchanged and are disclosed in the evidence.

Rules the scripts enforce:

- **Always pass `--context kind-<name>` to kubectl.** `kind` switches your current
  context on create; `make kind-up` puts your previous current context back, and
  never uses the current context for any operation. Check
  `kubectl config current-context` before running other kubectl commands. If it
  points at an unrelated cluster, keep using explicit `--context`.
- **`make kind-up` fails if it cannot put your kubectl context back.** It reads the current context back after restoring it, and exits nonzero (reporting the context you actually have and the command to fix it) if it is not what it was. `make kind-down` does the same check.
- **Make variables are data.** These supported inputs reach the scripts through the environment, never as shell text, so quotes, `$(...)` and `$$` in a value execute nothing and a literal dollar sign arrives unchanged: `KIND_CLUSTER_NAME`, `KIND_VERSION`, `KIND_CONFIG`, `KINDSHAPE_BIN`, `KUBECONFIG`, `MOCK_IMAGE`, `MOCK_ARGS`, `IMAGE_SCANNER_VERSION`, `GOLANGCI_LINT_VERSION`, `GITLEAKS_VERSION`, `ENVTEST_K8S_VERSION`, `SCAN_EVIDENCE_DIR` and `TMPDIR` (the `DATA_VARS` list in the `Makefile`). Names and image references are validated before any tool runs. **This is not a sandbox for Make itself:** the Makefile, `-f`/`--file`, `--eval`, `include`, Make flags (`MAKEFLAGS`), an immediate assignment on the command line (`VAR:=...`, `VAR::=...`) and a command-line value for a variable that is not in that list are executable Make syntax, and whoever writes the `make` command line controls them.
- **`make kind-up` and `make kind-down` exit 0 only after the whole run is verified.** The kind script is a persistent Python owner (`scripts/kind_cluster.py`): it holds every tool it starts and its private temp directory for the whole run, and returns 0 only when the operation succeeded, your kubectl current context was restored and read back, every child was collected and its own directory was removed. Any failure exits nonzero (Make reports a failed recipe as exit 2) and a directory it cannot safely remove is kept (never recursively deleted) with its path in the error; inspect it and delete it yourself. A failed tool keeps its own status and message. An interrupt (Ctrl-C) stops the running tool, restores the context and exits 130.
- **`make kind-up` never recreates or deletes a cluster.** If `<name>` already
  exists it is accepted only when its nodes match
  [`deploy/kind/config.yaml`](../deploy/kind/config.yaml) (count, roles, pool
  labels, taint, Kubernetes version). Otherwise it stops and prints recovery
  instructions.
- **Deleting needs an explicit owner decision:** `make kind-down
  KIND_CLUSTER_NAME=<name>` deletes exactly that named cluster and its workloads.
  Agents must not run it without the owner's authorization for that exact name.

## The mock image

```bash
make mock-image                                    # builds agentplane/mockmodel:p0 locally; pushes nothing
make mock-image-scan                               # pinned Trivy; needs network for its database
kind load docker-image agentplane/mockmodel:p0 --name agentplane-p0-t5
docker run --rm agentplane/mockmodel:p0 --error-rate=2          # exits 2 with a configuration error
docker run --rm --network=none --read-only --cap-drop=ALL --security-opt=no-new-privileges agentplane/mockmodel:p0 --help
```

The image is a static binary on distroless `static-debian13:nonroot`, running as
user `65532:65532`, with no shell and no credentials. It has no default
command, so the server stays on loopback inside the container; to serve:

```bash
docker run --rm -p 127.0.0.1:18081:8081 agentplane/mockmodel:p0 --listen 0.0.0.0:8081
```

**Scan gate.** `make mock-image-scan` fails on any *fixable* HIGH or CRITICAL
finding and on any scan problem (database not downloaded or loaded, Trivy error,
invalid or empty report, nothing analyzed). Unfixed findings and lower
severities are always printed, never filtered: there is no ignore file, no
`--ignore-unfixed`, and any `TRIVY_*` variable that could change results is
refused. The JSON report is kept in `$TMPDIR/agentplane-p0-t5-evidence` (override
with `SCAN_EVIDENCE_DIR`). The recorded results of the last verified run are in
[`agents/runs/P0-T5.md`](../agents/runs/P0-T5.md).

**Base image pins.** The Dockerfile pins `golang:1.27.5-bookworm` and
`gcr.io/distroless/static-debian13:nonroot` by the digest of their multi-arch OCI
index. The builder digest (`sha256:d4287285014a0f2664e06158c254c19ac707abbdc2120e66cf6a5b6b6d29ed8f`,
`linux/amd64` and `linux/arm64` entries present among the platform entries) was resolved with
`docker buildx imagetools inspect golang:1.27.5-bookworm` on 2026-12-17; the raw index is
retained under `agents/runs/P2-T1-F1/`. The previous builder pin was `golang:1.27.4-bookworm`
(`sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34`, resolved 2026-11-27);
it is historical. The runtime digest is unchanged from its resolution on 2026-11-25. To update,
resolve the new digest the same way (never reuse a digest with a different tag), change the
Dockerfile, rebuild, rescan and record the digests in the run report.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `the Docker daemon is not reachable` | Start Docker Desktop (or the Docker service) and retry. |
| `kind 0.31.0 is required (found ...)` | Install exactly v0.31.0; the node image pinned in the config is only supported by that release. |
| `the existing cluster '<name>' was NOT changed` plus a list of differences | The cluster does not match the config. Use another name, or, with the owner's approval, `make kind-down KIND_CLUSTER_NAME=<name>` and then `make kind-up`. |
| `refusing to recreate '<name>' because its state could not be read` | The cluster exists but kubectl cannot read it (Docker paused, cluster stopped). Fix that first; nothing was changed. |
| kubectl talks to the wrong cluster | Always pass `--context kind-<name>`; check `kubectl config current-context`. |
| `could not restore your kubectl current context` | kubectl refused `use-context` or `unset`. Run the command the message prints, then check `kubectl config current-context`. The cluster itself was created or checked. |
| Smoke runner: `some child is lost, uncollected or unregistered, so the workdir <path> was kept for inspection` | The runner could not confirm that every child it started was collected, so it kept its private directory and did not delete it. Read the `children:` line in the output for each child's state. Before you stop anything or remove the directory, see "Manual inspection" below. |
| Kind script: `some child is lost, uncollected or unregistered, so the private workdir <path> was kept for inspection`, together with `<tool>: lost ownership (<reason>); it was not signalled again and may still be running` or `<tool>: not collected within the reap deadline; cleanup is incomplete and it may still be running` | Same meaning for the kind script's own tools: ownership was lost or collection was not confirmed, the tool may still be running, and the directory was kept. See "Manual inspection" below. |
| `<name> ignored SIGTERM and had to be killed` (kind script; the smoke runner reports the same condition in its failure list) | This is **timeout escalation, not lost ownership**: the runner sent SIGTERM, waited its bounded interval, and because the child was still running sent SIGKILL and then collected it. Escalation happens only when needed; a child that exits after SIGTERM is never sent SIGKILL. The run fails, but the child is collected. |
| Kind script: `<command> did not finish within <N> s and was stopped`, optionally followed by `; it could not be collected, so cleanup is incomplete` | The command exceeded its deadline and the runner stopped it with bounded escalation (SIGTERM first, SIGKILL only if it was still running). The suffix confirms that collection was **not** completed. **Its absence does not prove the child was collected**: a child whose ownership was lost is also finished from the runner's point of view and carries no suffix. Always read the final ownership diagnostics; a `lost ownership (...)` or `not collected within the reap deadline` line overrides any "was stopped" wording, and the directory-kept message means collection was not confirmed. Treat those as the lost/uncollected case above. |
| `Trivy 0.76.2 is required` or `SCAN_TRIVY_VERSION is not set` | Install the pinned Trivy and run through `make mock-image-scan`. |
| scan: `NOT a pass` / `INVALID REPORT` | The database could not be downloaded or the report is unusable. Check network access to `mirror.gcr.io`/`ghcr.io` and rerun; a failed scan is never reported as clean. |
| scan: `GATE FAILED` | A HIGH or CRITICAL finding has a fix. Update the base image or Go version and rebuild. |
| `$VAR is set; it could change what Trivy reports` | Unset that `TRIVY_*` variable (only `TRIVY_CACHE_DIR` and `TRIVY_NO_PROGRESS` are allowed). |
| `kind create` fails or nodes stay NotReady | Too little Docker memory or CPU, or cgroup v1. Raise Docker's limits and retry; do not edit the topology to make it fit. |

### Manual inspection after a kept directory or a lost child

The runner never recovers a child it no longer owns, never signals a process
number found in a log, and never deletes a directory recursively. If you decide to
act yourself, first **positively confirm** that the thing you are about to stop or
remove is the one the failed run created: for a process, that its command line and
start time match that run and it is not something else that reused the number; for
a directory, that it is exactly the path the message printed, under your temporary
directory, and holds only the files the tool writes. If you cannot confirm that,
leave it alone and report it. Do not stop a process or delete a directory on a
guess.

## Limitations

- Local only; one tested host (macOS arm64). No Linux or amd64 cluster claim.
- Labels and the taint are placement simulation, not isolation (no NetworkPolicy
  enforcement, no Pod Security, no policy engine yet).
- Process supervision is described in [ADR-007](adr/ADR-007-owned-process-supervision.md);
  this is a non-exhaustive summary and the ADR is authoritative. It covers only the
  **direct children** that the smoke runner or the kind script starts. Each runner is
  the only waiter and signaller for those children and never signals a child it has
  already collected or lost. Not covered: the runner itself being killed (SIGKILL, a
  crash, host failure or permanent suspension), after which nothing cleans up and
  its model servers may keep running until stopped by hand; a child still
  uncollectible after SIGKILL, which fails the run as incomplete cleanup;
  grandchildren, daemonizing processes, reparenting tricks, other processes that
  wait on the same children, an inherited SIGCHLD override, and hostile same-user
  code. The `go build` preflight is a separate step with its own deadline, and the
  Go compiler processes it starts are not tracked or given a kill guarantee. The
  bounded deadlines apply to responsive userspace operations, not to a stalled
  kernel.
- The private temporary directories are removed by file descriptor, with a
  nonrecursive `rmdir`, and only when exactly the expected files are present. Any
  surprise keeps the directory and fails the run. A hostile same-user rename
  between the final check and the `rmdir` is outside the supported threat model.
- The persistent Python kind owner (`scripts/kind_cluster.py`) was verified with
  stub tools only. A live kind lifecycle with the current Python owner is
  **pending acceptance**; earlier live evidence recorded for the original Bash
  script does not cover it. The smoke runner was verified with a real local mock
  model. CI creates no kind cluster.
- Scan results are a point-in-time record against the database downloaded at
  scan time and say nothing about future findings or about unscanned images.
- The kind binary from Homebrew is not byte-identical to the upstream release
  asset; the script enforces the version, not a binary hash
  ([`deploy/kind/README.md`](../deploy/kind/README.md)).
- The sigstore bundle published with the Trivy release was not verified (no
  `cosign` in the tested environment); the tarball checksum and the release's
  immutable flag were.
