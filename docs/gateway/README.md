# Gateway contract

[`openapi.yaml`](openapi.yaml) is the Phase 0 contract for the AgentPlane gateway (OpenAPI 3.0.3). This page explains the behavior behind it and is the place to read what is decided, what is only specified, and what is not defined.

**Status.** Contract, plus a guarded bootstrap (P2-T1, ADR-011, [below](#bootstrap-stage-p2-t1-adr-011)) and an explicit, offline-tested identity stage (P2-T2, ADR-012, [below](#identity-stage-p2-t2-adr-012)). The process registers both routes and refuses every application request; it is **not** a working gateway. Live end-to-end authentication evidence, budgets, rate limits, tool allowlists, audit appends, streaming and every successful response are still Phase 2 work, and nothing in this directory is enforced or measured except what the bootstrap section lists. The contract follows the accepted and proposed decisions in [`docs/adr/`](../adr/README.md); this page says which is which.

## Endpoints (FR-GW-1)
| Endpoint | Purpose |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI-style chat completion, optionally streamed with server-sent events |
| `POST /v1/tools/{name}` | Call a named tool through the gateway |

No health endpoints are defined by this contract. The bootstrap build adds `/healthz` and `/readyz` as unauthenticated process probes outside the API (see the bootstrap section).

## Bootstrap stage (P2-T1, ADR-011)
`cmd/gateway` and `internal/gateway` exist so the HTTP and process foundation can be reviewed before identity, budgets and audit are wired. **Runtime behavior today, and only this:**
| Request | Result |
| --- | --- |
| `POST /v1/chat/completions` or `POST /v1/tools/{name}` with no, malformed, duplicate or comma-combined `Authorization` | `401 unauthenticated` |
| The same with exactly one `Bearer <credential>` of the accepted syntax (scheme case-insensitive; ASCII letters, digits and `-._~+/`, optional trailing `=`) | `503 identity_unavailable`, always |
| `GET`/`HEAD /healthz` | `200` (`ok`) |
| `GET`/`HEAD /readyz` | `503` (`not ready`) for the whole bootstrap stage; nothing makes it ready |
| Unknown path, encoded or dotted alias, trailing or double slash | `404`, no redirect |
| Known path with the wrong method | `405` with `Allow` |

The bearer check is **syntax only** and applies to the Authorization value after standard `net/http` header parsing (surrounding SP/HTAB around the field value are normalized by `net/http` first, so ` Bearer abc ` is treated as `Bearer abc`; embedded whitespace and a tab separator are refused with 401; ADR-011 decision 3 clarification): no token is decoded, validated or compared, so a credential-shaped value proves nothing and is never admitted. Identity-like headers, query values and body fields change nothing. The body is never read before the refusal, so malformed JSON gets `401`/`503` here, not `400` (body validation is not implemented). Nothing is forwarded, charged or audited, no success or SSE response exists, and there is no flag, environment variable or test hook in the production binary that admits a request or makes the gateway ready. Every `401`/`503`/`404`/`405` JSON body is the contract error envelope with a fresh server-generated `request_id` equal to `X-Request-Id` (a client value is ignored); the `401` and `503` bodies are validated against each operation's declared response schema in `internal/gateway`'s tests. The `404` and `405` responses are transport behavior and are **not** declared OpenAPI responses.

The command takes `--listen` (default `127.0.0.1:8080`) and, since P2-T2, `--identity-mode` (below), and refuses anything that is not a literal loopback address before binding. See [`docs/local-development.md`](../local-development.md) for how to run it. Real deployment, the gateway egress exception and a ready gateway belong to later approved tasks; **do not deploy this build as a functioning gateway or weaken readiness to get a rollout to pass.** NFR-1, NFR-2 and NFR-3 are TBD (not yet measured).

## Identity stage (P2-T2, ADR-012)
`--identity-mode=unavailable|in-cluster` (default `unavailable`; anything else exits 2). **`unavailable`** is the bootstrap behavior above: no Kubernetes configuration is read and no API is contacted. **`in-cluster`** validates the credential with TokenReview and maps it to current objects, then still refuses. The mode is chosen before the listener is bound; if the in-cluster configuration is absent or unusable the process exits 1 with a fixed message and no startup line. There is no kubeconfig, exec plugin, API-server, token, CA or fake-identity option.

| Condition (in-cluster mode, after bearer syntax passes) | Result |
| --- | --- |
| TokenReview API/transport/TLS/decode/RBAC error, nonempty `status.error`, a deadline | `503 identity_unavailable` |
| `authenticated=false`, or `agentplane-gateway` absent from `status.audiences` (empty and default-only audiences included) | `401 unauthenticated` |
| Authenticated but not `system:serviceaccount:<ns>:<sa>` with a UID, or any mapping check below fails (including a NotFound object) | `403 forbidden` |
| A mapping read fails for another reason (RBAC, 429, 5xx, decode, TLS, timeout) | `503 identity_unavailable` |
| Everything verifies | `503 audit_unavailable`, because no admission audit gate exists |

Mapping uses one uncached TokenReview and four targeted GETs per request, in this order, and stops at the first failure: Namespace (Active, not deleting, UID, `agentplane.io/tenant` equals its name, nonempty `agentplane.io/tenant-uid`), cluster-scoped Tenant of the same name (UID equals that label, not deleting), Agent and ServiceAccount named like the authenticated ServiceAccount (UIDs, not deleting, ServiceAccount UID equals the TokenReview user UID), the four `agentplane.io/{tenant,tenant-uid,agent,agent-uid}` labels on the ServiceAccount, and exactly one controller ownerReference to that Agent (`agentplane.io/v1alpha1`, kind `Agent`, name and current UID). There is no gateway cache, informer or retry loop: a replaced or deleted object or a revoked token changes the next request's result. One 2 s deadline covers the whole sequence and honors an earlier request cancellation; client-go may retry internally, but only inside that deadline. The caller token is sent only in `TokenReview.spec.token` (audience exactly `agentplane-gateway`); the gateway's own mounted ServiceAccount token authorizes the API calls. The client verifies the mounted CA, ignores proxy variables, does not follow redirects, prints no API warnings and never returns or logs API error text. The body is never read in any outcome.

**Future RBAC (documentation only; no manifest is applied here).** The gateway's API identity needs exactly: `create` on `authentication.k8s.io` `tokenreviews`; `get` on core `namespaces` and `serviceaccounts`; `get` on `agentplane.io` `tenants` and `agents`. No Secrets, impersonation, TokenRequest, list/watch, wildcard or write access. Token projection and the deployment wiring belong to P2-T10.

**What this does not show.** The tests use synthetic principals and loopback fixture servers: they do not prove real token signing, expiry, revocation or Kubernetes RBAC, nor a Pod-bound projected-token issuance mechanism. The reads are not one transaction and do not give immediate revocation. API load is unmeasured. A successful identity still does no application work, and the gateway is not ready.

## Budget ledger stage (P2-T3, ADR-013)
`internal/gateway/budget` is a **library and store only**. No production route, handler, command flag, readiness check or OpenAPI field calls it: every application request still ends at the identity stage's refusal, readiness is still false and no body is read or forwarded. There is **no HTTP 429 wiring**, no cap discovery, no request parsing and no model enablement; HTTP budget integration, validated model bounds and audit/forwarding integration are required follow-ups before the Phase 2 exit gate.

What the package does, against PostgreSQL (ADR-013 section 2):

| Behavior | Rule |
| --- | --- |
| Scopes | Daily UTC windows keyed `(tenant_uid, day)` and `(tenant_uid, agent_uid, day)`; one execution slot per `(tenant_uid, agent_uid)` that spans days. Both scopes, the slot and the reservation row commit in one transaction. |
| Reservation | R = H, the model policy's hard bound; unknown or unvalidated policy is refused. Admitted only if `used + reserved + H <= cap` in **both** scopes, computed without overflow. Zero caps deny. Precedence: invalid input/storage, quarantine/freeze, Tenant cap, Agent cap, occupied slot. |
| Identity lifetime | Recreating an Agent gives a fresh Agent allowance; its charges stay in the Tenant aggregate. Recreating a Tenant gives a fresh scope. Kubernetes delete/create authority can therefore reset an allowance; a stable billing identity is not provided. Old rows are never deleted. |
| Cap snapshots | Each guard row keeps the latest observed spec generation and cap. A lower generation never replaces a newer cap; an equal generation with a different cap is refused. This does not make Kubernetes and SQL one atomic snapshot. |
| Locks and clock | READ COMMITTED; model-policy row, Tenant guard, Agent guard, window rows, reservation, then event rows, in that order everywhere. The database clock is read once after the guards and before the dated windows are selected. |
| Idempotency | A server-generated operation id plus its immutable input is stored. The same id and input returns the existing outcome, also after an ambiguous COMMIT; a different input conflicts. Caps and generations are not part of that input. |
| Lease | 30 s lease, renewal at least every 10 s, 2 s whole-operation SQL/connect bound (or the caller's earlier deadline). Recovery is the explicit bounded `Recover` call; nothing starts a background daemon. These are design settings, not measurements. |
| Forward marker | `MarkForwarding` durably records possible dispatch before any backend byte. Repeating it reports `AlreadyMarked`, which is never permission to dispatch again. This package forwards nothing. |
| Settlement | Exactly one terminal transition per reservation: authoritative usage, zero only for proved no work (never after the marker), or H for unknown work after the marker. Usage and proved no work release the slot; unknown work **retains** it until a positive completion/abort proof or a separately validated execution horizon. Without a validated horizon, elapsed time never releases a possibly executing slot. Terminal charges are never refunded. |
| Recovery and fencing | `Recover` re-checks an expired reservation under the full lock order, bumps the epoch (fencing the old owner) and settles. An old epoch or expired owner cannot renew, mark or settle; a late authoritative report may only use the separate excess-only `Correct` path. |
| Corrections and violations | A late report adds only the representable excess above the recorded charge, once per stable correction id. Usage above H charges in full, quarantines the model policy and records a violation obligation; there is no automatic clear. |
| Unrepresentable charge | The affected Tenant or Agent is frozen, the reservation and slot stay unresolved, and a violation obligation is persisted before `unavailable` is returned. No other Agent or model of a frozen Tenant can bypass it. There is no unfreeze. |
| Obligations | Fixed, nonsensitive accounting obligations (identifiers and numbers only) persist with each terminal/correction effect and are acknowledged only with matching content. They are not delivered or chained audit records. |

**Database roles.** A separate migration owner creates the `budget` schema (`Migrate`). The runtime role gets only `CONNECT`, schema `USAGE` and `SELECT/INSERT/UPDATE` on the ledger tables: no DELETE/TRUNCATE, no schema or database CREATE, no superuser/CREATEROLE/CREATEDB, no ownership or membership of the owner role and no audit tables. `Open` refuses any such role and never migrates. Connections use explicit fields only (no DSN input, no fallback host); a non-loopback host requires a CA file and `verify-full`. Errors are fixed text and never carry a connection string, password or driver message. Runtime DML authority assumes trusted gateway code; it is not row-level isolation against a compromised gateway process.

**What this does not show.** Tests use synthetic model policies, horizons and caps against a disposable local PostgreSQL 17.12 whose data directory is tmpfs: nothing here validates a real backend, a numerical model bound, an execution horizon, throughput, latency or overshoot (all **TBD, not yet measured**), host or database crash durability, or NFR-3 end to end. Coarse locks and R = H reduce availability. The one-request bound is conditional on validated backend limits and on a later correct forwarding integration.

## Identity comes from the token only (FR-GW-2/3, ADR-005 section 4)
- Callers authenticate with a projected Kubernetes ServiceAccount token as a bearer token. The gateway validates it with TokenReview. There are no static API keys.
- The authenticated ServiceAccount maps to (tenant, agent). Request bodies and headers never establish or override identity. The request schemas set `additionalProperties: false` and declare no identity fields, so a body that carries `tenant`, `agent`, `user` or similar is rejected as `400 invalid_request`.
- `401 unauthenticated`: missing, malformed, expired or rejected token. `403 forbidden`: authenticated but not mapped to an active Tenant and Agent. `403 tool_not_allowed`: tool not permitted. `503 identity_unavailable`: TokenReview unreachable (fail closed).

## OpenAI-compatible subset
The chat endpoint accepts only this subset; any other field is rejected.
| Field | Supported | Notes |
| --- | --- | --- |
| `model` | yes | A model that is not enabled for budgeted traffic is `400 invalid_request` (ADR-004) |
| `messages[]` (`role`: `system`, `user`, `assistant`; `content`: string) | yes | At least one message. No `tool` role, no multimodal content, no `name` |
| `max_tokens` | yes | Integer at least 1. Absent means a platform default; above the platform maximum is clamped. Default and maximum are deployment configuration, not fixed here |
| `temperature` (0 to 2), `top_p` (0 to 1), `stop` (up to 4 strings) | yes | |
| `stream` | yes | Boolean, default false |
| `tools`, `functions`, `tool_choice`, `n`, `logprobs`, `response_format`, `seed`, `user`, penalties, `stream_options` | **no** | Rejected as `invalid_request`. The terminal usage chunk is always sent when streaming, so `stream_options` is unnecessary |

Token counts (`max_tokens` and every `usage` field) are limited to the safe-integer range `0..9007199254740991` (2^53-1), the same domain as the audit contract: larger integers cannot be canonicalized losslessly (`docs/audit/hash-chain.md`). A request above it is `400 invalid_request`.

Responses use OpenAI field names (`usage.prompt_tokens`, `completion_tokens`, `total_tokens`). The completion `id` equals the gateway-assigned `request_id`, which is also the `X-Request-Id` response header and the audit `request_id` (ADR-005 section 6).

## Errors (ADR-005 section 5)
Errors use `{"error": {"code", "message", "request_id"}}`. Each status has its own response schema in the OpenAPI file, so a wrong code for a status fails validation.
| HTTP | `error.code` | Meaning | Extra |
| --- | --- | --- | --- |
| 400 | `invalid_request` | Malformed body, unsupported or identity-like field, bad `max_tokens`, unknown tool, model not enabled | |
| 401 | `unauthenticated` | Bad or missing token | |
| 403 | `forbidden`, `tool_not_allowed` | Unmapped identity; tool not allowed | |
| 429 | `budget_exhausted` | Daily token budget of the `agent` or `tenant` scope would be exceeded (FR-GW-4) | `scope`, `reset_at` (next 00:00 UTC) |
| 429 | `rate_limited` | Per-agent token bucket empty (FR-GW-5) | `Retry-After` |
| 429 | `concurrency_limited` | Agent already has its maximum requests in flight (ADR-004) | `Retry-After` |
| 500 | `internal_error` | Unexpected | |
| 502 / 504 | `upstream_error` / `upstream_timeout` | Backend failure or timeout | |
| 503 | `audit_unavailable` | Audit append failed (see audit below) | |
| 503 | `identity_unavailable` | TokenReview unreachable | |

Messages never contain tokens, prompt text or another tenant's data. Error objects carry no extra fields. `budget_exhausted` is valid only with both `scope` (`agent` or `tenant`) and `reset_at`; the generic error detail cannot carry that code, so a budget error missing either field (or both) is rejected, including as a stream `error` event.

## Budget window and accounting (ADR-004, ADR-005)
- **Fixed daily UTC window (owner-accepted).** A window is the UTC calendar day `[00:00:00Z, 24:00:00Z)`, identified by the UTC date of the request's admission time. It resets at 00:00 UTC. It is not a rolling 24-hour window.
- **Reset-boundary edge case.** A caller can use the whole remaining allowance of day D just before 00:00 UTC and the full allowance of day D+1 just after. Up to 2 times the daily cap can therefore be consumed within a few seconds around midnight, and in any 24-hour span that straddles midnight at most 2 times the cap. This is accepted behavior, not a defect. Per-minute rate limits still apply.
- **Admission and reservation.** The gateway reserves a bound on the request's tokens before forwarding, checking the agent scope and the tenant scope atomically, then reconciles after the response. `budget_exhausted` names the failing scope.
- **Windows spanning midnight.** A reservation settles into the window of its admission, whenever the request or stream ends. A request admitted at 23:59:59Z that finishes at 00:00:05Z charges day D only: it is neither lost nor double-counted, and a stream is not cut off just because midnight passed.
- **Unknown consumption** (cancellation, timeout, crash) is charged a validated hard maximum per request, never refunded; while the provider may still be executing, the agent's in-flight slot stays held and new requests get `429 concurrency_limited`. NFR-3 (overshoot at most one in-flight request per agent) is conditional on the assumptions in ADR-004 and is not claimed as met by this contract.

## Streaming (FR-GW-8)
With `"stream": true` the response is `text/event-stream`. Each event is one line `data: <payload>` and a blank line. A stream has exactly one of these two endings:
1. **Normal completion:** zero or more `chat.completion.chunk` events with content, then **one terminal usage chunk** (`choices: []`, `usage` set), then `data: [DONE]`.
2. **Failure or budget cut-off after the stream started:** one `error` event (`{"error": {...}}`), then the stream closes. **No `[DONE]` follows an error.** The HTTP status was already 200 and cannot change.

Nothing follows `[DONE]` or an error event. When the delivered output reaches the reserved output bound, the gateway stops the upstream request and sends `budget_exhausted` (ADR-004). If the client disconnects, the gateway cancels the upstream request and sends nothing further; consumption is then settled as unknown unless the backend reports usage (ADR-004).

## Audit availability (FR-GW-10, ADR-005 section 6)
- Before forwarding anything, the gateway must append an `admitted` audit event. If that fails, the response is `503 audit_unavailable` and nothing was forwarded or charged.
- A non-streaming response is held until its `completed` event is appended; if that cannot be done the response is discarded and the client gets `503 audit_unavailable`.
- **Streaming limit, stated plainly.** Strict fail-closed holds at admission. If the audit store fails after streaming has started, bytes already delivered cannot be retracted. A durable `admitted` event exists, usage is charged, and the missing `completed` event is appended by recovery later. It is not guaranteed that a `completed` event exists before bytes are delivered.
- Each request has one logical audit trail (`admitted`, `completed`, optional `correction` events; `rejected` for requests rejected before admission), an owner-approved reading of FR-AUD-1. See [`docs/audit/`](../audit/hash-chain.md).

## Tool calls
`POST /v1/tools/{name}` takes `{"arguments": {...}}` and returns `{"id", "object": "tool.result", "tool", "result"}`. The tool must be in both the Tenant's `egress.allowedTools` and the Agent's `tools` (FR-GW-6). A tool call consumes the per-agent request rate limit but no token budget. A tool name the platform does not know is `400 invalid_request`; a known tool that is not allowed for this agent is `403 tool_not_allowed`. Note this lets an authenticated caller distinguish unknown tools from disallowed ones.

## Trace context (FR-GW-9)
Both operations accept `traceparent` (and pass `tracestate` through). The pattern in the OpenAPI file checks the W3C format in lowercase hex. The W3C rule that all-zero trace and parent ids are invalid cannot be written as a pattern and is left to implementations.

## Fixtures and how they are checked
`examples/` holds valid and invalid request, response, header and SSE stream fixtures, listed in `examples/manifest.json` with the reason each invalid one is invalid and a substring of the expected rejection. `make contracts-check` loads `openapi.yaml` with kin-openapi, requires it to be a valid OpenAPI document, and validates every fixture against the declared schemas: each valid fixture must pass, each invalid one must be rejected for the stated reason, response fixtures are checked against the schema the operation declares for that status, and the SSE parser enforces the stream rules above (terminal usage chunk then `[DONE]`, or one error event with no `[DONE]`, nothing afterwards). Tests also check that no request schema declares identity fields, that every status and every error code has a valid fixture, and that no fixture file is unlisted. These checks show the document and fixtures are consistent; they say nothing about a running gateway.

## Decision status of this contract
| Item | Status |
| --- | --- |
| Fixed daily UTC window, reset-boundary edge case, cross-midnight accounting | Owner-accepted (ADR-005) |
| One logical audit trail per request and its streaming failure boundary | Owner-approved (ADR-005 6.4) |
| Token-only identity, error codes and the 401/403 split, reservation and settlement rules, burst and zero-value rules | Specified in ADR-004/005 as Proposed; implemented here as written, not owner-approved |
| Gateway audience name `agentplane-gateway`; `finish_reason` values `stop` and `length`; completion `id` equals `request_id`; tool calls use no token budget; unknown tool is 400; SSE framing; field names of the tool result; the supported OpenAI subset | **Specification choices made while writing this contract. Not owner-approved.** Cheap to change before Phase 2 |
| Default and maximum `max_tokens`, per-model hard bound `H` and `T_exec_max`, tenant-wide requests-per-minute enforcement, burst size | Not defined here. Deployment configuration or open ADR questions |
