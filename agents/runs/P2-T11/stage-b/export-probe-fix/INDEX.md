# P2-T11 Revision 5 offline fix evidence

Source commit `38d1163`. Offline only: fake Docker, temporary directories.

| File | Content |
| --- | --- |
| environment.log | Commit, status, Python, platform and input digests |
| before-fix.log | New tests against the code before `38d1163` (exit 1) |
| validation.log | `test_fleet_validation.py`, verbose |
| fleet-test.log | `make fleet-test` |
| diff-check.log | `git diff --check HEAD~1..HEAD` |
