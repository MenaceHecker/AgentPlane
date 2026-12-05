# Claude Code prompt: resolve P1-T7 review r1

Task: P1-T7 leader election and manager restart safety. Review r1 is CHANGES_REQUESTED.

## Start gate — do not code until a revised plan is approved

Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T7.md`, and
`agents/reviews/P1-T7-r1.md`.

The major finding is that `LeaderElectionReleaseOnCancel=true` can release the Lease
after controller-runtime's 10-second graceful-shutdown timeout even when a leader-only
runnable has not stopped. This violates the approved plan's requirement that the
leader-only runnables stop before release. The report and docs disclose the timeout
case, but disclosure does not satisfy that condition.

The current P1-T7 plan is not approved for the changed policy. Do not select a design,
edit product code, amend the plan, run tests, or push under the old approval. Claude
does not self-plan. If there is no Codex-authored plan revision with an explicit owner
approval recorded in the repository/session, stop and report that implementation is
waiting for that plan and approval.

## After the revised plan is approved

1. Confirm the approved plan revision names the release policy and the exact
   timeout-path behavior to implement and test. Follow its commit list and acceptance
   checks exactly; do not carry forward the old `LeaderElectionReleaseOnCancel=true`
   decision unless the revised plan explicitly approves it.
2. Implement the selected release behavior and a regression test that exercises the
   shutdown-timeout case. The evidence must establish the revised plan's stop/release
   invariant; a test of only the normal, quick shutdown path is insufficient.
3. Keep the scope limited to the revised P1-T7 plan. Do not change Tenant/Agent
   reconciliation policy, API/CRDs, dependencies, manager RBAC manifests, or the
   controller coverage threshold unless the approved revision explicitly lists them.
4. Keep these boundaries explicit:
   - No live cluster, kind, cluster kubectl, Docker cluster operation, cloud/provider
     command, `make test-drift`, or `make kind-down`.
   - The existing `agentplane-p1` cluster is not authorized for reuse or teardown.
   - The Events permission and the drift harness's retained Lease in `default` are
     separate owner decisions before any future live drift run; they do not authorize
     a live command in this task.
   - ADR-010 remains Proposed until the owner explicitly accepts its revised text.
   - Do not merge PR #28 or declare Phase 1 complete.
5. Preserve tests and raw evidence. Run every check in the approved revised plan,
   record command output and any failures honestly in `agents/runs/P1-T7.md`, update
   `docs/PROGRESS.md` only when that plan's review-readiness conditions are met, then
   push/update the draft PR for CI and stop for Codex review.

## Current review handoff

- Review: `agents/reviews/P1-T7-r1.md` (commit `218749e` on
  `phase-1/p1-t7-review`).
- Product/evidence branch: `phase-1/restart-safety`, draft PR #28, head `d96643a`.
- Current result: P1-T7 is CHANGES_REQUESTED. The original plan is PLANNED, but its
  approval does not cover a revised release policy.
- The review also records a non-blocking test-count discrepancy and the future owner
  decisions about Events permission and the `default` Lease namespace.

If the revised plan gate is not met, make no changes and return the specific missing
approval or plan reference.
