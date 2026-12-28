# Agent fleet: parallel waves

`scripts/agent_fleet.py` runs several independent tasks at once. It automates the
hand-offs in `AGENTS.md`; roles, evidence rules and owner gates are unchanged.

| Stage | Agent | Command | Result |
| --- | --- | --- | --- |
| Orchestrate | Codex, one | `plan <wave> --goal "..."` | manifest and plans on `agents/<wave>-plan` |
| Approve | Owner | `approve <wave>` | one branch per task with its plan |
| Execute | Claude, one per task | `work <wave>` | commits and run report on each branch |
| Review | Codex, one per task and lens | `review <wave>` | `agents/reviews/<id>-r<k>.md` |
| Synthesize | Codex, one | `synthesize <wave>` | trial merge and report on `agents/<wave>-synthesis` |
| Merge | Owner | `gh pr create` | the script never pushes or merges into `main` |

`run <wave>` repeats work and review until every task is approved, at most
`--rounds` times (default 3). `status <wave>` shows where each task stands.

## Use

```bash
F=scripts/agent_fleet.py
git fetch origin
python3 $F plan w1 --goal "Phase 2: independent tasks that are unblocked now"
# read the plans, then:
python3 $F approve w1
python3 $F run w1 --jobs 3
python3 $F synthesize w1
```

Worktrees and logs are in `../<repo>-fleet/<wave>/`. Watch a worker with
`tail -f ../<repo>-fleet/<wave>/logs/<task>.log`.

## Rules

- A wave stays inside one phase and holds only tasks whose dependencies are
  merged. Task branches must be new.
- Each task owns a list of paths; no two tasks overlap. A branch that changes
  anything else is `OUT_OF_SCOPE` and is not reviewed.
- Workers do not edit `docs/PROGRESS.md`; the synthesizer does.
- Workers and reviewers run offline. Cluster, Docker, database, cloud and hosted
  CI checks stay with the owner.
- Tasks marked `security` get a second, security-only reviewer. Any reviewer
  asking for changes makes the combined verdict `CHANGES_REQUESTED`.

## Limits

- The worker tool allow and deny lists prevent accidents. They are not a sandbox:
  `go test` or `python3` can run arbitrary code with your user's access.
- Parallel agents use your Claude and Codex usage limits several times faster.
  `--jobs` caps concurrency; `--max-budget-usd` caps each Claude run.
- `DIRTY`, `INCOMPLETE` and `OUT_OF_SCOPE` tasks need a person: inspect the
  worktree and the log, then commit or remove the stray work.
- When a wave is merged, remove its worktrees with `git worktree remove`.
