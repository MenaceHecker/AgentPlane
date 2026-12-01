# Claude Code prompt — P1-T6 measured drift correction

Mode: execute P1-T6 only, after the owner has approved the detailed plan and exact local kind authorization. Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T6.md`, `agents/plans/P1.md`, the requirements DOCX sections named in the plan, ADR-008 and ADR-009, and the referenced P1-T2/T3/T5 plans and evidence.

The P1-T6 plan is currently DRAFT. Do not begin implementation or run any live kind command unless the plan is marked PLANNED and the owner has explicitly authorized use of the exact local cluster `agentplane-p1` / context `kind-agentplane-p1`. The authorization must state whether an existing cluster may be reused. If the cluster already exists and reuse was not explicitly authorized, stop. `make kind-down` is excluded and requires separate owner authorization naming that exact cluster. A broad approval of P1-T5 through P1-T7 is not, by itself, authorization to create, reuse, or delete this cluster.

## Goal and fixed scope

Implement the plan's harness and measure controller correction for the listed Tenant and Agent owned-resource deletions and managed-field edits. Every successful repair trial must be measured from the accepted mutation request until an independent explicit-context API read confirms the desired managed fields, using a monotonic clock, and must finish strictly under 30 seconds. Run each in-scope scenario three times, preserve every trial, report all results and the maximum, and leave unrelated objects unchanged.

Follow the plan's exact resource matrix, commit list, and acceptance checks. Use a unique Tenant fixture and an Agent with `replicas: 0`; do not start a workload Pod or pull an image. Run the manager locally with an explicit private kubeconfig and supervise it through `scripts/lib/owned_process.py`. Every kubectl operation must use `--context kind-agentplane-p1`. Never rely on the user's current context, default kubeconfig discovery, or `$KUBECONFIG`.

## Safety and policy boundaries

- Do not change controller, API, CRD, webhook, RBAC, deployment, or dependency behavior in this task. If the matrix exposes a need for a production change, stop and report it for a revised plan.
- Do not adopt, patch, or delete an object whose ownership labels or required owner reference no longer prove ownership. Record that as a refusal boundary, not a successful repair measurement. Restore only the fixture mutation you made, and only after verifying exact identity.
- Do not try immutable-field changes as repair trials. Record API-rejected immutable changes as negative boundaries. Never delete and recreate an Agent Deployment to bypass its immutable selector policy.
- Do not claim NetworkPolicy enforcement, a running Pod, a completed rollout, garbage-collection behavior, drift timing beyond the measured cases, or production-cluster behavior.
- Do not delete the kind cluster, arbitrary namespaces, foreign objects, or unrelated resources. Cleanup may touch only the uniquely named fixture and sentinel created by this run. If safe cleanup cannot be established, preserve evidence and stop.
- CI must run only the offline stub-backed harness tests; never create kind or run the live target in CI.

## Work sequence

1. Confirm the branch is `phase-1/drift`, the worktree is clean apart from owner-managed files already present, and the plan is PLANNED. Do not stage or modify the untracked requirements DOCX or unrelated prompt-file deletions.
2. Restate the plan's commit list. Implement and commit one logical change at a time, staging explicit paths only. Do not silently alter scope or acceptance criteria.
3. Add the offline stub-backed harness tests first. Demonstrate that they cannot invoke Docker, kind, a real kubectl context, cloud, or provider commands. Run the exact offline checks in the plan.
4. Add the separately gated live target and run non-live checks. Before any live command, verify the recorded owner authorization, exact cluster-name precondition, topology, version, and current-context preservation conditions in the plan. If any check is ambiguous or inconsistent, stop before touching the cluster.
5. Run the approved live matrix serially. Record raw JSONL trial evidence, manager logs, explicit command lines, tool versions, preflight, snapshots, per-trial monotonic durations, and cleanup results. Do not omit failures or convert timeouts into passes.
6. Run the remaining acceptance checks, including envtest on both pinned versions, secret scans, clean-clone checks, and final-head CI as specified. CI cannot substitute for the owner-authorized live run.
7. Write `agents/runs/P1-T6.md` and raw evidence according to the run template. Report any deviation, failed case, blocked case, and unverified claim plainly. Set P1-T6 to READY_FOR_REVIEW only after every approved check has recorded evidence; never mark it APPROVED or MERGED.

Do not declare Phase 1 complete. Do not start P1-T7. If the plan is still DRAFT, approval is unclear, or the exact cluster authorization is absent, stop and report that no implementation or live command was run.
