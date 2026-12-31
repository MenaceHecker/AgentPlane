# P2-T11 review r7 fixes: raw evidence

Offline only, on macOS arm64, with a fake Docker and throwaway local processes.

| File | What it is |
|---|---|
| environment.log | time, tested commit, host and tool versions |
| setuid-before.log, drop-setuid.py | the old setuid test with the bit dropped: a simulation |
| host-mode-bits.log | this host keeps setuid, setgid and sticky |
| mode-control.log | special-mode rule removed from a copy: detected |
| capture-before.log | new capture tests against the old probe: no result in 240 s |
| capture-after.log | probe tests after the R7-2 fix (15, before R7-1's tests) |
| probe-controls.py, probe-controls.log | protections removed from copies, one at a time |
| export.log, validation.log, isolation.log, retry.log | the four plan suites |
| fleet-test.log, make-args-test.log | `make fleet-test`, `make make-args-test` |
| diff-check.log, secrets.log, secrets-history.log | repository checks |
