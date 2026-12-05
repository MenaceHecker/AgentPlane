# Claude Code prompt: implement P1-T7 Revision 2

Mode: execute the owner-approved P1-T7 plan Revision 2. Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T7.md` in full, `agents/reviews/P1-T7-r1.md`, `docs/adr/ADR-010-manager-leader-election.md`, and `agents/runs/P1-T7.md` before changing files.

The owner approved Revision 2 on 2026-12-04. The approved policy is `LeaderElectionReleaseOnCancel=false`. The previous 2026-12-03 approval does not cover this policy. The plan approval authorizes the offline implementation and acceptance checks only.

## Branch and workspace

- Work on `phase-1/restart-safety`, never `main`.
- The approved plan revision and approval are currently recorded on `phase-1/p1-t7-review` in commits `e02b541` and `863ba9f`. Before implementation, confirm both commits (or their exact content) are present on the executor branch. If not, merge the plan/review branch into `phase-1/restart-safety` with a normal merge; do not rebase, reset, or cherry-pick. Preserve all unrelated user workspace changes.
- Confirm the tracker says P1-T7 is `CHANGES_REQUESTED` pending implementation and review, and the plan says Revision 2 is `PLANNED` and owner-approved.
- Keep all pre-existing prompt-file deletions and the untracked requirements DOCX untouched and unstaged.
- Do not run any cluster command: no kind, cluster `kubectl`, Docker cluster operation, `make test-drift`, `make kind-down`, or live harness. `agentplane-p1` is not authorized for reuse or teardown. No cloud/provider command, merge, or Phase 1 completion.

## Scope and invariant

Implement only the approved Revision 2 follow-up in `agents/plans/P1-T7.md`:

1. Set `LeaderElectionReleaseOnCancel=false`. Do not add a custom lock or voluntary Lease release. After clean stop or shutdown timeout, retain the Lease record and let the standby acquire only after normal Lease expiry.
2. Preserve default election timings (15 s lease, 10 s renew deadline, 2 s retry period), required explicit election namespace, fixed Lease identity, default-on election, in-process-only test opt-out, fail-closed behavior, standby webhook, cache-started readiness, and the current Lease-only permission boundary.
3. Keep the command's run-then-exit behavior: a shutdown timeout returns an error, `main` reports it and exits nonzero without further work. Keep the existing `main()` AST test.
4. **Invariant:** the manager never voluntarily releases its Lease, so a standby cannot acquire through a release before the old leader's Lease has expired. A Lease is coordination, not a fencing token.

Do not change Tenant or Agent reconciliation policy, API/CRDs, dependencies, manager RBAC manifests, or the 70% controller coverage threshold. Do not add timing flags. ADR-010 must remain `Proposed`; changing its text does not constitute owner acceptance.

## Required regression work

- Update manager unit tests and comments in `internal/manager/manager.go` and `cmd/manager/main.go` for the no-release policy. Keep `cmd/manager/main.go`'s immediate error-to-nonzero-exit contract.
- Rewrite the existing voluntary-handoff envtest to assert there is no Lease update with an empty holder and that B takes over only after Lease expiry. Preserve the single-writer assertion: every controller write by A precedes B's first controller write. This is a plan-directed policy change, not a weakening.
- Add a shutdown-timeout envtest on each pinned Kubernetes version. A leader-only reconcile/runnable must remain blocked past the real 10 s `ShutdownTimeout`; cancel A and use the request/writer probe to assert:
  - no empty-holder release update occurs;
  - A's `Run` returns an error within the shutdown bound plus margin;
  - B performs no controller write before the last successful renewal has aged through the 15 s Lease duration;
  - B acquires only after expiry and after A's last recorded write.
- Use bounded eventual assertions derived from the observed Lease `renewTime`, the 15/10/2 s settings and an explicit 8 s API/scheduling margin. Do not use a fixed sleep as the assertion. Do not shorten production defaults or add a CLI timing override. Keep runtime reasonable by using one timeout scenario per envtest version and the existing shared API server.
- Envtest cannot kill an OS process. Label any blocked reconcile/runnable as an in-process stand-in. Release the test blocker in a way that preserves the assertions and avoids a leaked goroutine; if the planned ordering cannot be tested without weakening the invariant or creating a false pass, stop and report the precise conflict for a plan revision.
- Preserve all existing election, standby, Lease-denial, event-denial, recovery, pending-deletion, no-op restart, webhook, and ownership assertions. Do not treat a denied Event write as a permission grant.

## Documentation and owner decisions

Update ADR-010 (still Proposed), `docs/local-development.md`, comments in manager/command source, and the P1-T7 run report to remove claims that a voluntary stop releases the Lease. State that clean and timed-out stops retain the record until expiry; document timeout error/exit behavior and envtest limits. Keep the statement that a Lease is not a fencing token. Preserve the run report's historical evidence and append new results rather than rewriting raw logs. Correct the non-blocking test-count discrepancy: there are ten top-level election test functions, not nine.

Keep these three owner decisions explicitly open and separate; do not infer an answer or grant permission:

1. Whether a deployed manager should receive core Events `create` permission in its election namespace.
2. Whether a future live drift-harness run may leave the Lease in `default` until it expires.
3. Whether the owner accepts the revised ADR-010 text.

None authorizes a live operation. No cluster reuse or `kind-down` is authorized. P1-T7 is not Phase 1 completion; the owner runs the Phase 1 exit gate.

## Commit list

Follow the approved Revision 2 commit list, keeping each commit small and reviewable:

1. `fix(manager): retain election lease during shutdown` — manager config, command comments, and focused unit tests.
2. `test(manager): cover expiry-based shutdown handoff` — both handoff envtests and only required helpers.
3. `docs(manager): document lease expiry on stop` — ADR-010, local-development docs, appended run report and raw acceptance/control evidence.
4. `docs: update P1-T7 progress` — tracker only, after all checks and evidence are complete. Keep P1-T7 `CHANGES_REQUESTED` until Codex review.

## Acceptance checks

Run and retain exact command output for every check in the plan:

```text
go test ./internal/manager ./cmd/manager
make test-envtest ENVTEST_K8S_VERSION=1.35.0
make test-envtest ENVTEST_K8S_VERSION=1.37.0
make test-controller-coverage
make fmt-check
make lint
make test
make contracts-check
make check-generated
make build
make drift-harness-test
make supervisor-test
make smoke-cleanup-test
make kind-config-test
make make-args-test
make image-scan-test
make mock-smoke
make secrets
make secrets-history
make secrets-selftest
git diff --check
```

Both envtest versions must pass with zero skips, including clean-stop expiry and shutdown-timeout regressions. Confirm election integration tests run in both CI envtest jobs and manager tests do not inflate either controller coverage group.

In a disposable clean checkout, run the plan's two controls: (1) revert only `LeaderElectionReleaseOnCancel=false` to `true` and prove the timeout regression fails on Kubernetes 1.35.0 by detecting release/early standby activity; (2) retain the existing election-disabled control proving the single-writer/takeover assertions fail. Restore each mutation and verify the tested source is restored byte-for-byte. Save exact mutation diffs, hashes, and unedited command output under `agents/runs/P1-T7/controls/`. Never mutate the working branch.

Record tested source SHA, both API-server versions, test/skip counts, Lease holder and renewal ordering, timeout/error behavior, coverage, controls, all failures and fixes, and the explicit limitations in `agents/runs/P1-T7.md` and its evidence directory. No raw output may be edited to make it look clean. Do not mark the task `READY_FOR_REVIEW` until all approved checks, evidence, push, and final-head CI/GitGuardian pass. Do not merge.

At the end, report commits, exact test results, any blocked checks, final branch/head, CI status, and the three unresolved owner decisions. If any implementation choice requires changing the approved contract, stop and request a plan revision instead of improvising.
