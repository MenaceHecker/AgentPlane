# P2-T11 Stage A evidence

Tested source: `8353334854dc23353136475d35680901db07c598` for `environment.log`,
`fleet-test.log`, `recovery.log`, `diff-check-new.log` and `clone-fleet-test.log`.
All other logs are from `f82535f3447be72a17367fe1671c7c97f3569e4c`; the only
change between the two is `scripts/tests/test_fleet_recovery.py`.

| File | Content |
| --- | --- |
| fleet-test.log, clone-fleet-test.log | `make fleet-test`, in place and fresh clone |
| regressions/state/paths/review/roles/recovery/isolation/cli.log | each suite on its own |
| roles-first-failure.log | the roles suite failing when run alone, before the fix |
| diff-check.log, clone-diff-check.log | whole branch: exit 2, historical PR44 evidence only |
| diff-check-new.log | commits after the PR44 evidence: exit 0 |
| secrets*.log, clone-secrets*.log | gitleaks |
| mutations.py, mutations.log | negative controls |
