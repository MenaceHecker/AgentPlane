# Claude Code prompt — P1-T5 multi-controller integration and coverage

## Plan approval gate

Read `AGENTS.md`, `docs/PROGRESS.md`, and `agents/plans/P1-T5.md` first. The plan is currently **DRAFT**. The owner approved the P1-T5–T7 task areas, but has not yet approved this detailed P1-T5 plan. Do not edit implementation or test code, run acceptance checks, or create executor commits until the owner approves this exact plan and the tracker says `PLANNED`. If it is still DRAFT, stop after confirming branch/status and report that plan approval is required.

After the plan is PLANNED, work only on `phase-1/controller-integration`, follow its commit list and acceptance checks exactly, and stop if the branch or approved plan differs.

## Start after plan approval

1. Read the requirements DOCX sections 3.3–3.4 and FR-CTL-1/2/3/5/6/NFR-7, P1 roadmap, P1-T2/T3/T4 plans and run reports, ADR-008/009, and current controller/manager/webhook code.
2. Confirm the branch is `phase-1/controller-integration`, the plan is PLANNED, and the worktree has no changes beyond known owner-managed files. Do not stage or edit the requirements DOCX or existing prompt deletions.
3. Restate the approved commit list and acceptance commands before coding.

## Authorized scope

Add the combined Tenant-controller, Agent-controller, and P1-T4-webhook envtest lifecycle/recovery coverage and the per-controller statement coverage gate described in the approved plan. Cover the API-server flow rather than copying every existing unit assertion. Measure Tenant and Agent source groups separately from their explicit file lists; each must reach at least 70%. Add the `make test-controller-coverage` CI check and retain its raw coverage profile in the run evidence.

Envtest does not run Kubernetes' namespace controller, Deployment/ReplicaSet controller, garbage collector, scheduler, or kubelet. Any explicit namespace finalize action is a named test stand-in. Do not claim real namespace cascade, Agent-child garbage collection, a Pod running, a completed rollout, drift timing, leader election, or restart takeover.

Do not change API/CRDs, production controller behavior, controller policy, webhook behavior, RBAC, deployment, or dependencies. If a test exposes a product behavior defect, stop and record it in the run report; do not expand scope without Codex revising the plan and the owner approving that revision.

## Commit and test discipline

- Use one logical Conventional Commit per approved plan item. Stage explicit paths only; inspect `git status` and staged diffs before each commit.
- Do not delete, skip, weaken, or make conditional any existing test. New assertions must fail for the wrong lifecycle handoff, not merely prove the helper implementation.
- Run every acceptance command in `agents/plans/P1-T5.md` and preserve raw outputs under `agents/runs/P1-T5/acceptance/`. Report failures, skips, and blocked prerequisites accurately.
- Use only disposable loopback envtest through `make test-envtest`. Do not run live kind, cluster, cloud, provider, or image operations.
- At completion, record TESTED_SHA, the raw coverage profile, per-controller covered/total statement counts and percentages, test results, limitations, and final-head CI status in `agents/runs/P1-T5.md`. Update `docs/PROGRESS.md` in its own commit and stop for Codex review. Do not merge or declare Phase 1 complete.

## Stop conditions

Stop and record a blocker if the work needs production behavior changes, an API/CRD/dependency change, live-cluster behavior, unapproved mutation of test scope, or implementation of P1-T6/P1-T7. Do not improvise a workaround.
