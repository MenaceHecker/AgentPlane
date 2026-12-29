# P2-T11 Stage B evidence

Only B0 is implemented. Commits 11-18 are blocked: see
[blocked-export.md](blocked-export.md).

Tested source: `076e949f36274d90a5e020d32010979db60d687b`.

| File | Content |
| --- | --- |
| environment.log | tool versions |
| fleet-test.log, clone-fleet-test.log | `make fleet-test`, in place and fresh clone |
| retry/regressions/state/paths/review/roles/recovery/isolation/cli.log | each suite |
| mutations.py, mutations.log | B0 negative controls |
| diff-check.log | whole branch: exit 2 |
| diff-check-b0.log, clone-diff-check-b0.log | `4deb4ef...076e949`: exit 0 |
| secrets*.log, clone-secrets*.log | gitleaks |
