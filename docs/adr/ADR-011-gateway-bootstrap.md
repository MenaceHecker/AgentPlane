# ADR-011: Gateway bootstrap before identity, budgets and audit are wired

Status: Accepted (the eight bootstrap decisions below, as written); no other ADR proposal is accepted by this approval
Requirements: FR-GW-1 (initial routing), FR-GW-2/3/10 (preserve future gates), FR-AUD-4, NFR-7/8/9
Plan: [P2-T1](../../agents/plans/P2-T1.md)

## Context

Phase 2 starts with a gateway skeleton, before TokenReview, budgets, tool permissions and durable audit are implemented. The Phase 0 OpenAPI contract describes the completed gateway, not permission to forward requests through an unsecured intermediate build. Health endpoint and bootstrap readiness semantics were not chosen there. This ADR proposes the minimal behavior for that intermediate build.

## Options considered

| Option | Behavior | Trade-off |
| --- | --- | --- |
| A | Forward to the mock without production security gates | Convenient demonstration, but creates an admission bypass and misleading gateway claims |
| B | Register routes and refuse all application work until gates exist | Exercises HTTP/process contracts safely; cannot serve completions yet |
| C | Implement the complete security/accounting/audit stack in the first task | Defeats the approved small-task sequence and expands review scope |

## Proposed decisions (owner approval pending)

1. **Safe process boundary.** Use a new standard-library production package `internal/gateway` and command `cmd/gateway`. Only CLI option is `--listen`, default `127.0.0.1:8080`; `-h`/`--help` follow Go flag behavior. Accept literal loopback IPs and ports 0–65535, including port 0 for tests. Reject hostnames, wildcard/nonloopback addresses, malformed addresses, positional arguments and unknown flags before binding. No environment configuration, kubeconfig, backend URL or bypass flag exists in P2-T1. External binding/deployment requires a later approved task.
2. **Initial application routes.** Register exact `POST /v1/chat/completions` and `POST /v1/tools/{name}` (one path component matching the existing tool-name pattern). Missing/malformed Authorization yields `401 unauthenticated`. Exactly one bearer-shaped Authorization value yields `503 identity_unavailable`, because there is no identity validator yet. This is syntax recognition, not token authentication; no JWT decoding, TokenReview, identity mapping, request-body validation, reservation, audit append or forwarding is claimed. Body/headers/query parameters cannot establish identity. Streaming requests are refused before any SSE bytes. Never emit a successful chat/tool response in this task.
3. **Bearer syntax at bootstrap.** Header field names and the Bearer scheme are case-insensitive. Require exactly one Authorization field value, one or more ASCII spaces between scheme and credential, and one nonempty credential consisting of ASCII letters/digits or `-._~+/` with optional trailing `=` padding. Reject comma-combined/duplicate values, tabs, leading/trailing whitespace, embedded whitespace/control characters and other schemes. Token validity/expiry/audience and the 401/403 mapping remain P2-T2; every syntactically accepted credential still gets 503 here. **Clarification (owner, 2026-12-16, review r1 finding 3):** this syntax applies to the Authorization value *after standard net/http header parsing*. Surrounding wire SP/HTAB around the field value are normalized by net/http before the handler runs, so ` Bearer abc`, `Bearer abc ` and tab-surrounded forms are accepted exactly like `Bearer abc` (and still end in 503); embedded whitespace in the credential and a tab used as the scheme separator are refused with 401. The bootstrap does not add a raw HTTP parser to see the original wire bytes.
4. **Health is separate from admission readiness.** `GET`/`HEAD /healthz` returns 200 with `ok\n` for GET. `GET`/`HEAD /readyz` returns 503 with `not ready\n` for GET for the entire bootstrap phase. These are unauthenticated process probes, outside the Phase 0 API. Successful startup, a bearer-shaped credential or a synthetic test identity does not make the gateway ready. There is no readiness override.
5. **Routing and response hygiene.** Use exact path matching without redirects/canonicalization aliases: trailing/double slashes, dot-segment and percent-encoded path aliases are not accepted routes. Ignore query values for routing/identity and do not reflect them. Recognized paths with wrong methods return 405 with Allow (`POST` or `GET, HEAD`); unknown paths return 404. These transport errors use the existing `invalid_request` envelope shape, but are not new declared OpenAPI operation responses. HEAD never writes a body. No CORS/debug/metrics/pprof route is added.
6. **Request IDs and errors.** Generate a fresh opaque request ID with standard-library crypto randomness for every application-route or JSON transport-error response; ignore a client X-Request-Id. Health probes are exempt from request-ID allocation. IDs must be nonempty and at most 128 characters. JSON errors have only the existing code/message/request_id fields; header X-Request-Id equals the body ID. Use fixed, nonsensitive messages and Cache-Control: no-store. If secure ID generation fails, abort without a successful application response or a fabricated/client-derived ID; test the failure path. Health probes may stay plain text. Do not log Authorization, bodies, query values, identity-like headers or raw panic/error payloads derived from them.
7. **Bounded transport and lifecycle.** HTTP server defaults: ReadHeaderTimeout 5 s, ReadTimeout 10 s, WriteTimeout 10 s, IdleTimeout 30 s, MaxHeaderBytes 16384. On SIGINT/SIGTERM, stop serving and allow up to 5 s for graceful shutdown. On shutdown timeout/failure, close the listener/connections, collect the server goroutine and return nonzero; do not announce graceful success. No claim that arbitrary noncooperative handler goroutines can be forcibly killed. Normal cooperative shutdown returns zero. Configuration errors return 2, runtime/bind errors 1, help 0. Listen failure must not print a successful startup line.
8. **No broad ADR acceptance.** Approving this ADR approves these bootstrap decisions only. It does not accept the remaining proposals/open questions in ADR-004/005/006, choose a shared counter store, implement audit, settle token limits or make performance claims. Later tasks replace the default refusal only after their reviewed gates are wired.

