# Plan amendment 4: P2-T3 expected-red CI criterion for review closure

Status: PLANNED (revised proposal at `cb4a9a4`, reviewed in r16; owner approved 2026-12-25. Hosted CI is not authorized by this approval.)
Branch: `phase-2/budget-accounting`
Parent: amendment 3 as revised at `ab824a8`; review r15 at `b970343`
Drafted by: Claude (executor), at the owner's direction. Planning is normally Codex's role, so Codex should
check this proposal before the owner approves it.
Scope: close r15-1 by replacing one acceptance criterion. No code, workflow, test, pin, gate or image change.

## What this replaces

Amendment 3 requires a successful ordinary CI run before r14 can be reconsidered. The PostgreSQL image gate is
unchanged, and earlier ordinary runs (for example 51679770681 at `4f5ca04`) failed there before any database
was created. A green run therefore needs a separate image decision. On approval, this amendment replaces that
one condition, in amendment 3 and in the r14 suggested fix. All other terms of amendment 3 stand.

The replacement outcome is **expected-red**: the workflow's conclusion is `failure`, for one specific reason.
Reports, the run report, progress notes and the PR must call it "expected-red" and must not call it successful
CI, a passing run or green.

It establishes only that the CI-bound changes work on a hosted runner. It is not image acceptance, image
disposition, SQL acceptance, approval of the task or permission to merge. Those stay separate, and P2-T3 stays
blocked on image disposition and SQL acceptance.

## Candidate head

`H` is the full 40-character SHA that a Codex review names as the CI candidate, with no open code finding.
The owner must first approve this amendment and that approval must be recorded in the plan (Status: PLANNED);
the approval-recording commit is not itself a hosted-CI authorization. `H` must contain that approved plan.
`origin/main` and the current remote `phase-2/budget-accounting` tip must both be ancestors of `H` when it is
pushed. The PR #43 head branch must be `phase-2/budget-accounting` and its base must be `main`.

With `H` set to the exact 40-character candidate SHA, push exactly one refspec:
`git push origin "${H}:refs/heads/phase-2/budget-accounting"`. Verify it is a fast-forward from the current
remote branch tip. This updates only the PR head branch; the existing open PR
then triggers `ci` for the pull-request merge ref. Do not push a tag, another branch, or a later commit before
collecting that run. Neither request file may be added or changed in the pushed range:
`agents/runs/P2-T3/image-rebuild-r4-request.json` and `agents/runs/P2-T3/image-evaluation-request.json`.

## Owner authorization

Approving this plan does not authorize hosted CI. The owner must separately authorize, in the current session,
pushing that exact `H` and running ordinary CI, acknowledging that the workflow includes the `Complete database
matrix` step. The harness should stop before creating a database, both at the gate and because the image
disposition is not `APPROVED`; that is an expectation the run has to confirm.

One authorization covers one run attempt. A re-run or another push needs a new authorization. Every attempt is
recorded, including ones that do not meet this criterion.

## Required evidence

All of E1 to E7 must hold for one run attempt. Anything missing or different means the criterion is not met.

