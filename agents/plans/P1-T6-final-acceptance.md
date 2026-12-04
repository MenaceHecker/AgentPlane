# Plan P1-T6 final acceptance: complete the drift matrix after the Agent conflict fix
Status: DRAFT — this addendum requires owner approval before execution
Branch: phase-1/drift
Requirements: FR-CTL-1, FR-CTL-2, FR-CTL-3, FR-CTL-4, FR-CTL-6, NFR-4, NFR-7

## Goal

Resume P1-T6 on its existing branch, incorporate the merged Agent-controller conflict retry from PR #25, and finish the reviewed offline readiness checks. Then, only after separate explicit owner authorization to reuse the existing `agentplane-p1` cluster, run the full approved drift matrix once and retain every result. Keep P1-T6 CHANGES_REQUESTED until the matrix, final-head CI, and Codex review are complete.

## Out of scope

- Any controller, API, CRD, dependency, webhook, RBAC, manager, or deployment behavior change.
- Changes to the drift scenario set, strict `< 30.000 s` threshold, three-trial requirement, ownership proofs, cleanup guarantees, or negative boundaries.
- Partial or diagnostic live runs, retries after a failed matrix, kind cluster creation/recreation, or cluster teardown.
- P1-T7 work, Phase 1 completion, and any cloud/provider/image operation.

## Entry conditions and owner gates

1. The owner must approve this addendum before Claude starts. Existing approvals for P1-T6 and its earlier revisions do not approve this new addendum.
2. First merge `origin/main` into the existing `phase-1/drift` branch. This incorporates P1-T3-F1, merged through PR #25 at `b56928e11f4dde4d7d2cba4c0a59b2c367ed839b`. Do not cherry-pick the conflict fix or change its implementation. Resolve documentation conflicts truthfully and preserve both branches' valid tracker history.
3. Before any command that contacts the existing cluster, the owner must separately state in the active session: **“I authorize reuse of the existing kind cluster agentplane-p1 for one complete P1-T6 acceptance matrix. I do not authorize kind-down.”** This plan and prior approvals do not supply that authorization. If it is absent, execute only the offline stage and stop.
4. `kind-down` remains separately gated and is not part of this task. No cluster may be created or recreated. If the named cluster or context does not match the plan's exact target, stop.

## Review r7 disposition

- The approved r6 harness fixes remain unchanged.
- Close r7 finding 1 by narrowing the Go-build comment and local-development documentation to state exactly which environment variables the runner controls and which host/compiler settings remain inherited. Do not claim the build environment is hermetic. This is a documentation clarification; do not add new environment filtering or change the executable selection/build behavior in this addendum.
- Keep r7 finding 2's conservative partial-run behavior: any explicit `--only` filter remains marked partial, even if it lists every scenario. Do not change report semantics.
- Keep the r4 helper error-classification minor deferred and visible in the run report. Do not change helper behavior.

## Commit list

1. `docs(drift): clarify host Go build inputs` — files: `scripts/test-drift.py`, `docs/local-development.md`. Narrow the overbroad comment and document the remaining host build-environment inputs; no executable or environment behavior changes.
2. `docs(agents): record P1-T6 offline acceptance` — files: `agents/runs/P1-T6.md` and new raw evidence under `agents/runs/P1-T6/acceptance-final/`. Record exact source SHA, raw command outputs, failures, clean-clone state, and the merged P1-T3-F1 dependency. Do not run or imply live acceptance in this commit.
3. `test(drift): record P1-T6 live acceptance` — files: `agents/runs/P1-T6.md` and raw evidence under `agents/runs/P1-T6/live-final/`. This commit is permitted only after the separate exact-cluster authorization; append the one-pass matrix evidence without altering earlier logs.
4. `docs: update P1-T6 progress` — files: `docs/PROGRESS.md` only. Keep CHANGES_REQUESTED unless all offline and authorized live acceptance checks are recorded and ready for review. Never mark APPROVED/MERGED or Phase 1 complete from the executor run.

