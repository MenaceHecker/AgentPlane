# P2-T11 pre-image policy commit evidence

Source commit `b14632e`. Offline only: fake Docker, temporary directories.

| File | Content |
| --- | --- |
| environment.log | Commit, status, Python and platform |
| policy-digest.log | Policy digest before and after, versions digest, changed line counts |
| export.log | `test_fleet_export.py`, verbose |
| validation.log | `test_fleet_validation.py`, verbose |
| fleet-test.log | `make fleet-test` |
| diff-check.log | `git diff --check HEAD~1..HEAD` |