**E1. Run identity.** The run is the `ci` workflow, event `pull_request` (PR #43), with `head_sha` equal to `H`.
Record the run ID, attempt, URL, conclusion (`failure`) and the checked-out merge SHA.

**E2. Jobs.** The exact run attempt's jobs API lists exactly these eleven jobs. Ten conclude `success`: `lint`, `unit-test`, `contracts`,
`generated`, both `envtest` versions (1.35.0 and 1.37.0), `drift harness (offline)`, `controller coverage`,
`gitleaks`, `image`. Only `budget store` concludes `failure`. No other job in this `ci` run attempt fails, and neither
`budget-image-evaluation` nor `budget-image-rebuild-r4` has a run for `H`.

**E3. Steps of `budget store`.**
- Every step before the matrix concludes `success`, including `Offline harness controls`,
  `Offline rebuild-tooling controls` and `Validate pins and tool identities`.
- The two suite logs each end `Ran N tests` followed by `OK` with no skips, where `N` equals the count recorded
  for `H` by a complete local run (122 and 137 at `b23cfc0`). Neither step reaches its time limit.
- The pin step prints `budget-store: --check OK`.
- `Complete database matrix` concludes `failure`, not by timeout or cancellation. `Verify the evidence` is
  `skipped`.
- `Export evidence`, `Show the complete retained output` and `Upload evidence` conclude `success`.

**E4. Export integrity.** The artifact `budget-store-<merge SHA>-<run ID>-<attempt>` downloads. Its
`export-manifest.json` has `complete: true`, nothing withheld or missing, and a passed secret check. Every file
it lists matches the recorded length and SHA-256, and no unlisted file is present apart from the manifest.

**E5. Source identity and unchanged gate.** In `source.json`: `head` is the merge SHA from E1, `tree` equals
`git rev-parse <H>^{tree}`, `clean` is true, and each listed file hash matches that file at `H`. Independently
record `git diff --name-only 20ca22bf2a86308a1442c145d6e4440386336393 <H>`; every changed path must be one of
`agents/plans/P2-T3-image-revision-4-amendment-4.md`, `agents/reviews/P2-T3-r15.md`,
`agents/reviews/P2-T3-r16.md`, or `docs/PROGRESS.md`. This pins the tested code, workflow, scanner, image pins
and gate to the r15-reviewed code snapshot, so a modified gate cannot manufacture the expected failure.

**E6. The gate failed, for findings.**
- `image-gate.json` has `status: "fail"` and `scanner_exit: 1`, and no `disposition` key. Exit 2 or any other
  value is an incomplete scan and does not qualify.
- `scan/trivy-version.json` records the pinned Trivy 0.76.2, `scan/trivy-report.json` is present, and
  `scan/scan.log` has `image-scan: GATE FAILED:` with a count of at least one. The count is recorded, not fixed
  in advance, because the vulnerability database changes.
- `pins-observed.json` names the pinned PostgreSQL reference and manifest digest in
  `scripts/budget-store-pins.json`.
- `RESULT.json` has `status: "FAIL"` and exactly one failure, beginning `the image vulnerability gate did not
  pass` and containing `no database was created`.

**E7. Nothing was created.** `commands.json` ends with `image-scan` (exit 1), every earlier entry exited 0, and
there is no `test-build`, `test-run` or `fixture-*` entry. In `fixture.json`, `container_id` is absent and
`cleanup_summary.container` is `none`, proving the harness did not create or retain a fixture; the workdir
cleanup summary is `removed`.

`--check-evidence` is not a criterion: it verifies passing runs and is expected to reject this one.

If the gate passes instead (for example after a database update), the harness should stop at the pending
disposition. That is not this outcome: record it and return to the planner.

## How to collect it

Read-only, after the authorized run has finished:

```bash
H=the_exact_40_character_candidate_sha
RUN=the_run_id
ATTEMPT=the_attempt_number
MERGE_SHA=the_checked_out_merge_sha
gh api "repos/MenaceHecker/AgentPlane/actions/runs/${RUN}"                          # E1
gh api "repos/MenaceHecker/AgentPlane/actions/runs/${RUN}/attempts/${ATTEMPT}/jobs?per_page=100" # E2, E3
gh api "repos/MenaceHecker/AgentPlane/commits/${MERGE_SHA}/check-runs?per_page=100" # supplemental check identities
gh run view "${RUN}" --attempt "${ATTEMPT}" --log                                # E3, merge SHA
gh run download "${RUN}" -n "budget-store-${MERGE_SHA}-${RUN}-${ATTEMPT}" -D /path/to/new-empty-dir # E4-E7
git rev-parse "${H}^{tree}"                                                       # E5
git diff --name-only 20ca22bf2a86308a1442c145d6e4440386336393 "${H}"            # E5
```

The executor commits the raw API responses, the complete `budget store` job log and the exported files
unchanged under `agents/runs/P2-T3/ci-expected-red-<run>-<n>/`, with a SHA-256 index, after a secret scan. The
artifact expires after 30 days, so it is not the record. The run report states PASS or FAIL for each of E1 to
E7. Codex verifies them from the committed files in a new review. If the secret scan flags anything, do not
commit it; record that and stop.

## Commit list (after the authorized run only)

1. `docs(agents): record P2-T3 expected-red CI evidence` — the evidence directory and run-report section.
2. `docs: update P2-T3 expected-red CI status` — `docs/PROGRESS.md`.

## Acceptance checks

- [ ] Codex has checked this proposal and the owner has approved it.
- [ ] The owner separately authorized the push and run for the exact `H`.
- [ ] E1 to E7 are each recorded with their evidence.
- [ ] No product code, workflow, test, pin, gate or disposition changed.
- [ ] No wording describes the run as successful or passing.

## Remaining gates and limits

Separate and unchanged: owner image disposition, real-store SQL acceptance, and merge. The live compiler-probe
archive size, duration and runner disk use **for both platforms** remain a pre-release gate needing separate
owner-authorized measurement; this run does not measure them. No request is released, `APPROVED_PLAN_COMMIT`
stays unset, and this amendment authorizes no Docker, build, scan, database, cloud or CI operation by itself.
