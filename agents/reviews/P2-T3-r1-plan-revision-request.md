# P2-T3 r1: requested plan revision

Status: REQUESTED — owner decision required; existing Revision 2 remains the execution authority.
Reviewed head: `6b97c4fdb66e9dc5aeabfb24011dad2a1605f114`.

Choose the **owner gate-disposition path**. Keep the current image failure and BLOCKED status. This review has not scanned or selected a passing replacement digest, and it authorizes no exception, extra lifecycle or runtime operation.

## Concrete decision and revision sequence

1. Preserve complete nonsensitive scan logs and machine-readable results for failed as well as passing runs. Revise the budget-store job's current tail-only retention; retain scanner version, database metadata, exact index/native child/image identity and source identity. Do not expose private fixture files or credentials. Record the fourth run's missing complete findings honestly; a new scan is new evidence, not a reconstruction.
2. Ask the owner to authorize a bounded **scan-only evaluation**, stopped before fixture creation, of the current pin and an explicitly enumerated set of official PostgreSQL candidates. Specify exact immutable index/native amd64/arm64 digests and platforms in that proposed revision before execution. Preserve the existing scanner version and fixable HIGH/CRITICAL policy. This evaluation must not consume or silently expand the two local database lifecycles.
3. Prefer a candidate that actually passes that unchanged policy. Record complete findings and verified provenance for every platform that will be used; one passing amd64 scan does not establish arm64 acceptance. Then Codex revises the plan, pin provenance and ADR as needed; the owner approves the concrete replacement before Claude changes the runtime pin/validator. No candidate is claimed passing in this request.
4. If the owner instead wants the existing failing image, require a separate explicit decision after complete findings are available: named affected digest/platforms, specific findings and fix availability, disposable-fixture exposure and compensating controls, expiry/revisit condition, exact permitted execution scope and honest NFR-9 disposition. Any approved implementation must be narrowly scoped and separately reviewed; preserve unrelated security gates. Do not relabel the original gate as passed or introduce a general allowlist. A general “continue” is not a specific vulnerability exception. Declining an exception leaves the task blocked.

## Other changes required in the revision

- Explicitly approve or replace the required x/text v0.41.0 transitive selections: x/tools v0.48.0 and x/mod v0.38.0. Include a reproducible module graph delta and checks; no toolchain, Kubernetes or unrelated upgrade is implied. Their necessity is confirmed by the selected x/text module's go.mod.
- Resolve review findings 2–5 within the library/store and harness scope. The approved rule prevents alternate Agent/model admission after unrepresentable debt. Clarify the safe durable unresolved/slot disposition for overflow reported after an earlier terminal slot release; never overwrite another execution's slot or silently reopen admission. Require complete helper collection before removal, including abnormal supervisor termination, and private-file retention for ambiguous fixture creation.
- Keep the remaining acceptance matrix, coverage threshold, mutation controls, both local lifecycles and clean-clone evidence mandatory. No additional local lifecycle is granted by this request; preserve zero used unless subsequent recorded execution consumes one. Every failed attempt remains disclosed.
- Correct the run-report SQL heading and append exact-head CI evidence. Keep HTTP admission/429 integration, real backend bounds, audit delivery and later phase tasks out of this revision.

## Resume condition

Owner-approved revised plan and gate disposition, corrected code/harness in separate passing commits, then complete recorded acceptance at a pinned source head. Codex r2 reviews the code and raw evidence before an APPROVE is possible. The current review remains CHANGES_REQUESTED and P2-T3 remains BLOCKED.
