# ADR-013: Shared PostgreSQL budget ledger before HTTP admission

Status: Accepted for recommendations in section 1; implementation details in section 2 Proposed
Requirements: FR-GW-4/7, NFR-3/7/8/9; preserves FR-GW-10 and FR-AUD-4/5
Plan: [P2-T3](../../agents/plans/P2-T3.md)

## Context

ADR-004 requires atomic shared accounting, but did not select a counter store. ADR-002 selected PostgreSQL for audit only. P2-T2 authenticates and maps identity, then refuses work because the remaining admission gates do not exist. Adding volatile per-replica budgets or enabling forwarding here would undermine those boundaries.

## Options considered

| Option | Consequence |
| --- | --- |
| Shared PostgreSQL ledger | Durable multi-replica state and transactional accounting; requires schema, restricted mutable role and real-store tests |
| Single gateway plus durable journal | No horizontal scaling; journal recovery becomes a separate storage implementation |
| Additional shared cache/service | Additional operational dependency without an existing project decision |
| Library/store first | Tests storage correctness without pretending application admission/audit/forwarding already work |
| Immediate HTTP budget integration | Also requires approved parsing, configuration, error precedence and audit-failure cleanup |

## 1. Accepted recommendations

The owner stated **“I approve all the recommended tasks”** on 2026-12-21, following the P2-T3 decision list. This accepts the previously stated recommendations:

1. PostgreSQL is the shared durable budget counter store. Use a dedicated budget role, separate from the audit writer. Do not grant audit UPDATE/DELETE to make budget mutation work.
2. Implement the budget library/store first. Production HTTP remains at P2-T2's refusal boundary: no body parsing or backend forwarding, readiness false, valid identity still receives audit_unavailable. HTTP 429 wiring and completion of FR-GW-4 remain later integration work.
3. Use the conservative `context_window` reservation mode initially (reserve H), and globally permit at most one possibly executing request per Agent, across gateway replicas and daily windows.

The approval does not supply numerical model bounds, choose a driver/server digest, accept a UID recreation policy, or establish any runtime/backend guarantee. Those were unresolved questions rather than prior recommendations. The remaining detailed proposals below must not be presented as already owner-approved.

## 2. Proposed implementation details

### 2.1 Identity and ledger keys

Use current Tenant and Agent UIDs as authoritative scope identifiers, retaining names only for diagnostics. Keys are `(tenant_uid, UTC_date)` and `(tenant_uid, agent_uid, UTC_date)`. A separate `(tenant_uid, agent_uid)` execution row holds the single in-flight slot across midnight. Every reservation references its immutable original scope and window.

**Proposed recreation policy:** a recreated Agent receives a new per-Agent scope; prior charges remain in the existing Tenant's aggregate. A recreated Tenant receives a new scope. Kubernetes delete/create authority can therefore reset that object's allowance; preventing deliberate recreation resets requires a separate stable billing identity/admission policy and is not claimed here. Do not discard prior rows or charges when identities disappear. This is an owner decision, not a consequence silently imposed by a UID key.

The library accepts only a trusted, validated internal principal/limit snapshot; no HTTP fields, Kubernetes discovery or credential handling are added. Reject empty UIDs, invalid limits and inconsistent snapshots. Cap reads are not a transaction with Kubernetes, so no atomic configuration-revocation claim follows.

### 2.2 Transactions, clock and arithmetic

Use PostgreSQL READ COMMITTED with every mutable operation taking the same locks in this order: Tenant scope guard, Agent execution guard, relevant Tenant/Agent window rows, reservation and pending-event rows. Initialize guard rows safely under unique constraints; retain serialization on the Tenant guard during first-window/first-Agent creation. Never take the reservation lock before the Tenant guard. Recovery candidates may be discovered separately but must be rechecked under those locks before mutation. Parameterize data; use a fixed schema and fixed SQL identifiers.

Read the authoritative database clock **after acquiring scope locks**, once for each decision. Derive the UTC date/reset time from that instant. Do not use transaction-start time after a long lock wait. Settlement changes only the stored admission window. Test clocks are package-private seams; no configurable production clock override or SQL function that the runtime role can replace.

