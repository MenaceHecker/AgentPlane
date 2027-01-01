# P2-T11 r10-fixes evidence

Source commit `fc01c51`. Offline only: fake Docker, temporary directories.

| File | Content |
| --- | --- |
| environment.log | Commit, status, Python and platform |
| before-fix.log | The three new tests against the code before `fc01c51` (exit 1) |
| validation.log | `test_fleet_validation.py`, verbose |
| fleet-test.log | `make fleet-test` |
| make-args-test.log | `make make-args-test` |
| mutations.py, mutations.log | Four negative controls on disposable copies |
| policy-path.py, policy-path.log | Policy digest recorded when `--policy` is used |
| diff-check.log | `git diff --check 72d2337..HEAD` at `fc01c51` |
