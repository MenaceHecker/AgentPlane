# P2-T11 r11-fixes evidence

Source commit `d292a9a`. Offline only: fake Docker, temporary directories.

| File | Content |
| --- | --- |
| environment.log | Commit, status, Python and platform |
| before-fix.log | The four new tests against the code before `d292a9a` (exit 1) |
| validation.log | `test_fleet_validation.py`, verbose |
| fleet-test.log | `make fleet-test` |
| mutations.py, mutations.log | Six negative controls on disposable copies |
| diff-check.log | `git diff --check 8e6f70c..HEAD` at `d292a9a` |
