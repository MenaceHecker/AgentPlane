# P2-T11 Stage A: evidence for the r1 fixes

Tested source for the acceptance logs: `4f5429e1b52dbb7c7268948969a7e4d20c8aff3d`.

| File | Content |
| --- | --- |
| reproduce.py, reproduce-before.log | R1-R4, R6-R8 probes at `335460f`: 12 of 13 reproduced |
| r5-mutant-before.log | review binding bypassed at `335460f`: all 66 tests still passed |
| reproduce-after.log | same probes at `dc616a9`: 0 of 13 |
| mutations.py, mutations-first.log | first control run at `dc616a9`: 34 controls, 3 survivors |
| mutations.log | rerun at `53437d6`: 34 controls, 1 survivor |
| environment.log | tool versions |
| fleet-test.log, clone-fleet-test.log | `make fleet-test`, in place and fresh clone |
| regressions/state/paths/review/roles/recovery/isolation/cli.log | each suite on its own |
| diff-check.log | whole branch: exit 2 |
| diff-check-r1.log, clone-diff-check-r1.log | `335460f...4f5429e`: exit 0 |
| secrets*.log, clone-secrets*.log | gitleaks |
