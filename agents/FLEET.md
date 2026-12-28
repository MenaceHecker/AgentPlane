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

- **Approval** binds task, branch, base commit, manifest entry, plan, ownership,
  lenses and policy revision. Any drift is `STALE_APPROVAL`.
- **Authority** comes from records in `../<repo>-fleet/<wave>/state/`, never from
  files or commit messages. A branch moved by anyone else is `MOVED`.
- **Lanes:** every worker commit is checked, renames count as delete plus add,
  and symlinks, submodules, ambiguous names, case collisions and protected paths
  are refused.
- **Roles:** planner, reviewers and synthesizer may not commit, move refs, change
  the index, flags, config, hooks or excludes, or leave other files.
- **Reviews** are one strict JSON object bound to the task, lens and commit.
- **Recovery:** ref updates are journaled, approval resumes, and unchanged
  synthesis is a no-op.

## Not provided until Stage B

Keeping task code away from host credentials, homes, the network, Docker, shared
git data and controller state; confining writes; killing every descendant; and
freezing exports. The controller only checks that a backend *reports* the
required policy, and refuses when it cannot.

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

Exit 0 means every selected task succeeded. Exit 1 means a refusal, a failure, a
timeout or unresolved rounds. Signals give 128 plus the signal number. `status`
exits 0 while showing a failed state.

## Recovery

There is no command that clears `INCOMPLETE`, `OUT_OF_SCOPE`, `STALE_APPROVAL`,
`MOVED` or `UNKNOWN`. For `UNKNOWN`, first prove the execution is gone, then
remove its `execution-*.json` record. To redo a task, start a new wave with a new
branch name. A failed worker (nonzero exit) keeps its state and can be rerun.

## Test

`make fleet-test` (offline: temporary git repositories and a fake backend).
