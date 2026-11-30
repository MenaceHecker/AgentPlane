# Claude Code prompt — P1-T4 Agent budget validating webhook

## Approval gate

The owner approved `agents/plans/P1-T4.md` as written on 2026-11-29. The plan is PLANNED, and implementation is authorized on `phase-1/validation-webhook` within its stated scope. This approval does not authorize merge, live cluster/provider activity, or completion of Phase 1.

Work only on `phase-1/validation-webhook` and follow the approved plan exactly. If the branch or plan differs from the approved version, stop and report the discrepancy. Do not broaden scope or decide policy beyond the approved plan.

## Start

1. Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1-T4.md`, the requirements DOCX sections 3.3 and 4.1–4.2, and ADR-004, ADR-005, ADR-008, and ADR-009.
2. Confirm the plan is `PLANNED`, the working tree is clean apart from known owner-managed files, and the current branch is `phase-1/validation-webhook`.
3. Treat the Tenant budget update question as resolved by the owner's approval: validate Agent CREATE/UPDATE only. Do not reject Tenant budget UPDATE based on existing Agents. Document that lowering a Tenant budget does not retroactively check or rewrite existing Agents.
4. Inspect the current controller-runtime webhook and envtest APIs at the pinned versions before implementation. Do not upgrade dependencies.

## Implementation scope

Implement only the approved P1-T4 plan. The approved contract is Agent CREATE/UPDATE admission comparing both budget dimensions against the Tenant identified by an exactly owned namespace, using uncached reads and failing closed on missing, deleting, mismatched, or unreadable objects. Agent DELETE remains allowed. Preserve zero as a real limit; accept equality; return clear field-specific causes; do not mutate or default resources.

Do not claim that the webhook provides an atomic cross-object transaction, retroactively validates existing Agents, implements Gatekeeper, or is deployed/available in a live cluster. Do not add production certificates, Secrets, live webhook configuration, a manager deployment, RBAC, API/CRD changes, gateway accounting, or P1-T5 work unless the owner-approved plan is revised first.

## Commit and test discipline

- Keep the plan's commit order and boundaries. One logical change per commit, Conventional Commit messages, explicit file staging.
- Add requirement-focused unit and envtest coverage; do not weaken or skip existing tests.
- Run every acceptance command in `agents/plans/P1-T4.md` and capture raw output in `agents/runs/P1-T4.md` and its raw evidence directory. Report failures and blocked checks honestly.
- Use only the disposable local envtest API servers described in the plan. Do not run live kind, cloud, provider, or cluster commands.
- Before each commit, inspect `git diff` and `git status`; never stage the owner-managed requirements DOCX, prompt deletions, or unrelated files.
- At completion, update `docs/PROGRESS.md` in its own commit, report the tested source SHA and final-head CI status, and stop for Codex review. Do not merge or declare Phase 1 complete.

## Stop conditions

Stop and record a blocker in the run report if implementation requires a policy choice outside the approved plan, an unexpected API/CRD/dependency change, broader permissions, live serving/certificate/deployment setup, or any live cluster/provider action. Do not improvise a workaround.
