# Plan amendment 3: P2-T3 offline CI timeout

Status: PLANNED — owner directed this amendment
Branch: `phase-2/budget-accounting`
Parent: amendment 2 at `f17e4a8`; r14 reviewed code fix at `0d0e891`
Scope: close r14-1 only. No archive-contract, test-content, product-code, request, release, or SQL scope is added.

## Goal

Raise the GitHub Actions timeout for the existing `Offline rebuild-tooling controls` step from 3 to 5 minutes. Preserve its complete test command and all existing tests. The 5-minute bound is based on two recorded CI timeouts at 182.9 and 191.1 seconds, while the step had a 180-second limit; an earlier comparable run took 127.2 seconds.

## Owner direction

The owner directed Codex to amend the plan after r14 recommended a 5-minute step limit instead of changing or reducing the suite. This authorizes the narrow planned change below. It does not authorize a hosted workflow run, request release, or any database/cloud operation.

## Commit list

1. `ci(ci): allow five minutes for offline rebuild controls` — change only the `timeout-minutes` value on the `Offline rebuild-tooling controls` step in `.github/workflows/ci.yml` from `3` to `5`. Keep the command and complete suite unchanged.
2. `docs(agents): record P2-T3 CI timeout run` — append the change and raw validation results to `agents/runs/P2-T3.md`.
3. `docs: update P2-T3 progress` — record the 5-minute bound and remaining CI/release gates in `docs/PROGRESS.md`.

## Acceptance checks

- [ ] Inspect the workflow diff: only the targeted timeout changes from 3 to 5; command, test selection, and all test files are unchanged.
- [ ] `git diff --check` exits 0.
- [ ] Record that the complete rebuild suite passed at `0d0e891` (137 tests) as prior evidence; do not claim that result was run against a timeout-only workflow edit.
- [ ] A successful ordinary CI run on the timeout-change head is required before r14 can be reconsidered. The hosted budget-store workflow includes its database matrix. **Do not start that CI run under this plan unless the owner separately authorizes the workflow/database execution.** Record it as blocked if authorization is absent.

## Executor limits

The executor may edit only the targeted timeout value in `.github/workflows/ci.yml`, the corresponding run-report entry, and progress. Do not change the suite, test code, product code, scanner, evaluator, runtime pins, workflow job matrix, or any other timeout. Do not remove, skip, split out, or weaken tests to fit the old limit.

The live compiler-probe archive size, duration, and runner disk use for both platforms remain a separate pre-release gate. This plan does not authorize a probe, Docker, build, scan, database, cloud, request, release, or merge operation. `APPROVED_PLAN_COMMIT` remains unset.
