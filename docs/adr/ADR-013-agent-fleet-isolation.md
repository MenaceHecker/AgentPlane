# ADR-013: Docker-isolated fleet runs with host-only API credentials

Status: Proposed (D1–D5 owner decisions recorded; implementation details await plan approval)
Requirements: NFR-8, NFR-9; AGENTS.md owner gates and role separation; PR44 F1–F14/E1
Plan: [P2-T11](../../agents/plans/P2-T11.md)

## Context

PR44 at f11d544 permits arbitrary execution through allowed tools, exposes shared Git/approval state, and executes trial checks on the host. The recorded findings and reproductions are in [agents/runs/PR44.md](../../agents/runs/PR44.md). Prefix denials cannot isolate arbitrary Go, Python, Make, hooks or test code. Both CLIs currently use the owner's subscription logins; that state must not enter an unattended task environment.

## Options considered

| Option | Summary | Main trade-offs |
| --- | --- | --- |
| Prefix rules or native command sandbox only | Restrict selected shell commands | Does not establish the required whole-process/credential boundary; rejected. |
| One isolated Linux container per run | Docker Desktop on macOS, linux/arm64, private source/Git data | Owner selected; trusts Docker Desktop/VM/kernel and requires runtime validation. |
| VM/native or other platforms | Different whole-process boundaries | Outside the owner-selected scope. |
| Subscription cache or API key inside a container | Let the CLI authenticate directly | Exposes credentials to task code; rejected. |
| Host-side credential injection | Provider API keys remain in host proxy; clients use a private local gateway | Owner selected; API billing accepted; proxy/transport become security-sensitive. |

## Decision

### Explicit owner decisions

The owner supplied the following decisions in the request to finalize P2-T11, recorded verbatim in substance in the plan's Owner decisions table:

1. **D1:** One Linux container for each agent invocation and each trial-merge check, using Docker Desktop for macOS with linux/arm64 only. Include planner, worker, each independent reviewer lens and synthesizer.
2. **D2:** A host-side proxy injects dedicated spend-limited API keys. No model or host credential enters a container. API billing is accepted; the existing subscription logins are not reused.
3. **D3:** Refuse when isolation is unavailable or fails preflight.
4. **D4:** Task P2-T11.
5. **D5:** Stage A implements orchestrator fixes and offline tests; Stage B implements the sandbox. Real runs remain disabled in code until both stages pass review.

These choices are settled. They do not approve the DRAFT implementation plan, its detailed mechanisms, a Docker operation, a provider request or a real wave.

### Proposed specification details

- Container network none, no host mounts/sockets/devices/privileged namespaces, non-root task identity, capabilities dropped, read-only trusted image and private bounded storage. Pin image content, architecture and CLI versions; effective policy/preflight failure refuses execution.
- A loopback HTTP relay inside an agent container uses a controller-owned Docker exec stdin/stdout stream to the host proxy. No external container networking, host TCP listener or proxy capability secret is needed. Trial checks get no inference relay. The host binds execution identity from its own channel; never from request headers or task files.
- Claude uses ANTHROPIC_BASE_URL and only a public non-secret marker if a nonempty client token is required. Codex uses a no-auth custom provider with Responses wire format. The host strips client authentication and injects its own keys. No subscription cache, real client API key, host credential or credential helper is provided to a container.
- Keys are loaded only by the host proxy from dedicated owner-provisioned Keychain entries. Fixed upstream routes, request/response bounds, credential redaction, conservative spend reservations, cancellation and expiry are mandatory. A public marker does not authenticate the proxy; the owned transport does.
- Private immutable inputs, validated bounded exports, controller-owned approval/review journals and full file/Git-state checks enforce O guarantees. All untrusted test/build/check code is isolated; no repository hook, filter, Makefile or Go/Python code runs on the host as a result of agent input.
- PID 1 lease and host watchdog contain orphaned descendants; verified termination precedes reuse/removal. Unknown cleanup retains resources and fails. Stage A and Stage B leave the real-run code gate false; later activation needs owner authorization and review.

## Consequences

Owner subscription sessions remain untouched. Provider API accounts, dedicated keys, limits and billing must be prepared separately. The proxy is a credential-bearing trusted component, and every received frame is hostile data. Task code can use its run's permitted inference budget; it cannot obtain an upstream credential. Unknown costs/limits refuse requests; provider alerts alone are not assumed to be hard spend caps.

A container is not protection against an unknown runtime/kernel exploit or a malicious host owner. Docker Desktop/VM/kernel, trusted images, controller, proxy and supervisor remain in the trusted computing base. Other platforms and credential placement are out of scope. Native CLI sandbox settings are defense in depth and cannot substitute for the container boundary.

The relay and Linux/arm64 CLI behavior are unverified. Failure to accept the public-marker/no-auth proxy setup, enforce the profile or terminate execution stops the task; it does not authorize a fallback.

## Requirement mapping

| Requirement | How this decision addresses it | Enforced at |
| --- | --- | --- |
| NFR-8 | One documented platform, immutable input/policy versions, reproducible offline and owner validation steps | P2-T11 controller, image and validation harness |
| NFR-9 | No repository/image/log credentials; host-only key injection; existing secret scans retained | P2-T11 proxy, image/export validation and CI |
| Owner approval and role separation | Immutable approved task content and independent exact-commit review records | P2-T11 controller state; sandbox denies agent access |
| PR44 F1/F2/F5/F7/F9/E1 | Isolate arbitrary code, host resources, state and descendants across every role/check | Container/supervisor plus controller validation |
| Remaining PR44 findings | Strict verdicts, complete path checks, mutation detection, resumable transitions and honest failure states | P2-T11 orchestrator |

## Validation

Both CLI gateway configurations are documented: [Claude gateway connection](https://code.claude.com/docs/en/llm-gateway-connect), [Claude gateway protocol](https://code.claude.com/docs/en/llm-gateway-protocol), [Codex authentication](https://learn.chatgpt.com/docs/auth#alternative-model-providers), and [Codex custom providers](https://learn.chatgpt.com/docs/config-file/config-advanced#custom-model-providers). Docker documents [loopback-only network none](https://docs.docker.com/engine/network/drivers/none/) and [interactive exec streams](https://docs.docker.com/reference/cli/docker/container/exec/). These support the primitives/configuration, not a claim that the proposed composed system has been tested.

The plan defines offline F1–F14/E1 controls and separate owner-authorized Docker-only synthetic CLI/runtime checks, then separately authorized API compatibility smoke checks. No provider calls are allowed from tests or CI. No Docker/provider operation or implementation result is claimed by this ADR. All actual measurements/results must live under agents/runs/P2-T11/.

## Owner acceptance

- Evidence: [P2-T11 Owner decisions and source baseline](../../agents/plans/P2-T11.md#owner-decisions-and-source-baseline), recording the owner's current finalization request.
- Accepted by owner: partly — D1–D5 only. Detailed relay, image, process, proxy, state and validation specifications remain Proposed pending approval of the DRAFT plan. No implementation, operational authorization, task approval or phase completion is implied.