Caps must be nonnegative signed int64 values; zero denies even a degenerate zero reservation. H and reservations are positive. Use checked arithmetic for all charges/counters/epochs/sequences. Reject admission if either `used + reserved + H > cap`, checking without overflow. Underflow/invalid persistent state is unavailable, never a refund or implicit repair. Oversized authoritative totals must leave the affected model disabled and the operation visibly unresolved rather than wrap or silently cap the charge.

Failure precedence: invalid input/storage error, then Tenant cap, Agent cap, then occupied execution slot. Cap decreases apply to subsequent admissions, never refund/cancel prior reservations. Different callers' stale cap snapshots cannot be made atomic with Kubernetes in this task; document this boundary.

### 2.3 Reservation and model policy

P2-T3 accepts no raw request or tokenizer estimate. Every reservation is R=H from an explicit model policy; unknown/unvalidated policy is rejected. Enforce one global in-flight slot per current Agent. Require explicit positive H, execution bound and lease settings in internal configuration; **no numerical production model defaults** are introduced. Output defaults/maximum remain future parser/forwarding configuration because no production request reaches this library yet.

Tests use named synthetic model policies with explicit H and durations. Those are test inputs, not validation of the real mock model. A backend must remain disabled for budgeted forwarding until a separate conformance/integration task establishes H and a hard execution horizon covering dispatch uncertainty. Expiry of a gateway context alone does not prove backend execution ended. No model is enabled by this task.

Proposed library timing policy: 30-second reservation lease; renewal required within 10 seconds while a caller owns work; recovery is an explicit bounded library operation, not an automatically started daemon. All timing uses the store clock. SQL/connection operations have a 2-second whole-operation deadline, or the caller's earlier deadline. These are design settings, not measured latency/SLO results. The final plan must verify whether this timing policy is acceptable before implementation.

### 2.4 Idempotency, forwarding and recovery

Persist a unique server-generated reservation/request operation key and its immutable input. A retry with the same key and identical input returns the existing outcome; a conflicting input is rejected. A client's HTTP retry is still a different future request, not a caller-controlled idempotency grant. No transaction retry may create a new key or assume an ambiguous COMMIT rolled back.

Reservations start `reserved`, epoch-fenced, with no forward marker. Marking possible forwarding requires current ownership, unexpired lease and a durable CAS before any backend bytes. Repeating that marker must return an already-marked outcome, **not** permission to forward twice. This task implements state transitions only; no function actually forwards.

Exactly one terminal transition atomically subtracts R, adds the charge, records terminal state and persists a stable completion-event obligation. Authoritative usage charges actual usage. Only proved no work releases with zero charge. An outcome after possible forwarding with unknown usage charges H. Once terminal, never refund; excess-only late authoritative correction adds the difference exactly once, with a monotonically increasing correction sequence and stable pending-event content.

Recovery of an expired reservation bumps epoch and fences the old owner before settlement. With no possible-forward marker, settle as proved no work. With a marker, charge H and retain the in-flight slot until positive completion/abort proof or an independently validated execution horizon. Lack of validated horizon cannot auto-release a possibly executing slot. Exactly-once slot release is separate from exactly-once settlement. Crash, cancellation or lease expiry alone is not execution proof. Test pre/post-marker recovery, concurrent recoverers, stale owners and late completion independently.

If actual usage exceeds H, apply the full representable charge, persist a model-policy quarantine and pending violation obligation in the same transaction, and reject further use of that model-policy identity. Do not add an automatic quarantine clear in this task. No external alert exporter or audit dispatch is implemented.

### 2.5 Audit obligations and scope

Persist only stable, nonsensitive completion/correction obligations alongside accounting effects, using request/reservation IDs and correction sequence. Store complete fixed content before any future delivery attempt; acknowledgement may clear pending state only for matching content. No prompt, response body, token credential or connection password belongs in this ledger. This supplies future ADR-005 integration, not an audit chain or proof that every request has already been audited.

No production application route calls the budget package in this task. Existing handler, command, identity and OpenAPI source remain byte-unchanged. A package test may simulate unavailable audit before possible forwarding, proving zero-charge release; it cannot be presented as HTTP admission. HTTP budget-store failure code, scope/reset_at/Retry-After wiring and request parsing remain explicitly deferred to an integration plan.

