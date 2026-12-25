// Package budget is the durable, shared token-budget ledger (P2-T3, ADR-013).
//
// It is a library/store only. No production route calls it: the gateway handler, identity, command,
// readiness and OpenAPI contract are unchanged, there is no HTTP 429 wiring and nothing is forwarded.
// PostgreSQL atomically reserves a configured hard bound H in the Tenant and the Agent scope, enforces
// one possibly executing request per Agent across gateway replicas and UTC days, and settles and
// recovers reservations without refunding uncertain consumption or charging twice.
//
// Inputs are a trusted, validated internal snapshot (principal, caps, model policy, request id); never
// an HTTP field or credential. Errors are fixed and never carry a connection string, password or
// driver message.
package budget
