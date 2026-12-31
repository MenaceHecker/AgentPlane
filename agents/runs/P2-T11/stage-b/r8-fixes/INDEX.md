# P2-T11 review r8 fix: raw evidence

Offline only, on macOS arm64, with a fake Docker and throwaway journals.

| File | What it is |
|---|---|
| environment.log | time, tested commit, host and tool versions |
| reproduce.py, reproduce.log | the review's two-line journal, before and after |
| before-fix.log | the new recovery tests against 212d812: all 7 fail |
| late-kill.py, late-kill-before.log | late kills on 212d812: recovery refuses, resources left |
| sweep.py, sweep.log | 804 trials: kills, signals and daemon failures, then recovery |
| controls.py, controls.log | each new check removed from a copy: all detected |
| recovery.log | the probe and recovery tests |
| fleet-test.log, make-args-test.log | `make fleet-test`, `make make-args-test` |
| diff-check.log, secrets.log, secrets-history.log | repository checks |

The sweep and controls ran on the working tree that was then committed as b9e6913.
