# P2-T11 commits 11a–11c: raw evidence

Offline only, on macOS arm64. No Docker, image, CLI or provider operation.

| File | What it is |
|---|---|
| environment.log | time, tested commit, host and tool versions |
| retry.log, isolation.log, export.log, validation.log | the four plan suites |
| fleet-test.log | `make fleet-test` |
| make-args-test.log | Make argument-handling self-test (the Makefile changed) |
| probe-refusal.log | the probe command against the committed files: refused, exit 2 |
| secrets.log, secrets-history.log, diff-check.log | repository checks |
| probe-controls.py, probe-controls.log | each probe protection removed from a copy: all detected |
| probe-controls-first-run.log | first run, with one survivor |
| trailer-stall-before-fix.txt, trailer-stall-after-fix.txt | the capture stall, before and after d4865f5 (result lines only) |
