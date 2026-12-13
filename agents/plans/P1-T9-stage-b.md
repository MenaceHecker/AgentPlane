# Plan P1-T9 Stage B: one bounded live exit-acceptance attempt
Status: DRAFT — execution requires fresh explicit owner authorization
Branch: phase-1/exit-acceptance
Requirements: FR-CTL-1, FR-CTL-2, FR-CTL-4, FR-CTL-6, NFR-4, NFR-7, NFR-8, NFR-9; requirements sections 3.3 and 9
Parent plan: agents/plans/P1-T9.md (Stage B/C boundaries remain in force)

## Goal

Run the existing reviewed opt-in harness once to obtain real Agent workload, enumerated connectivity, Service correction and deletion evidence. Preserve an unsuccessful attempt without rerunning or deleting its cluster. Codex subsequently reviews the evidence; only the owner can accept the Phase 1 exit gate.

## Verified baseline and prerequisites

- Stage A review r3 approves source `00cdbc5abddae18a7b01ededbd0c64b91516f6b7`, with the rollout-classification minor explicitly deferred.
- GitHub confirms PR #32 merged at `caa243a1ce5c18e5abcba824bdc867cb9fd7d46a` on 2026-12-13 UTC. The runtime/source boundary diff from the reviewed source to that merge is empty. Merge did not authorize Stage B.
- CI run 49044044009 at head `23ace24fa4f9b1ae66ad82249a1959909d15625b` shows nine jobs passed and gitleaks canceled after three timed-out attempts; GitGuardian passed. No later successful run for that head was found during planning. Do not call this fully green CI or infer a scanner waiver from the merge.
- Requirements DOCX was rechecked in place; SHA-256 `4ed821b8d058982370ec535e4e5e4097871b6ba8bd0519c0592b81e388d8e391`. No requirements conflict found.
- Before any live command, retain fresh successful `make secrets`, `make secrets-history`, `make secrets-selftest` output using the existing checks unchanged. These local checks do not retrospectively change the canceled CI result. If any fails/times out, STOP before live work and return the blocker; no scanner exclusions, timeout edits or bypasses under this plan.

## Out of scope

Product, harness, tests, dependencies, plan, cleanup helper or CI changes; fixing deferred minors; additional attempts; deleting an existing/failed cluster; other clusters; cloud/provider/model calls; image pushes; broad Docker cleanup; forced finalizers; merge or Phase 1 sign-off; Phase 2.

## Execution sequence

1. Read AGENTS.md, CLAUDE.md, tracker, parent plan, this addendum, r3 review, run report and ADR-008/009/010. Use the dedicated clean worktree, not the owner's unrelated root changes. Verify task branch and verified Git identity. Synchronize without overwriting local changes.
2. Record exact `git rev-parse HEAD`, `git status --short`, source hashes and tool versions to offline evidence. Require the Stage A merge as an ancestor. Require an empty runtime diff from the reviewed source, covering `scripts cmd internal api config deploy Makefile go.mod go.sum`; any changed execution input requires review before live use. Planning/report-only commits may follow the reviewed source. No tool downloads/upgrades or Docker startup/configuration changes are authorized.
3. Run the offline checks listed below and retain exact commands/exits. Commit their raw evidence and report before live invocation, so the tested live HEAD is concrete and the tree is clean. A necessary evidence/report commit does not authorize code changes. Re-record the resulting exact HEAD as the live tested SHA.
4. Only with the owner's fresh authorization in the Claude execution session, invoke this command **once**, in the foreground, preserving its real exit status:

```sh
env -u KUBECONFIG python3 -B -I scripts/test-network-policy.py --cluster agentplane-p1-netpol --phase1-exit
```

The authorization covers that runner's local Docker build/load, kind create/use, pinned Cilium Helm installation, explicit-private-context API/exec operations, one policy sensitivity deletion/restoration and guarded Service edit, verified fixture cleanup and post-success exact-name teardown. It does not authorize arbitrary manual commands using those tools. Let the runner enforce exact-name absence; do not perform separate cluster inventory, diagnostics or deletion. An existing cluster causes a stop, not reuse or removal.

5. Success requires final exit 0 and final report PASS, not merely an intermediate pre-teardown PASS. Inspect committed evidence offline against the inventory below. Do not issue follow-up live diagnostics to fill missing evidence. If anything fails or contradicts the report, preserve it and mark the attempt failed/incomplete.
6. On failure/interruption: no rerun, no manual cleanup, no generic kind-down. The runner retains an incomplete/failed cluster and its private workdir. When restoration is unproved, every fixture-delete path is suppressed; the manager is still collected where possible. On ordinary failures after safe restoration, the reviewed runner may perform UID-checked fixture cleanup, while retaining the cluster and failed result. Record actual retained resources/paths from evidence without exposing kubeconfig contents. New diagnostics, failed-cluster deletion or another attempt require a new scoped owner decision. If a failure occurs after cluster deletion, report that fact rather than claiming a retained cluster exists.
7. Append the live attempt, exact tested SHA, authorization wording, commands/exits, outcomes, failures and limitations to the existing run report. Preserve all earlier evidence. Commit report/raw evidence, update tracker to READY_FOR_REVIEW if complete or IN_PROGRESS (blocked) otherwise, and push for Codex review. Never self-approve, merge or declare the phase complete.

