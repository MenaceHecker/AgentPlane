# Agent fleet: parallel waves

**Real runs are disabled.** `scripts/agent_fleet.py` has
`REAL_RUNS_ENABLED = False` and no execution backend. `plan`, `work`, `review`,
`run` and `synthesize` exit 1. No argument, manifest or environment variable
changes this. Only `approve` and `status` run from the command line.

The plan is [P2-T11](plans/P2-T11.md) and the isolation decision is
[ADR-013](../docs/adr/ADR-013-agent-fleet-isolation.md). Stage A (this state)
covers the controller. Stage B adds the container sandbox and model proxy and is
not implemented.

## Shape

| Stage | Role | Command | Result |
| --- | --- | --- | --- |
| Orchestrate | planner | `plan <wave> --goal "..."` | manifest and plans on `agents/<wave>-plan` |
| Approve | owner | `approve <wave>` | approval record and one branch per task |
| Execute | one worker per task | `work <wave>` | validated commits on the task branch |
| Review | one per task and lens | `review <wave>` | `agents/reviews/<id>-r<k>.md` |
| Synthesize | trial check, then synthesizer | `synthesize <wave>` | report on `agents/<wave>-synthesis` |
| Merge | owner | `gh pr create` | the script never pushes or merges into `main` |

`run <wave>` repeats work and review at most `--rounds` times. `--jobs` caps all
executions at once, counting each review lens and the trial check.

## What the controller enforces

Verified only against a fake backend. These rely on the Stage B sandbox to keep
agents away from the controller's state.

- **Approval** binds task, branch, base commit, the whole canonical manifest,
  plan, ownership, lenses and policy revision. Manifest and plans are read once
  from one plan-branch commit. Any drift, including to another task's entry, is
  `STALE_APPROVAL`.
- **Authority** comes from records in `../<repo>-fleet/<wave>/state/`, never from
  files or commit messages. A branch moved by anyone else is `MOVED`.
- **Lanes:** every worker commit is checked, renames count as delete plus add,
  and symlinks, submodules, ambiguous names, case collisions and protected paths
  are refused.
- **Roles:** planner, reviewers and synthesizer may not commit, move refs, change
  the index, flags, config, hooks or excludes, or leave other files.
- **Reviews** are one strict JSON object bound to the task, lens and commit. The
  approval and branch are rechecked before the review is published.
- **Synthesis** gets read-only snapshots of each approved task and its base.
- **Recovery:** ref updates are journaled, approval resumes, and unchanged
  synthesis is a no-op. One short state lock serializes reconciliation, record
  writes and ref updates, so `status` is safe during a run.
- **Cancellation:** a signal seen before a ref update publishes nothing. One
  arriving after that cutoff lets the update finish and is reported by the exit
  status.
- **Lifecycle bounds:** `--timeout` covers preflight, start and the run;
  terminate, export and dispose each have 30 seconds. A call that overruns or is
  cancelled imports nothing, and what cannot be proved collected is `UNKNOWN`.
  This is checked after each call returns. A backend call that never returns
  and ignores its limit would still hang the controller.

## Not provided until Stage B

Keeping task code away from host credentials, homes, the network, Docker, shared
git data and controller state; confining writes; killing every descendant; and
freezing exports. The controller only checks that a backend *reports* the
required policy, and refuses when it cannot.

## Attempt limits

The owner's first `plan` or `approve` seals one attempt limit for the wave:
3 by default, including the first attempt, or `--attempt-limit N`. It cannot be
changed afterwards, and a manifest or agent output cannot set it.

Each of these has its own counter: the planner, each task's worker, each task's
reviewer per lens, the trial check and the synthesizer. An attempt is reserved
before preflight and is never refunded. Success, failure, timeout, cancellation,
a rejected result and a crash all use it, as does being cancelled while waiting
for a `--jobs` slot. Code changes, new rounds and new invocations reset nothing.
`status`, skipped tasks and unchanged synthesis cost nothing. `--rounds` can
only stop a run sooner.

An exhausted task shows `RETRY_EXHAUSTED` and reaches no backend. To continue,
start a new wave with new branch names and link it:

```bash
python3 scripts/agent_fleet.py approve w2 --renews w1 --reason "why"
```

The old records stay. A wave that reuses a task ID without the link is refused,
both at `approve` and again before every execution, when another wave holding
that task has used up its worker or reviewer attempts, or its trial check or
synthesizer attempts. New task IDs are new work. This reads the sibling state
directories, so deleting them defeats it. A planner limit is carried the same way
only for an identical `--goal`.
Waves approved before the limit existed show `STALE_APPROVAL`.

## States and exit codes

| State | Meaning | Next step |
| --- | --- | --- |
| `NOT_APPROVED` | no approval record | `approve` |
| `PLANNED`, `CHANGES_REQUESTED` | ready for a worker | `work` |
| `READY_FOR_REVIEW` | run report committed | `review` |
| `APPROVED` | every lens approved this commit | owner merge |
| `INCOMPLETE`, `OUT_OF_SCOPE` | result unusable | owner inspects the note |
| `STALE_APPROVAL`, `MOVED` | inputs or branch changed | owner inspects |
| `UNKNOWN` | an execution was not proved over | owner inspects |
| `RETRY_EXHAUSTED` | the next action has no attempt left | owner links a new wave |

Exit 0 means every selected task succeeded. Exit 1 means a refusal, a failure, a
timeout or unresolved rounds. `run` exits 1 if any worker or reviewer failed in
any round, even when a later round approves every task. Signals give 128 plus the signal number. `status`
exits 0 while showing a failed state.

## Recovery

There is no command that clears `INCOMPLETE`, `OUT_OF_SCOPE`, `STALE_APPROVAL`,
`MOVED`, `RETRY_EXHAUSTED` or `UNKNOWN`. For `UNKNOWN`, first prove the execution is gone, then
remove its `execution-*.json` record. An interrupted controller can also leave a
`reserved` record, which is treated the same way. Until it is gone, other waves
cannot approve or run that task, run their wave roles over it, or renew the wave.
Executions are claimed under one lock across waves, so two waves never run the
same task at once. Renewal links are checked and written under the same lock, so
they cannot form a cycle. Wave names must match exactly, including letter case.

No lock is waited for longer than 30 seconds, and a signal ends the wait. A
second controller on a busy wave therefore fails instead of queueing behind the
first run. To redo a task, start a new wave with a new
branch name. A failed worker (nonzero exit) keeps its state and can be rerun
while it has attempts left.

## Test

`make fleet-test` (offline: temporary git repositories and a fake backend).