### 2.6 Database authority, dependencies and tests

Migration/owner credentials create the schema; they are never accepted by a future production runtime constructor. The budget runtime role gets only CONNECT, schema USAGE and required SELECT/INSERT/UPDATE on its fixed ledger tables. No superuser, CREATEROLE, CREATEDB, schema CREATE, DELETE/TRUNCATE or audit-table privileges; revoke PUBLIC defaults. The audit writer retains its separate restricted permissions. Runtime DML authority assumes trusted gateway code; it is not row-level isolation against a compromised gateway process.

No ambient database discovery, arbitrary DSN logging or migration-on-connect. Future remote connections require certificate/hostname verification; a test-only isolated local database may use loopback or a private socket with disposable credentials. Connection constructors use explicit configuration and fixed protocol/timeout rules; no silent TLS downgrade or fallback host. Resources/transactions/rows must close on every error.

Candidate versions researched on 2026-12-21: PostgreSQL **17.12** is listed as a supported current 17.x minor in the [official version table](https://www.postgresql.org/support/versioning/). pgx **v5.13.0** is described in the [upstream changelog](https://raw.githubusercontent.com/jackc/pgx/master/CHANGELOG.md); the GitHub latest-release page returned v5.11.0, so release/tag/module checksum provenance must be reconciled before pinning. Do not choose an older dependency merely because one discovery endpoint is stale. No digest, checksum, advisory clearance, driver compatibility or server availability is claimed verified here.

Before implementation, record the verified exact driver module/version/checksum and official PostgreSQL image tag/multiarchitecture manifest digest, supported platform and security scan results. If those cannot be resolved without a new policy exception, stop BLOCKED. No dependency or runtime tool was installed during planning.

Proposed local acceptance scope is one uniquely named, labelled, disposable PostgreSQL test container, loopback-only endpoint, no external credentials, no host mount or persistent/named volume, bounded test run and cleanup of that exact owned container after verifying its ID/labels. Retain raw evidence and report incomplete cleanup; never enumerate/delete other containers or clusters. Owner confirmation of this concrete runtime scope is still required: approving recommendations did not authorize an exact test-container lifecycle that had not yet been specified.

## Consequences

Library/store correctness can be reviewed before production admission is enabled. Every request still refuses at P2-T2's boundary. PostgreSQL serializes a Tenant's accounting and adds unmeasured latency. Reserving H is conservative and may reject requests that would fit actual usage. Real-store tests establish accounting behavior under exercised failure models; they do not establish backend termination, host power-loss durability, gateway throughput or NFR-3 end-to-end compliance.

## Requirement mapping

| Requirement | This stage | Remaining integration |
| --- | --- | --- |
| FR-GW-4 | Atomic Agent/Tenant daily ledger decisions | HTTP 429, authenticated cap snapshots and actual admission |
| FR-GW-7 | Reservation, settlement and recovery state/store | Invoking these around real audited forwarding |
| NFR-3 | Shared one-slot accounting and conservative conditional recovery | Validated backend bounds and looping-agent experiment |
| FR-GW-10 / FR-AUD-4/5 | Continued refusal, nonsensitive obligations, separate DB role | Durable audit delivery and full failure-path integration |

## Validation

The revised P2-T3 plan must bind exact commands to real PostgreSQL concurrency, restarts, failed/ambiguous commit, idempotent retries, current UID replacement, UTC boundary, cap changes, overflow, fenced recovery, unknown charges, execution-slot retention, quarantine and permissions. Test positive admission and independent expected totals, not only refusals. Run meaningful mutation controls, record source hashes, and preserve existing gateway/command behavior byte-for-byte. No implementation tests ran while writing this ADR.

## Owner acceptance

- Accepted: section 1, based on the owner's 2026-12-21 instruction quoted above and recorded in the P2-T3 plan's Revision 1 approval note.
- Proposed: section 2 details, dependency/runtime pins and concrete test-container lifecycle. These were not specified in the recommendation list approved by the owner.
- No acceptance of unrelated ADR-004/005/006 proposals, production forwarding, cloud operations, merge or phase completion.
