# Claude Code prompt: fix P1-T7 Revision 2 review finding 1

Mode: implement the single major finding from P1-T7 review r2. Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T7.md` Revision 2, `agents/reviews/P1-T7-r2.md`, `docs/adr/ADR-010-manager-leader-election.md`, and the latest Revision 2 section of `agents/runs/P1-T7.md` before editing.

The owner approved Revision 2 on 2026-12-04. This prompt authorizes the plan-scoped assertion fix only. It does not authorize a live cluster operation or merge.

## Branch and workspace

- Work on `phase-1/restart-safety`, never `main`.
- The review is committed as `2441380` on `phase-1/p1-t7-review-r2`. Confirm that commit/review is available and that the executor branch contains the approved plan. If the task branch needs the review/progress update, integrate the review branch with a normal merge; do not rebase, reset, or cherry-pick.
- Preserve all unrelated user workspace changes. Do not stage or restore the pre-existing prompt-file deletions or the untracked requirements DOCX.
- No cluster command of any kind: no kind, cluster `kubectl`, Docker cluster operation, `make test-drift`, `make kind-down`, or live harness. `agentplane-p1` is not authorized for reuse or teardown. No cloud/provider command and no merge.

## Finding to fix

In `internal/apitest/manager_leader_election_test.go`, `awaitExpiryTakeover` currently checks `last.at.Add(electionLeaseDuration - time.Second)`. This lets the standby acquisition pass almost one second before the 15-second Lease duration, contrary to the approved plan's requirement that takeover happen only after the old Lease expires. The reported measured runs were later than 15 seconds, but the assertion is too loose.

Tighten the test to prove that the standby acquisition and its first controller write occur no earlier than the old leader's **last successful Lease renewal plus the full 15-second duration**. Prefer using the Lease `renewTime` from the decoded request body or a carefully captured API-server Lease object. If recording request-body values, capture the timestamp from the last successful holder-bearing renewal, not merely a local request-arrival time. Use only a documented precision allowance justified by the timestamp representation (for example microsecond serialization), never a one-second allowance. Keep the bounded eventual deadline based on the 15 s lease, 2 s retry and the existing 8 s scheduling/API margin.

Preserve all current checks:

- no empty-holder Lease update from either manager;
- the Lease still names A after clean stop and after the 10-second shutdown timeout;
- the timeout returns the grace-period error and the command exits nonzero immediately;
- B performs no controller write before expiry;
- every B write follows B's acquisition and A's last recorded write;
- the timeout stand-in is accurately described as in-process; it is not an OS process kill;
- clean stop, timeout, partial recovery, Tenant deletion and restart all use the tightened expiry assertion;
- keep the release-enabled control and prove it fails because the Lease is released / the standby acts early.

Do not weaken writer ordering, no-release checks, failure handling, or the strict expiry boundary to make the test pass. If the test cannot observe a sufficiently precise successful renewal timestamp with the existing probe, extend that probe and make the evidence explicit. If the approved expiry rule cannot be tested without another policy choice, stop and request a plan revision rather than improvising.

## Commit and evidence

Make one focused commit, for example `test(manager): assert full Lease expiry before takeover`.

Files should be limited to the election test and any directly required probe helper, followed by the P1-T7 run report/evidence and `docs/PROGRESS.md` updates. Do not change manager behavior, API/CRDs, dependencies, RBAC, coverage thresholds, ADR policy, or unrelated tests.

Append a new section to `agents/runs/P1-T7.md`; retain all previous report text and raw logs. Include the tested source SHA, exact results, timestamp definition/precision and tolerance, and a clear description of the stand-in. Update the tracker honestly; P1-T7 remains CHANGES_REQUESTED pending Codex re-review. Do not claim task approval or Phase 1 completion.

## Required acceptance

Run every approved Revision 2 acceptance check, preserving exact output under a new run-evidence directory. Run each of these exact commands and record its exit status:

- `go test ./internal/manager ./cmd/manager`
- `make test-envtest ENVTEST_K8S_VERSION=1.35.0`
- `make test-envtest ENVTEST_K8S_VERSION=1.37.0`
- `make test-controller-coverage`
- `make fmt-check`
- `make lint`
- `make test`
- `make contracts-check`
- `make check-generated`
- `make build`
- `make drift-harness-test` (offline/stub-only)
- `make supervisor-test`
- `make smoke-cleanup-test`
- `make kind-config-test`
- `make make-args-test`
- `make image-scan-test`
- `make mock-smoke`
- `make secrets`
- `make secrets-history`
- `make secrets-selftest`
- `git diff --check`

No cluster/image/provider command.

Both envtest versions must pass with zero skips. In a disposable clean checkout, change only `LeaderElectionReleaseOnCancel=false` to `true`, run the Kubernetes 1.35.0 envtest suite, and prove the revised timeout/expiry assertion fails. Restore the mutation and verify the source is byte-identical to the tested source. Keep the existing election-disabled control evidence; rerun it only if this change affects its tested source or the prior evidence is no longer applicable. Save the exact mutation, hashes, output and restoration check under `agents/runs/P1-T7/`.

The current CI run `47460279802` was for `071abdb` and still had gitleaks pending at review time. Push the fix and evidence, verify all final-head CI jobs and GitGuardian pass on the new head, and leave PR #28 in draft. Do not merge.

The separate owner decisions remain unresolved: Events `create` permission, the Lease left in `default` by any future live drift run, and acceptance of ADR-010. None authorizes live use of `agentplane-p1` or `kind-down`.

At the end, report the commit, exact test and CI results, final pushed SHA, and any remaining limitation. Keep the executor status at CHANGES_REQUESTED pending Codex re-review.