## Commit list

1. `docs(agents): record P1-T9 Stage B preflight` — agents/runs/P1-T9.md and agents/runs/P1-T9/stage-b-preflight/<unique-id>/; actual offline checks and source/authorization boundary only.
2. `docs(agents): record P1-T9 Stage B attempt` — append run report and existing runner-created agents/runs/P1-T9/live-<UTC>-<runid>/; preserve all raw files, including failed attempts.
3. `docs: update P1-T9 live acceptance progress` — docs/PROGRESS.md; live evidence awaiting review or actual blocker. No task MERGED/completed or phase-complete declaration.

## Acceptance checks (Claude executes only after owner handoff)

Offline, with exact output retained:

- `git merge-base --is-ancestor caa243a1ce5c18e5abcba824bdc867cb9fd7d46a HEAD` -> exit 0.
- `git diff 00cdbc5abddae18a7b01ededbd0c64b91516f6b7 HEAD -- scripts cmd internal api config deploy Makefile go.mod go.sum` -> empty.
- `python3 -B -I -m unittest discover -s scripts/tests -p test_network_policy.py -v` -> 148 tests pass, zero skips; stop on a changed inventory.
- `make secrets`, `make secrets-history`, `make secrets-selftest` -> each exit 0 with unchanged scanner coverage. Retain the canceled CI attempts as historical failures/timeouts, separately from these fresh checks.
- `git diff --check` -> exit 0; no hidden edits to historical logs.

The single authorized live invocation above must yield:

- Exact dedicated cluster absent before create; local Docker endpoint; private kubeconfig and explicit `kind-agentplane-p1-netpol` context; unchanged user-context hash. Pinned node/Cilium refs, runtime imageIDs separately recorded, kernel and Pod CIDR checks pass.
- Controller-created Agent -> Deployment -> ReplicaSet -> current Running/Ready Pod with exact owner names/API versions/UIDs, current generations, Service/ServiceAccount identity, tenant-worker placement, ADR-009 hardening and runtime imageID. Same-run Linux scratch image actually executes; health and positive controls pass at all required rounds.
- One four-path policy-absent sensitivity control proves reachability, followed by new-UID exact policy restoration and final Namespace/Agent re-proof. Four restored-baseline denies, then nine matrix rows (seven deny/two allow): **13 trials**, one attempt each. Sensitivity results are separate from trials. Timeouts, dead listeners, failed controls or exec errors never count as denial.
- A single UID/resourceVersion/original-port-tested Service patch 8080 -> 18081; same Service repaired to managed fields in strictly `< 30.000 s`, followed by identity/readiness re-proof. Persist both successful and failed drift evidence.
- Recorded Tenant/manual/control fixture cleanup uses UID preconditions. Agent/Deployment/ReplicaSet/Pod/Service/ServiceAccount disappear through Tenant finalizer, namespace deletion and garbage collection, not direct descendant deletes. Namespace and recorded descendant absence verified; cleanup latency is an observation, not a target.
- Owned manager collected as REAPED with successful exit; all evidence persisted before teardown; exact cluster deletion only after success gates, followed by verified absence. Final report and command exit agree. No kubeconfigs/secrets committed.

Review evidence includes report.json, commands.jsonl and command outputs, agent-inventory.json, sensitivity.json, policy-restored.json, listener-health.jsonl, positive-controls.jsonl, trials.jsonl, drift.json, agent-cleanup.json, cleanup.json, cluster-checks.jsonl and manager logs, plus tool/preflight/CNI/node/image records. Inspect the actual generated inventory; do not fabricate missing files or reconstruct lost output.

After evidence commits run `git diff --check`, `make secrets`, `make secrets-history`, `make secrets-selftest` again so new raw evidence is scanned before push. This is new-data verification, not a request to repeat the full offline acceptance suite.

## Security-sensitive

Yes: exact target/context, private credentials, local image builds, generated workload lineage, policy absence, Service mutation, UID-aware cleanup and teardown. Preserve all reviewed guards. Never force finalizers, broaden delete kinds or issue cloud/provider commands. If the runner refuses, stop instead of relaxing its check.

## Risks and review handoff

- The r3 rollout minor is deferred; host-derived GOARCH, Docker VM architecture equality refusal, mutable local image tag, inherited p1t8 naming, non-hermetic compiler environment and GET-to-exec race remain limitations.
- This is enumerated TCP/TCP-DNS behavior on local kind/Cilium v1.20.5 using a synthetic listener. No inference/model/gateway, AKS/production, ICMP, universal isolation, admission, leader-kill or complete hardening proof.
- This run may never exercise the retention branch. Do not claim a successful run proves failure-retention behavior live.
- Codex reviews the actual attempt next (r4 unless another review intervenes), then compiles the requirement-to-evidence map for the owner. Reuse historical reviewed P1-T1–T8 evidence honestly; FR-CTL-3/5/7 are not re-proven by this one run. Only the owner's explicit exit-gate decision at an identified main SHA permits Phase 2 planning.

## Authorization boundary

Preparing or committing this plan authorizes no live command. The owner must explicitly authorize one new `agentplane-p1-netpol` lifecycle and post-success-evidence teardown in the Claude execution session. A handoff containing that authorization is concrete approval for this plan's bounded attempt only; failure cleanup/retry beyond the reviewed runner remains excluded.