## Consequences

The initial executable can be exercised on loopback and fails closed for all chat/tool work. Readiness intentionally remains false; do not deploy it as a functioning gateway or change readiness to achieve a green rollout. A future task must define and review real readiness/admission wiring. No inference, authentication, budget, audit or production isolation result is measured by this skeleton.

## Requirement mapping

| Requirement | Bootstrap contribution | Deferred |
| --- | --- | --- |
| FR-GW-1 | Both HTTP route shapes and response/error plumbing | Successful chat/tool backend behavior |
| FR-GW-2/3/10 | Refusal before identity/admission/forwarding | TokenReview, mapping, budgets and durable audit gates |
| FR-AUD-4 | Bodies/credentials not logged or stored | Audit hashes and durable records |
| NFR-7/8/9 | Requirement-driven tests, coverage, reproducible checks and secret hygiene | Gateway load/latency/overshoot measurements |

## Validation

P2-T1's recorded tests will cover both routes, header/error schema consistency, health/readiness, path/method refusal, sensitive-data handling, loopback-only configuration and actual command startup/shutdown. No tests or measurements are claimed by writing this proposal.

## Owner acceptance

- Evidence: the owner's P2-T1 execution handoff (session of 2026-12-15) states "I approve agents/plans/P2-T1.md and the proposed bootstrap decisions in docs/adr/ADR-011-gateway-bootstrap.md". The implementation and its checks are recorded in [`agents/runs/P2-T1.md`](../../agents/runs/P2-T1.md) and `agents/runs/P2-T1/`.
- Accepted by owner: yes, decisions 1 to 8 as written (bootstrap decisions only).
- Clarification recorded by the owner on 2026-12-16 (review r1 finding 3): decision 3's credential syntax applies after standard net/http header parsing, as stated in the decision. This clarifies, and does not widen, any gate: every accepted shape is still refused with 503 `identity_unavailable`.
- Not accepted by this approval: the remaining proposals and open questions in ADR-004, ADR-005 and ADR-006 (counter store, token limits, audit persistence and the rest), TokenReview identity mapping, readiness semantics beyond the bootstrap stage, and any performance claim.
