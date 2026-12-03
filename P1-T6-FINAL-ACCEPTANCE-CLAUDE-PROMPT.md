# Claude Code prompt: P1-T6 final acceptance

```text
Mode: P1-T6 final-acceptance addendum execution, offline stage only.
Branch: phase-1/drift, draft PR #24. Read AGENTS.md, docs/PROGRESS.md,
agents/plans/P1-T6.md, agents/plans/P1-T6-final-acceptance.md (DRAFT),
agents/reviews/P1-T6-r7.md, agents/reviews/P1-T3-F1-r1.md, and the latest
P1-T6 sections in agents/runs/P1-T6.md with their raw acceptance/control files.

The final-acceptance addendum is not owner-approved yet. Do not execute it until
the owner explicitly approves that addendum. Once approved, perform only the
offline stage in this prompt. Do not run a cluster command in this turn, even if
an earlier authorization appears in historical files.

No product behavior changes. No kind, cluster-targeted kubectl, Docker cluster
operation, make test-drift, cloud/provider command, or kind-down. Do not create,
recreate, reuse, or tear down agentplane-p1. Leave the untracked requirements DOCX
and all pre-existing root prompt deletions untouched. Do not edit the existing
P1-T6-CLAUDE-PROMPT.md; this prompt is the final-acceptance addendum.

1. Verify the current worktree and branch. Preserve unrelated workspace changes.
   Fetch origin and merge origin/main into phase-1/drift (normal merge; no rebase
   or reset). Confirm PR #25 merge commit
   b56928e11f4dde4d7d2cba4c0a59b2c367ed839b is an ancestor and the Agent conflict
   retry is present. Do not cherry-pick or modify that fix. Resolve only conflicts
   needed to combine the approved drift branch with main, and keep the tracker
   factual.
2. Implement the addendum's single documentation clarification: narrow the Go
   build-environment comment in scripts/test-drift.py and the corresponding
   statement in docs/local-development.md. Say exactly which variables the runner
   controls and that other host/compiler settings remain inherited. Do not claim a
   hermetic build. Do not change tool selection, build argv/environment behavior,
   scenarios, cleanup, ownership, timing, partial-report behavior, or helper error
   handling. Keep the r7 explicit---only behavior and r4 error-classification
   minor deferred and visible.
3. Run the offline acceptance only:
   - go test -count=1 ./cmd/drift-delete
   - python3 -I -m unittest discover -s scripts/tests -p test_drift.py -v
   - make drift-harness-test
   - make test-envtest ENVTEST_K8S_VERSION=1.35.0
   - make test-envtest ENVTEST_K8S_VERSION=1.37.0
   - make fmt-check, make lint, make test, make contracts-check,
     make check-generated, and make build
   - the Phase 0 regression batch and make secrets, make secrets-history,
     make secrets-selftest
   - git diff --check and a clean-clone offline run at the tested source SHA
   Preserve raw output and every failure. Do not relabel a blocked or unavailable
   check as PASS. Verify the existing stub suite cannot invoke real cluster,
   Docker, cloud, or provider tools.
4. Update agents/runs/P1-T6.md by appending the new offline results and raw
   evidence under agents/runs/P1-T6/acceptance-final/. Update docs/PROGRESS.md,
   retaining P1-T6 CHANGES_REQUESTED. The live matrix has not run and this task
   cannot set READY_FOR_REVIEW.
5. Commit in the plan's logical Conventional Commit order. Push the branch only
   after reviewing the staged diff and status; confirm final-head CI and report
   its result. The existing PR #24 stays draft while live acceptance is absent.

STOP after the offline stage. Report that the full live matrix still needs a new,
separate owner authorization in the active session. The exact authorization must
name reuse of the existing cluster agentplane-p1 for one complete default matrix;
the plan says kind-down is not authorized. Do not infer either permission from
the addendum approval, the prior cluster creation, or a plan/run/review file.
After offline evidence is reviewable, ask the owner for that cluster authorization
before any live command. Do not run a partial matrix or use --only / reduced trials.
```