## Acceptance checks

### Offline stage (may run after plan approval)

- [ ] Merge `origin/main` into `phase-1/drift`; verify PR #25's merge commit is an ancestor and the product changes from PR #25 are present without cherry-picking.
- [ ] `go test -count=1 ./cmd/drift-delete` -> exit 0.
- [ ] `python3 -I -m unittest discover -s scripts/tests -p test_drift.py -v` and `make drift-harness-test` -> all tests pass using stubs only; forbidden real-cluster, Docker, cloud, and provider tools remain unused.
- [ ] `make test-envtest ENVTEST_K8S_VERSION=1.35.0` and `make test-envtest ENVTEST_K8S_VERSION=1.37.0` -> exit 0, zero skips.
- [ ] `make fmt-check`, `make lint`, `make test`, `make contracts-check`, `make check-generated`, and `make build` -> exit 0.
- [ ] Run the Phase 0 regression batch and `make secrets`, `make secrets-history`, `make secrets-selftest`; retain each result and tool version.
- [ ] Repeat the offline acceptance from a clean clone at the tested source SHA; record empty status after checks and any inherited raw-log whitespace without editing raw output.
- [ ] `git diff --check` -> no new source or prose whitespace errors.
- [ ] Push the branch and confirm final-head PR CI, including drift harness, envtest versions, coverage, lint, unit, generated, image and gitleaks jobs, passes. No live test may run in CI.

### Live stage (blocked until the separate owner authorization above)

- [ ] Before the first cluster-touching command, verify the existing cluster list and exact `kind-agentplane-p1` context using only the harness's documented preflight; record the effective user context before and after. Do not run `make kind-up` or `kind-down`.
- [ ] Run exactly `make test-drift KIND_CLUSTER_NAME=agentplane-p1` with defaults: all repair scenarios, three trials per scenario, and the harness's default negative-boundary checks. Pass no additional flags, use no `--only` or reduced trial count, and do not retry. The harness must keep using its private kubeconfig and explicit context for all cluster-touching calls.
- [ ] Require every repair trial to be strictly below 30.000 seconds, every target to match the controller's desired managed fields, the namespace replacement proof to satisfy the approved distinct-UID rule, unrelated-object snapshots to remain unchanged, and all negative boundaries to refuse without unsafe repair.
- [ ] Retain the complete raw JSONL trials, manager logs and preflight/cleanup evidence. If any trial fails, stop; do not rerun a subset or present a later retry as completion. Keep evidence and preserve the cluster.
- [ ] Confirm the owned manager is REAPED before its private workdir is removed. Leave the cluster and installed CRDs in place. No teardown is authorized.

## Security-sensitive

Yes. The runner targets and uses a kubeconfig with broad permissions in the disposable cluster. The reviewer must verify the explicit cluster/context boundary, no ambient kubeconfig use, build-input disclosure, ownership and recorded-UID cleanup checks, child collection, no replacement-object deletion, strict timing, unrelated-object snapshots, and that a failed run remains failed. The review must distinguish offline stub evidence from live kind evidence.

## Risks and open questions

- The existing `agentplane-p1` cluster already exists. Reuse requires the exact new owner authorization above; plan approval alone is insufficient.
- The earlier live matrix stopped on a Deployment conflict and did not complete in one pass. Those historical attempts remain failed/incomplete; only one complete new pass can satisfy this gate.
- The r7 build-environment clarification documents inherited host/compiler inputs rather than making the build hermetic. If the owner or reviewer requires those inputs to be pinned/cleared instead, stop and revise the plan before changing behavior.
- The r7 explicit-`--only` partial marker and r4 helper error-classification minor remain deferred and must be reported honestly.
- This addendum is a proposal, not owner approval, cluster authorization, merge approval, P1-T7 approval, or Phase 1 completion.
