# Claude Code prompt: synchronize and implement P1-T7

Task: P1-T7, leader election and manager restart safety.

## Start gates and synchronization

1. Read `AGENTS.md`, `docs/PROGRESS.md`, and the complete approved `agents/plans/P1-T7.md`. The owner approved the plan as written on 2026-12-03. Confirm the plan is `PLANNED`; do not change it or expand its scope.
2. The P1-T6 r8 review and tracker reconciliation have now merged through PR #27. Fetch `origin/main` and verify the merge commit is `2b952c66cff80b0848a5484477737136ca415e45`, that it contains `agents/reviews/P1-T6-r8.md`, and that `docs/PROGRESS.md` records its outcome. If these checks fail, stop and report the discrepancy; do not push, cherry-pick, or merge the review branch yourself.
3. Confirm you are on `phase-1/restart-safety` and inspect the worktree. Preserve the known unrelated root prompt deletions and the untracked requirements DOCX; do not stage, restore, or delete them. Merge `origin/main` into `phase-1/restart-safety` with a normal merge (no rebase, reset, or cherry-pick). Resolve only necessary conflicts while preserving the approved P1-T7 plan, its approval record, tracker history, and the merged P1-T6 r8 outcome. Confirm P1-T7 remains PLANNED and the r8 result is reconciled before editing product code. If the merge has unexpected conflicts or would touch unrelated owner-managed files, stop and report them.
4. Do not stage, restore, or delete the pre-existing root prompt deletions or `AgentPlane_Requirements_and_Phased_Plan.docx`.

## Scope and safety

- Implement only the approved P1-T7 commit list and acceptance checks in `agents/plans/P1-T7.md`.
- No live cluster command of any kind: do not run `kind`, cluster `kubectl`, Docker cluster operations, `make test-drift`, `make kind-down`, or any equivalent. The existing `agentplane-p1` cluster is not authorized for reuse; `kind-down` is not authorized.
- Use only disposable local envtest API servers for Kubernetes integration tests. Do not run cloud, provider, image, or live deployment commands.
- Do not change Tenant or Agent controller policy, API/CRDs, dependencies, controller RBAC, deployment manifests, or the coverage threshold. If the approved design cannot be implemented safely, stop and append the issue to the run report for a Codex plan revision.
- Do not weaken, skip, delete, or relabel tests. Keep raw logs unchanged; record unavailable checks as blocked or not run.
- Do not merge the task PR or claim Phase 1 completion. Preserve unrelated worktree changes.

## Approved design to implement

- Leader election is enabled by default in `cmd/manager`; expose no CLI or environment switch that disables it. Require an explicit `--leader-election-namespace`, use the fixed `agentplane-controller-manager` Lease ID, and explicitly select the Lease lock.
- Use controller-runtime v0.25.3 defaults: lease duration 15s, renew deadline 10s, retry period 2s. Do not add timing flags.
- Keep `LeaderElectionReleaseOnCancel=true` only if the pinned manager shutdown path proves that leader-only runnables stop before release and the executable exits immediately after `manager.Run` returns. If that guarantee cannot be shown, stop for a plan revision.
- Tests may disable election through the approved in-process test option only; it must not be available from the CLI or environment.
- Keep `/healthz` as process health and `/readyz` as cache-started. A standby remains ready and continues serving its configured webhook. The webhook stays opt-in, TLS protected, loopback only, and is not deployed by this task.
- Add no manager RBAC manifest. Document only the exact-name Lease permission in the configured namespace; verify the pinned lock calls. If election event recording requires permission beyond Lease access, stop and report the exact need for owner approval.
- State the Lease limitation honestly: it is not a fencing token and cannot guarantee safety under arbitrary pauses, partitions, or clock faults.

## Required implementation and evidence

Follow the six commits and file lists in the plan. In envtest on both Kubernetes 1.35.0 and 1.37.0, test two managers sharing one Lease: one leader, a standby that does not write, voluntary stop and bounded takeover, an expired-Lease takeover explicitly labeled as a crash simulation, fail-closed Lease API behavior, recovery from partial reconciliation, Tenant deletion across handoff, restart with unchanged owned-object resourceVersions/status and no duplicate events, and webhook availability on a standby. Use bounded eventual assertions, not fixed sleeps. Include a recorded writer/reconcile probe and the plan’s election-disabled control; a control that does not fail is a blocker.

Record all checks, tool versions, raw outputs, Lease transitions, measured handoff bounds, object inventories, resourceVersion/event comparisons, controls, deviations, and limitations in `agents/runs/P1-T7.md` and `agents/runs/P1-T7/`. Do not claim a real SIGKILL, kubelet restart, running Pod, drift-under-restart result, or live kind validation.

Run every exact acceptance command in the plan, including both envtest versions, controller coverage, Phase 0 regression batch, secret checks, drift harness tests (stubs only), and the disposable election-disabled control. Check `git diff --check` and final-head CI. Commit one logical change at a time, update progress to `READY_FOR_REVIEW` only when every approved check and evidence item is complete, then push the branch and open or update a draft PR if needed for CI. Do not merge.

At completion, report the tested source SHA, commits, test results, CI result, any owner decision or blocker, and confirm no live cluster command ran. The owner has already approved this plan; do not ask for that approval again. Push the task branch and open or update a draft PR only after the planned work and evidence are complete, then stop for review. Do not merge.
