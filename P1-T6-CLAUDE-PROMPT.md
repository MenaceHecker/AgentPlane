# Claude Code prompt — P1-T6 review fixes (offline only)

Mode: implement the P1-T6 r1 harness findings on `phase-1/drift`, draft PR #24. The owner approved the revised plan (“I approve the plan.”); see `agents/plans/P1-T6.md` and `docs/PROGRESS.md`. Read `AGENTS.md`, the tracker, the full revised plan, `agents/reviews/P1-T6-r1.md`, `agents/runs/P1-T6.md`, and the relevant raw offline/live evidence before editing.

P1-T6 remains **CHANGES_REQUESTED**. Work only on the offline harness fixes below. Do not change production Go/controller/API/CRD/RBAC/deployment behavior. Do not run any cluster command (`kind`, `kubectl`, Docker cluster operations, or live `make test-drift`), do not run `kind-down`, and do not try to reuse `agentplane-p1`. It already exists; the owner's earlier authorization permitted creating it only when absent and did not authorize reuse or teardown. Do not change `P1-T6` to READY_FOR_REVIEW or claim the live acceptance is complete.

The live run exposed a repeatable optimistic-concurrency conflict between the Agent reconciler and Kubernetes' Deployment controller. The approved plan selects option (c): keep the non-target-object invariant and count the Deployment edit trial as failed. Do not accept a transient `ReconcileError` or weaken the acceptance test. A production conflict-handling change requires a separate Codex plan and owner approval; do not implement it in this branch.

## Required harness fixes

1. **Exact Agent-child ownership proof.** In `scripts/test-drift.py`, make `owned_ok` match `internal/controller/agent_resources.go:IsOwnedByAgent`: all four ownership labels and exactly the controller owner reference with matching UID, name, kind, API version and `controller: true`. Any mismatch must refuse repair/cleanup. Add stub tests for wrong owner-reference name, API version, UID, kind and controller bit.
2. **Recorded-UID cleanup check.** `delete_verified` receives `expect_uid` but currently ignores it. Require the current object's UID to equal the UID recorded when this run created it, as well as the exact run label, before issuing deletion. Add a regression where a same-name replacement has the run label but a different UID; it must remain untouched and cleanup must fail closed. Preserve no-force/no-finalizer-removal behavior.
3. **Complete Deployment comparison.** Add the controller-managed `spec.template.metadata.labels` to the Deployment projection. Add a stub regression proving that differing template labels cannot satisfy the restored-state comparison.
4. **Effective user context audit.** The read-only `kubectl config view` currently goes through an environment that strips `KUBECONFIG`. Make that one read honor the effective user `KUBECONFIG`, while all cluster-touching commands continue to exclude ambient `KUBECONFIG` and use the harness's private kubeconfig plus `--context kind-agentplane-p1`. Add an offline test with a distinct temporary `KUBECONFIG` and default config; verify the effective context is audited and no cluster operation receives that environment override.

Do not change the monotonic timing boundary, strict `< 30.000s` threshold, namespace distinct-UID proof, matrix, cleanup scope, or negative-boundary semantics. The revised plan already records that namespace replacement may be proven by a distinct UID and that only the two repository CRDs are applied and left installed. Neither item authorizes any new live command.

## Work and evidence

1. Confirm branch `phase-1/drift`, inspect the worktree, and preserve the existing owner-managed deletions of other root prompt files and the untracked requirements DOCX. Stage only files in this task; do not restore, edit or stage those owner-managed paths.
2. Make small review-fix commits, one logical fix with its tests per commit. Do not amend existing commits. Update `agents/runs/P1-T6.md` with the fixes and offline results; retain raw command output and clearly state that the live Deployment conflict, incomplete matrix, and cluster authorization gates remain open.
3. Run offline checks only: `python3 -I -m unittest discover -s scripts/tests -p 'test_drift.py' -v`, `make drift-harness-test`, and relevant local format/lint/build checks. Do not run envtest or anything that invokes a cluster. Do not run the full live acceptance.
4. Confirm the workflow still runs only `make drift-harness-test` for this task. Commit the P1-T6 progress update as CHANGES_REQUESTED. Push the task branch/PR after the offline evidence is committed, following the repository handoff protocol. Do not merge.
5. Stop after these harness fixes. The separately planned Agent-controller conflict fix must be implemented, reviewed and merged before a complete P1-T6 live matrix can be accepted. Before any later live run, obtain explicit owner authorization to reuse the already-existing `agentplane-p1` cluster; `kind-down` still needs separate authorization naming that cluster.

Do not start P1-T7 or declare Phase 1 complete. If a requested check unexpectedly requires a cluster command, stop and report the exact command that was not run.
