# Claude runner prompt: resume P1-T8 after P1-T7-F1 merge

Mode: resume execution and acceptance for the already-approved P1-T8 plan. Work on
`phase-1/netpol-enforcement`; do not create a new task branch or re-plan approved CNI/security
decisions. The current task branch is at `7afa2ad` and does not include the P1-T7-F1 merge. The
owner-approved P1-T8 plan is `agents/plans/P1-T8.md`; read it and follow it exactly, including its
approved image-verification revision.

## Merge the prerequisite and preserve workspace state

1. Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T8.md`, `agents/runs/P1-T8.md`, the
   merged P1-T7-F1 review and the P1-T7-F1 run report. Verify PR #30 is merged at
   `fe882791f16bb875f10bf7a262c5c661fdf94604` and that current `origin/main` contains it. Fetch
   origin and record the actual main SHA used.
2. Inspect the worktree before changing it. Preserve the untracked requirements DOCX and all
   pre-existing deleted root prompt files. Never stage, restore, delete, stash, or commit them. If
   their state prevents a safe branch merge, use a separate clean worktree for this branch; do not
   reset or clean the current workspace.
3. Merge current `origin/main` into `phase-1/netpol-enforcement` with a normal merge. Do not rebase,
   reset, cherry-pick, or merge into `main`. If a source conflict occurs, stop and record it for
   the owner. Resolve only an expected `docs/PROGRESS.md` conflict by preserving both the P1-T7-F1
   merge record (PR #30, `fe88279`) and the P1-T8 history/status. Reconcile the P1-T7-F1 tracker
   row to `MERGED`; keep P1-T8 `IN_PROGRESS` until this task's acceptance is complete.

The prior P1-T8 envtest 1.35.0 failure on `TestPartiallyReconciledOwnedStateIsCompletedByTheNextLeader`
is retained historical evidence from before PR #30. The fix is now merged. Rerun the full P1-T8
offline acceptance and clean-clone replay against the merged source; do not erase or rewrite the
old failure or diagnostic rerun. If any current offline check fails, stop before all live, kind,
Docker-daemon, CNI, fixture, and cluster commands. Record the failure and request a separate fix
plan if it is outside the approved P1-T8 scope.

## Owner authorization already granted

The owner approved the exact P1-T8 plan and authorized creating and using only the dedicated
cluster `agentplane-p1-netpol`. The owner separately authorized deleting that exact cluster only
after the complete run evidence is safely recorded and every fixture is verified absent. This
authorizes neither reuse nor inspection/mutation of `agentplane-p1` or `agentplane-p1-exit`, nor
any other cluster deletion. No cloud or provider command is authorized. Do not merge PRs or declare
Phase 1 complete.

The owner also approved the revised image-evidence contract: each Cilium Pod must be Ready, its
Pod-spec image must match the exact approved digest-pinned reference, every expected container
must be running, and each runtime-reported `imageID` must be non-empty and recorded separately.
Do not compare runtime `imageID` to the OCI index digest, query CRI, or add platform-manifest
resolution. Use only the Cilium v1.20.5 chart, image pins, topology, settings, matrix and cleanup
scope in `agents/plans/P1-T8.md`.

## Offline acceptance gate

Run every offline acceptance command in the approved plan on the merged task branch and record
the command, exit status, relevant raw output, tool versions, and resulting status. Then repeat
the complete offline acceptance in a clean clone at the exact tested source SHA. Include, at
minimum:

- `go test -count=1 ./cmd/netpol-probe ./cmd/netpol-cleanup`
- `python3 -I -m unittest discover -s scripts/tests -p test_network_policy.py -v`
- `make netpol-harness-test`
- The pinned `helm template` check; network access is limited to the approved pinned chart
  registry, and it must not contact a cluster.
- `make kind-config-test`, `go test -count=1 ./internal/kindshape`, `make fmt-check`, `make lint`,
  `make test`, `make contracts-check`, `make check-generated`, `make build`, and
  `make drift-harness-test`.
- Envtest on Kubernetes 1.35.0 and 1.37.0 with zero skips; `make test-controller-coverage` with
  each controller at or above the existing 70% threshold.
- The Phase 0 regression batch and `make secrets`, `make secrets-history`, and
  `make secrets-selftest`.
- `git diff --check`, and a clean-clone replay with empty post-check status. Keep failures and
  retries visible; do not replace a failed result with a later pass.
- The disposable enforcement-off sensitivity control required by the plan. Retain its separate
  evidence, show that the formerly denied paths become reachable with the policy absent, restore
  the controller-created policy, and verify the baseline denies again.

Do not weaken or skip tests to clear the previous failure. No live command is allowed until every
offline command and the clean-clone replay pass on the merged source. If the merge or any offline
acceptance reveals a design/scope issue, stop and report it in `agents/runs/P1-T8.md`; do not
improvise.

## Live acceptance (only after the offline gate passes)

Use a fresh private 0700 run directory and kubeconfig; unset ambient `KUBECONFIG` for child
processes. Keep the user's current context unchanged and record a read-only before/after
comparison. Before the first live command, use `kind get clusters` to confirm the exact name
`agentplane-p1-netpol` is absent. If it exists or identity is ambiguous, stop without inspecting
or modifying it. Do not inspect or mutate either existing Phase 1 cluster.

Create only `agentplane-p1-netpol`, using exactly the kind config and command in the approved
plan. Verify the private kubeconfig contains only this cluster and has
`kind-agentplane-p1-netpol` as current context. Every kubectl and Helm API command must explicitly
use the private kubeconfig and context; the manager gets only the private kubeconfig and
`--leader-election-namespace default`. Install only the pinned Cilium chart and image digests.
Before any Tenant fixture, verify the planned node topology/labels/taint, Pod CIDR, kernel and
Cilium readiness/image criteria. Stop closed on any mismatch.

Run the complete TCP/DNS matrix once. Check listener health and same-run positive controls before
counting any denied connection. A timeout alone is never a passing deny. Run the policy-absent
sensitivity control separately once, restore the exact controller-created policy, and verify the
baseline denied paths before completing the matrix. Do not retry a failed or partial matrix to
hide the result. The approved plan's table contains the same Tenant-to-CoreDNS deny row twice;
the implemented matrix has that unique path once plus its positive DNS control. Treat the second
table row as a duplicate documentation entry, do not invent an additional network path, and
disclose this discrepancy in the run report.

Record raw evidence under `agents/runs/P1-T8/` without editing earlier evidence. Capture object
names/kinds/namespaces/UIDs/ownership markers, run label, commands and exit statuses, image pins
and runtime IDs, CNI/node versions, timings, matrix results, context comparison and cleanup.
Reap the manager before removing its owned workdir. If an identity or cleanup check fails,
refuse cleanup, retain evidence and the cluster, and never force-remove a finalizer or touch an
unrelated object.

After the full report/raw logs are saved and all fixture UIDs are verified absent, recheck that
the exact `agentplane-p1-netpol` cluster exists and delete only it with the plan-authorized
`kind delete cluster --name agentplane-p1-netpol`. Verify that exact cluster is absent and record
the result. Do not use `kind-down`, wildcard cleanup, or delete any other cluster. If evidence or
fixture cleanup is incomplete, keep the cluster and stop.

## Handoff

Append the resumed execution and acceptance results to `agents/runs/P1-T8.md`; preserve the prior
blocked and failed-attempt sections verbatim. Commit only P1-T8 files and the necessary tracker
update. Mark P1-T8 `READY_FOR_REVIEW` only when the offline replay and authorized live acceptance,
cleanup, and teardown evidence are complete; otherwise leave it `IN_PROGRESS` and state the
blocker. Never mark it `APPROVED` or `MERGED`. The owner decides on review/merge and runs the
Phase 1 exit gate. Do not claim AKS/production behavior, universal isolation, ICMP behavior,
gateway egress policy, or Phase 1 completion.
