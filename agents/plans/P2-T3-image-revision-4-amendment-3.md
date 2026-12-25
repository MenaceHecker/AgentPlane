# Plan amendment 3: P2-T3 offline CI timeout

Status: PLANNED — owner-directed follow-up
Branch: `phase-2/budget-accounting`
Parent: amendment 2 at `f17e4a8`; r14-reviewed code fix at `0d0e891`
Prior implementation: `8511373` (workflow), `b226efa` (timeout tests)
Scope: align the budget-store harness's remaining job-timeout pin with the already implemented 17-minute job bound. This follow-up permits exactly `scripts/test-budget-store.py:308–309`; it adds no runtime, image, request, release, or SQL scope.

## Goal and rationale

The approved option 1 raises the budget-store job timeout from 15 to 17 minutes and the `Offline rebuild-tooling controls` step from 3 to 5 minutes, while preserving the 4-minute harness and 6-minute database-step bounds. The workflow and five timeout assertions were changed in `8511373` and `b226efa`, but `validate_pins` still rejects any job bound other than 15. That causes the budget-store offline suite to fail and makes both CI `--check` and the database-matrix execution fail at pin validation.

## Exact authorized change

1. `scripts/test-budget-store.py` lines 308–309 only:
   - Change the `validate_pins` regex from `^    timeout-minutes: 15$` to `^    timeout-minutes: 17$`.
   - Change its corresponding diagnostic from `timeout-minutes: 15` to `timeout-minutes: 17`.
   - Do not change any other logic or string in this file.

No other consumer of the **budget-store job**'s 15-minute bound was found. `scripts/tests/test_budget_store.py:2185` asserts `timeout-minutes: 15` in `self.EVAL`, the separate `.github/workflows/budget-image-evaluation.yml` workflow; it is not the budget-store job pin and must remain unchanged. Historical report text and the original P2-T3 plan's earlier 15-minute description remain historical; amendment 3's 17-minute bound supersedes the latter for this CI job.

## Source-hash effect

`scripts/test-budget-store.py` is included in `rebuild.py`'s `REBUILD_SOURCE_FILES`. The rebuild lifecycle records its current SHA-256 in `source.json`, and the downloaded checker compares that recorded digest with the file in the checked-out source. Changing lines 308–309 therefore changes the recorded source-file hash on a future rebuild, as intended. There is no separate fixed expected digest for this file in `REBUILD_SOURCE_FILES`, `inputs.json`, or the plan that needs updating. The eventual request's `source_sha` must refer to the commit containing this change; no request has been released, so there is no existing request to revise. Do not change `REBUILD_SOURCE_FILES` or related source pins for this edit.

## Commit list

1. `fix(ci): align budget-store harness timeout pin` — change only the two lines above.
2. `docs(agents): record P2-T3 harness pin correction` — append raw local acceptance results and hosted-CI authorization status to `agents/runs/P2-T3.md`.
3. `docs: update P2-T3 harness pin status` — update `docs/PROGRESS.md`.

## Acceptance checks

- [ ] Inspect the diff: exactly the two `validate_pins` lines change in `scripts/test-budget-store.py`; no test assertion, workflow, product, or source-file list changes.
- [ ] Run the complete offline budget-store suite and complete offline rebuild suite; record raw results. The disposable-clone result of 122 budget-store and 137 rebuild tests is prior evidence, not a substitute for this branch's result.
- [ ] `scripts/test-budget-store.py --check` accepts the 17-minute job timeout when run with its pinned tool prerequisites; if a prerequisite is unavailable, report that separately rather than attributing it to this pin.
- [ ] `git diff --check` exits 0.
- [ ] Do not claim local/offline tests as a successful hosted CI run.

## Hosted CI authorization

Successful ordinary CI remains required before r14 can be reconsidered. The workflow includes the `Complete database matrix` step. After local implementation/checks, Claude must stop and report the exact candidate head. The owner must separately authorize pushing that exact head and triggering ordinary CI, explicitly acknowledging that the hosted run executes the budget-store database matrix. Without that separate current-session authorization, do not push or trigger CI; record it as blocked. Do not use an alternate workflow or claim a pass from an earlier head.

## Remaining gate and limits

The real compiler-probe archive size, duration, and runner disk use for both platforms remain a separate pre-release gate and require separate owner-authorized live measurements. This follow-up does not authorize a probe, Docker, build, scan, database, cloud, request, release, or merge operation. `APPROVED_PLAN_COMMIT` remains unset.
