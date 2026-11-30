# Claude Code Prompt: Execute P1-T2 Tenant Controller

Read `AGENTS.md`, `docs/PROGRESS.md`, `agents/plans/P1.md`,
`agents/plans/P1-T2.md`, and the relevant requirements sections and ADRs before
doing anything.

**Approval gate:** `agents/plans/P1-T2.md` is a DRAFT until the owner approves
it. Do not edit product code, run implementation tests, or start commits unless
the owner has approved the plan and its seven proposed decisions. If the plan
still says DRAFT or approval is unclear, stop and report that implementation is
not authorized.

After approval:

1. Work on branch `phase-1/tenant-controller`; pull with `--ff-only`, verify
   `git config user.email`, and inspect the worktree. The pre-existing deleted
   `CLAUDE_CODE_PROMPT.md` and untracked requirements DOCX are owner-managed:
   do not restore, edit, stage, or commit them. If other unexpected changes are
   present, stop. Use a clean isolated worktree if needed.
2. Restate the plan's commit list and implement only its approved scope. Keep
   the listed commit boundaries, stage explicit paths, and run relevant checks
   before each commit. No Azure, cloud/provider command, live kind operation,
   Phase 1 completion claim, or work on P1-T3..T7.
3. Preserve the existing API and P1-T1 schema. Never adopt or overwrite a
   same-name foreign object. Follow the approved namespace naming, ownership,
   quota, LimitRange, NetworkPolicy, RBAC, status, and finalizer decisions
   exactly. Keep manager permissions namespace/resource scoped and never grant
   tenant access to Secrets. A NetworkPolicy object is not proof of network
   enforcement by kind.
4. Run every acceptance command in the plan on both pinned envtest versions.
   Use the retained checksum-verified Go 1.27.4 SDK with `GOTOOLCHAIN=local`;
   if it is unavailable, stop and report BLOCKED rather than use Go 1.27.3 or
   silently install/upgrade tools. Do not skip or loosen tests. Do not report
   the P1-T6 under-30-second drift target as measured here.
5. Commit the run report and raw evidence under `agents/runs/P1-T2/`, then
   update `docs/PROGRESS.md` to READY_FOR_REVIEW only if all planned checks pass.
   If any requirement or approved decision proves incomplete, stop and record
   it under Blocked for Codex plan revision.
6. Push and open a draft PR only after the owner has approved the plan and all
   acceptance checks have completed. Record final-head CI; do not merge. Report
   all commit hashes, results, failures, deviations, and remaining owner gates.
