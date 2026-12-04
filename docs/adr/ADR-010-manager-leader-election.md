# ADR-010: Manager leader election and restart safety

Status: Proposed. The owner approved the P1-T7 plan, which proposes this policy, as written on 2026-12-03 (see the plan and `docs/PROGRESS.md`). That approval is not an explicit acceptance of this ADR's text, so it stays Proposed until the owner records acceptance; anything not listed here is not a decision.
Requirements: FR-CTL-7, FR-CTL-1, FR-CTL-2, FR-CTL-3, FR-CTL-6, NFR-4, NFR-7
Plan: [P1-T7](../../agents/plans/P1-T7.md)

## Context
The controller manager (P1-T1) deliberately ran without leader election. More than one manager replica must be able to run for availability, but two replicas must never reconcile the same Tenant or Agent at the same time, a standby must take over when the leader stops or dies, and a replacement manager must find an already-settled cluster and change nothing. The admission webhook (P1-T4) must keep answering on every replica, including a standby.

## Options considered
| Option | Summary | Main trade-offs |
| --- | --- | --- |
| A. No election; one replica | Simplest | No availability; a rolling restart has a gap; nothing stops an accidental second manager from reconciling concurrently |
| B. Lease-based election (controller-runtime) | One `coordination.k8s.io` Lease named by every replica | Standard, small permission footprint; coordination, not fencing |
| C. ConfigMap/Endpoints locks | Older lock types | Deprecated; larger write surface; not chosen |
| D. Election off in tests, on in the command | Test-only in-process opt-out | Keeps many-manager envtests possible without a CLI switch that can silently disable election |

## Decision (proposed specification)
1. **Election is on by default in the manager command and cannot be switched off from the command line or the environment.** There is no flag or variable that disables it. Tests build managers in one process and may disable election only through an in-process option (`Options.DisableLeaderElection`) that the command never sets.
2. **One stable lock identity.** The lock is a `Lease` (`leases` resource lock selected explicitly) named `agentplane-controller-manager`. Every replica must use the same name and the same namespace.
3. **The namespace is explicit.** The command requires `--leader-election-namespace`; it never discovers a namespace from a kubeconfig context or the pod. The namespace must be a valid DNS label and must already exist.
4. **Timings stay at the pinned controller-runtime v0.25.3 defaults**: lease duration 15 s, renew deadline 10 s, retry period 2 s. No timing flags are added.
5. **`LeaderElectionReleaseOnCancel` is true**, on this reading of the pinned source (`pkg/manager/internal.go`, `engageStopProcedure`): on a context cancel the manager first stops its non-leader runnables, then waits for its leader-election runnables (the Tenant and Agent controllers) to stop, then the caches, webhooks and HTTP servers; only after that does the deferred step cancel the election context, which releases the Lease. The release therefore follows the controllers' stop on the normal path. The setting is safe only because the command returns from `manager.Run` and exits immediately, with no work after it. **Limit:** if the leader-election runnables have not stopped within the graceful shutdown timeout (`ShutdownTimeout`, 10 s), `Start` stops waiting, still releases, and returns an error; a reconcile still in flight at that moment is abandoned by the process exit that follows, so a new leader can begin up to one retry period after the release while the old process is still exiting. If the manager loses its Lease without being asked to stop, `Start` returns an error and the process exits.
6. **Health and readiness do not change.** `/healthz` is process health; `/readyz` means the cache has started. A standby is ready and keeps serving the webhook, because the webhook server is not a leader-election runnable. Neither probe says anything about leadership or reconciliation. The webhook stays opt-in, TLS-protected and loopback-only; this ADR adds no Service, certificate distribution or public listener.
7. **Future RBAC boundary (documentation only; no manifest is added here).** The Lease lock makes these calls on the one named Lease in the configured namespace: `get`, `create` and `update` (`resourcelock.LeaseLock.Get/Create/Update` in the pinned client-go). A manager identity needs exactly those three verbs on `leases` in `coordination.k8s.io`, restricted by `resourceNames: [agentplane-controller-manager]` where the API allows it (`create` cannot be name-restricted by the RBAC authorizer), and nothing more for election: no `list`, `watch` or `delete`, and no access to other Leases. Election also records `LeaderElection` events through the event recorder; whether that needs an Events permission, and whether denied event recording affects election, is established by the envtest evidence in the P1-T7 run report. No permission beyond the Lease is documented or granted until the owner approves it.
8. **Restart safety is level-triggered reconciliation, not state.** A manager that starts over a settled cluster must make no spec or status writes and emit no new events, because reconciliation compares observed state with desired state and writes nothing when they match. No manager state is required to survive a restart.

## Consequences
- Two replicas can run; the standby serves webhooks and metrics but runs no controller.
- **A Lease is coordination, not a fencing token.** The single-leader property relies on controller-runtime stepping down when it cannot renew and on a working API server. It is not an absolute guarantee under arbitrary process pauses, network partitions, or clock faults: a paused leader may still be mid-reconcile when its lease expires and a new leader starts. Writes are not fenced; the existing optimistic-concurrency and idempotent reconcile rules limit the damage but do not eliminate the overlap.
- Takeover latency after a crash is bounded by the lease duration plus the retry period (about 15 s plus up to 2 s); after a voluntary stop it is bounded by the retry period. These are design bounds from the pinned defaults; measured envtest handoffs are recorded in the run report and are not a live or kubelet measurement.
- The manager now needs an existing namespace and Lease access, so running it needs an explicitly configured election namespace.

## Requirement mapping
| Requirement | How this decision addresses it | Enforced at (phase / component) |
| --- | --- | --- |
| FR-CTL-7 | One shared Lease; only the elected manager runs the controllers; a standby takes over after a voluntary stop or an expired Lease | `internal/manager`, `cmd/manager`; envtest in `internal/apitest` |
| FR-CTL-1, FR-CTL-2 | Owned resources stay complete and attributable across a handoff, including a Tenant deletion in progress | envtest handoff cases |
| FR-CTL-3, FR-CTL-6 | A replacement manager over settled state writes nothing and emits no duplicate events | envtest restart case |
| NFR-4 | Not re-measured here; P1-T6 measured drift correction. Election/takeover bounds are recorded separately | P1-T6 evidence; P1-T7 run report |
| NFR-7 | The independent 70% Tenant and Agent coverage gate is unchanged | `make test-controller-coverage` |

## Validation
Two managers sharing one Lease on a disposable envtest API server (Kubernetes 1.35.0 and 1.37.0): one leader, a non-reconciling standby proven by a recorded writer probe, voluntary stop and bounded takeover, an expired-Lease takeover as a **crash simulation** (not a real process kill), fail-closed behavior when Lease requests are denied, partial-reconcile recovery, Tenant deletion across a handoff, restart with unchanged resourceVersions and events, and webhook availability on a standby; plus an election-disabled control that must fail. Envtest has no kubelet, no real process kill, no Deployment controller and no garbage collector, so none of those is claimed. No live validation is part of this ADR.
