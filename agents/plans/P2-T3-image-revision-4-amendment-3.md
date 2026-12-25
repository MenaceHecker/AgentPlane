# Plan amendment 3: P2-T3 offline CI timeout

Status: PLANNED — owner directed this revision
Branch: `phase-2/budget-accounting`
Parent: amendment 2 at `f17e4a8`; r14-reviewed code fix at `0d0e891`
Scope: close r14-1 only. Choose option 1: job bound 15→17 minutes and offline rebuild step 3→5 minutes. Keep the existing 4-minute harness step and 6-minute database step unchanged.

## Goal and rationale

The complete `test_image_rebuild.py` suite remains intact. The two timed-out CI runs spent 182.9 and 191.1 seconds in the rebuild-controls step, exceeding the existing 180-second bound. The job's step limits currently total 15 minutes. Raise the budget-store job ceiling to 17 minutes and the rebuild-controls step ceiling to 5 minutes, preserving the other step limits and leaving two minutes of job headroom for unbounded setup/validation/export work.

## Exact authorized file changes

1. `.github/workflows/ci.yml`
   - In `jobs.budget-store`, change the job-level `timeout-minutes` from `15` to `17`.
   - In the step named `Offline rebuild-tooling controls`, change `timeout-minutes` from `3` to `5`.
   - Do not change any other job/step timeout, command, condition, workflow trigger, or matrix.
2. `scripts/tests/test_image_rebuild.py`
   - In `test_the_rebuild_suite_runs_in_ordinary_ci_after_gitleaks_and_before_the_image_gate`, update the expected step timeout from `3` to `5`.
   - In the same test, update the sum-of-step-timeouts ceiling from `15` to `17`.
3. `scripts/tests/test_budget_store.py`
   - In `test_repository_disagreement_is_rejected`, update only the expected `budget-store` job timeout substring from `15` to `17`; keep the mutation to `30`, so the control still proves that an incorrect job timeout is rejected.
   - In `test_the_budget_job_keeps_its_bound_and_leaves_time_for_export`, update the pinned job timeout regex from `15` to `17` and the sum-of-step-timeouts ceiling from `15` to `17`.

These are the only test assertions the executor may change. Preserve every test, mutation control, assertion other than those five literal/bound expectations, and both complete test commands. In particular, do not reduce the harness-control or database-matrix limits to fit the old 15-minute job ceiling.

## Commit list

1. `ci(ci): expand budget-store job timeout` — the two workflow values above.
2. `test(ci): update budget job timeout assertions` — only the exact assertions listed above.
3. `docs(agents): record P2-T3 CI timeout run` — record the raw local test/check results and the hosted-CI authorization status in `agents/runs/P2-T3.md`.
4. `docs: update P2-T3 progress` — record the new planned bounds and remaining gates in `docs/PROGRESS.md`.

## Acceptance checks

- [ ] Inspect the diff: only the two named workflow values and the five exact test expectations/bounds above change in code/tests.
- [ ] Run the complete offline rebuild suite and complete offline budget-store suite; record raw results.
- [ ] `git diff --check` exits 0.
- [ ] Do not claim local/offline tests as a successful hosted CI run.
- [ ] A successful ordinary CI run on the exact implementation head remains required before r14 can be reconsidered.

## Hosted CI authorization

The ordinary CI workflow runs the `Complete database matrix` step, so owner approval of this plan does not authorize dispatching that hosted run. After implementation and local checks, Claude must stop and report the exact candidate head. The owner must then separately authorize pushing that exact head and starting the ordinary hosted CI run, explicitly acknowledging that it executes the budget-store database matrix. Without that separate current-session authorization, do not push, dispatch, or otherwise trigger CI; record hosted CI as blocked. Do not use an alternate workflow or claim a passing CI result from an earlier head.

## Executor limits and remaining gate

Do not change product code, test behavior outside the exact assertions above, scanners, evaluators, runtime pins, workflows other than the two values above, or other timeout bounds. Do not release a request, merge, set `APPROVED_PLAN_COMMIT`, or start any Docker, build, scan, database, or cloud operation.

The real compiler-probe archive size, duration, and runner disk use for both platforms remain a separate pre-release gate and require separate owner-authorized live measurement. This CI amendment does not authorize those operations.
